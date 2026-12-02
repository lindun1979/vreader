"""worker 编排：claim → download → asr → extract → decisions → render → notify。

各阶段先查落盘产物决定跳过（幂等恢复）。失败落 retryable/terminal，终态写通知
outbox（与状态同事务）。成功后删媒体、留 transcript+extract。
"""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

from . import config, db, douyin, extract as extract_mod, lock, models, util

CHANNEL = "token_bug"


def _paths(aweme_id: str) -> dict:
    d = config.video_dir(CHANNEL, aweme_id)
    return {
        "dir": d,
        "video": str(d / "video.mp4"),
        "wav": str(d / "audio.wav"),
        "transcript": str(d / "transcript.txt"),
        "extract": str(d / "extract.json"),
    }


def _disk_free_gb() -> float:
    usage = shutil.disk_usage(str(config.DATA_DIR))
    return usage.free / (1024 ** 3)


# 媒体产物文件名模式（终态后删除；transcript/extract 保留）
_MEDIA_GLOBS = ("video.mp4", "audio.wav", "*.part", "*.gladia.mp3")


def _cleanup_media(p: dict) -> None:
    """删该视频目录下所有媒体类文件（含 .part / .gladia.mp3 临时件，glob 覆盖孤儿）。"""
    d = Path(p["dir"])
    for pat in _MEDIA_GLOBS:
        for f in d.glob(pat):
            try:
                f.unlink()
            except OSError:
                pass


def sweep_orphan_media(conn) -> int:
    """启动/终态后孤儿清扫（C4）：扫频道目录，终态任务或无主目录的媒体文件按同规则删；
    非终态任务（可能待恢复）的媒体保留。返回删除的文件数。"""
    ch_dir = config.channel_dir(CHANNEL)
    if not ch_dir.exists():
        return 0
    removed = 0
    for vdir in ch_dir.iterdir():
        if not vdir.is_dir():
            continue
        task = db.get_task(conn, vdir.name)
        if task is not None and task["status"] not in db.TERMINAL:
            continue  # 待恢复任务的媒体保留
        for pat in _MEDIA_GLOBS:
            for f in vdir.glob(pat):
                try:
                    f.unlink()
                    removed += 1
                except OSError:
                    pass
    return removed


def _ensure_video(aweme_id: str, p: dict, task) -> str:
    """确保 video.mp4 在盘（已存在跳过下载）。返回标题。
    video 已在盘时 detail 失败不致命（title 退回 task.title）——避免恢复反向依赖上游。"""
    import os
    have_video = os.path.exists(p["video"]) and os.path.getsize(p["video"]) > 0
    if have_video:
        if os.path.getsize(p["video"]) > config.MAX_BYTES:
            raise _Terminal(f"视频过大 {os.path.getsize(p['video'])} 字节")
        try:
            meta = douyin.meta_from_detail(douyin.fetch_detail(aweme_id))
            return meta.get("title") or task["title"] or ""
        except douyin.DownloadError:
            return task["title"] or ""
    detail = douyin.fetch_detail(aweme_id)
    meta = douyin.meta_from_detail(detail)
    if meta["duration_s"] > config.MAX_DURATION_S:
        raise _Terminal(f"视频过长 {meta['duration_s']}s > {config.MAX_DURATION_S}s")
    dl = douyin.download(aweme_id, p["video"], detail=detail,
                         max_bytes=config.MAX_BYTES, timeout_s=config.DOWNLOAD_TIMEOUT_S)
    if dl.get("bytes", 0) > config.MAX_BYTES:
        raise _Terminal(f"视频过大 {dl['bytes']} 字节")
    return meta.get("title") or task["title"] or ""


def _check_budget(deadline: float) -> None:
    """C4：阶段前若总预算剩余不足则按可重试失败终止（防多阶段累计超时无界）。"""
    if deadline - time.monotonic() <= 60:
        raise RuntimeError("任务总预算耗尽（剩余 <60s）")


def _read_if_present(path: str) -> str | None:
    pp = Path(path)
    if pp.exists() and pp.stat().st_size > 0:
        return pp.read_text(encoding="utf-8")
    return None


def _prior_asr_model(extract_path: str) -> str | None:
    """reprocess 不重转，保留原 extract 记录的 ASR 引擎；否则 build_extract 会取模块默认
    值（SenseVoiceSmall）把已用 Gladia 的转写误标成兜底。读不到则 None（回退默认）。"""
    try:
        return json.loads(Path(extract_path).read_text(encoding="utf-8")).get("asr_model")
    except (OSError, json.JSONDecodeError):
        return None


def _prior_title(extract_path: str) -> str:
    """reprocess 不重取详情：优先沿用已有 extract 的真实标题（tasks.title 常为空，
    否则会丢标题里的系列/版本锚点）。读不到则空串。"""
    try:
        return json.loads(Path(extract_path).read_text(encoding="utf-8")).get("title") or ""
    except (OSError, json.JSONDecodeError):
        return ""


def _finish(conn, aweme_id: str, chat_id: str, ex: dict, p: dict) -> str:
    """决策重判 + 渲染 + 终态成功 + 清理媒体（恢复捷径与正常路径共用）。
    M05 统一顺序：publish_lock → 读已提交 known 集合 B → 决策（单事务）→ 渲染。
    M08：决策快照 known_versions_used_at_decision 写回 extract.json（提取输入 A 不改写）。"""
    with lock.publish_lock:  # C8 publish_extract：决策写入与渲染对 confirm 原子
        known_b = db.list_known_versions(conn)  # 决策时点集合 B（锁内读已提交）
        counts = extract_mod.apply_decisions(conn, aweme_id, ex, known=known_b)
        _write_decision_snapshot(ex, p, known_b)
        db.set_status(conn, aweme_id, db.RENDERING)
        render_board(conn)
    title = (ex.get("title") or "")[:30]
    rev = ex.get("result_rev", "?")
    if ex.get("no_content"):
        msg = (f"ℹ️ 已处理：{title}（{aweme_id}）\n"
               f"未发现可提取的模型对战内容（丢弃 {ex.get('dropped_count', 0)} 条不合规记录）。")
    else:
        msg = (f"✅ 已处理：{title}（{aweme_id}，rev {rev}）\n"
               f"提取 {len(ex['records'])} 条记录（自动上榜 {counts['auto_ok']}，"
               f"待确认 {counts['pending']}）")
        if counts["pending"]:
            msg += (f"\n👉 查看明细：vr明细 {aweme_id}"
                    f"\n👉 批量确认：vr确认 {aweme_id}")
    if counts.get("approved_stale"):
        msg += f"\n⚠️ {counts['approved_stale']} 条此前已确认的记录本次消失（已下榜）。"
    if config.GLADIA_API_KEY and ex.get("asr_model") != "gladia-v2":
        msg += f"\n⚠️ ASR 走了兜底 {ex.get('asr_model')}（Gladia 未生效，查额度/err.log）"
    if ex.get("llm_model"):
        msg += f"\n提取模型：{ex['llm_model']}"
    if ex.get("llm_fallback_reason"):
        msg += (f"\n⚠️ 主提取模型不可用（{ex['llm_fallback_reason']}），本条由兜底提取，准确率较低")
    a = models.build_anchors("", ex.get("title") or "")
    warnings = _receipt_warnings(ex, set(a["versions"]) | a["series"], known_b,
                                 transcript=_read_if_present(p["transcript"]) or "")
    if warnings:
        msg += "".join(f"\n⚠️ {w}" for w in warnings)
        if "vr明细" not in msg:
            msg += f"\n👉 查看明细：vr明细 {aweme_id}"
    db.finalize_task(conn, aweme_id, db.SUCCEEDED, chat_id=chat_id, content=msg)
    _cleanup_media(p)
    return db.SUCCEEDED


_MISSING_CELLS_SHOWN = 5
_LEVEL_ORDER = {lv: i for i, lv in enumerate(["青铜", "白银", "黄金", "钻石", "王者"])}


def _record_ident(r: dict) -> str:
    """记录简写身份：模型 × 等级 编号（丢弃/告警用）。"""
    model = r.get("model_canonical") or ""
    if not model or model == "UNKNOWN":
        model = r.get("model_raw") or "UNKNOWN"
    return f"{model} × {r.get('bug_level') or '?'} {extract_mod._bug_norm(r) or '∅'}"


def _unknown_hints(ex: dict, unknown: list[dict], known) -> str:
    """UNKNOWN 记录的候选版本 + 可粘贴的校正命令（只提示，不改判定）。"""
    aid = ex.get("video_id") or ""
    groups: dict[str, list[str]] = {}
    for r in unknown:
        groups.setdefault(r.get("model_raw") or "", []).append(
            extract_mod.record_id(aid, r)[:8])
    lines: list[str] = []
    for raw, rids in groups.items():
        cands = models.suggest_candidates(raw, known)
        if not cands:
            lines.append(f"{raw or '未知模型'}（记录码：{'、'.join(rids)}；先 vr明细 查看）")
            continue
        names = []
        for s, v, var in cands:
            try:
                names.append(models.compose_canonical(s, v, var))
            except models.ConfigError:
                names.append(f"{s} {v} {var}".strip())
        series, version, variant = cands[0]  # 最新候选，仅作命令示例
        cmd = f"vr确认 {aid} {{rid}}={series}/{version}" + (f"/{variant}" if variant else "")
        lines.append(f"{raw}（候选：{'、'.join(names)}）")
        lines.extend(f"👉 修正：{cmd.format(rid=rid)}" for rid in rids)
    return "\n".join(lines)


_BASIC_RE = re.compile(r"(九|9)\s*(个|道)?\s*基础\s*(bug|题)", re.IGNORECASE)
_BASIC_LEVELS = ("青铜", "白银", "黄金")
_BASIC_TOTAL = 9  # 史山考核基础题 = 3 青铜 + 3 白银 + 3 黄金


def _receipt_warnings(ex: dict, title_series: set[str],
                      known: set[tuple[str, str, str]] | None = None, *,
                      transcript: str = "") -> list[str]:
    """回执告警（只告警，不改决策、不重跑）：丢弃原因聚合、UNKNOWN/空 bug_id 计数、
    名单×bug 疑似漏格（名单与 bug 集合均由记录推断）、标题提到但无任何记录的系列、
    批量描述被合并、基础题 X/9 对账（转写提到「九个基础 bug」时）。
    known：决策时点已知版本集，仅用于给 UNKNOWN 记录提示候选版本与校正命令。"""
    out: list[str] = []
    recs = ex.get("records") or []
    reasons: dict[str, int] = {}
    for d in ex.get("dropped") or []:
        k = str(d.get("reason", ""))[:20]
        reasons[k] = reasons.get(k, 0) + 1
    if ex.get("dropped_count", 0) > 0:
        agg = "、".join(f"{k} {n} 条" for k, n in sorted(reasons.items(), key=lambda x: (-x[1], x[0])))
        out.append(f"丢弃 {ex['dropped_count']} 条：{agg}" if agg else f"丢弃 {ex['dropped_count']} 条")
        lost = [d["record"] for d in ex.get("dropped") or [] if d.get("record")]
        for r in lost[:_MISSING_CELLS_SHOWN]:
            out.append(f"丢失内容：{_record_ident(r)}（该格缺榜）")
    if ex.get("evidence_repaired"):
        out.append(f"证据错字修正 {len(ex['evidence_repaired'])} 条（已降为人工复核，见 vr明细）")
    unknown = [r for r in recs if r.get("model_canonical") == "UNKNOWN"]
    if unknown:
        if known:
            out.append(f"未识别模型 {len(unknown)} 条\n{_unknown_hints(ex, unknown, known)}")
        else:
            out.append(f"未识别模型 {len(unknown)} 条")
    for g in ex.get("batch_merged") or []:
        if len(set(g.get("quotes") or [])) >= 2:
            out.append(f"{g['model']} {g['level']} 有 {g['merged'] + 1} 条批量描述被合并，"
                       f"请在明细核对数量")
    n_nobug = sum(1 for r in recs if not extract_mod._bug_norm(r) and not r.get("batch_slot"))
    if n_nobug:
        out.append(f"缺 bug 编号 {n_nobug} 条")
    tv = extract_mod._title_versions(ex.get("title") or "")
    suspects = [r for r in recs if extract_mod.is_historical_suspect(r, tv)]
    if suspects:
        idents = "；".join(_record_ident(r) for r in suspects[:_MISSING_CELLS_SHOWN])
        out.append(f"疑似历史回顾 {len(suspects)} 条：{idents}（标题只列了该系列的其他版本；"
                   f"不进批量确认，属实请在 vr明细 里逐条确认）")
    # 名单推断排除疑似历史回顾（否则往期版本会被当成本场选手、报出一串假漏提）
    known_recs = [r for r in recs if r.get("model_canonical") != "UNKNOWN"
                  and not extract_mod.is_historical_suspect(r, tv)]
    roster = {r["model_canonical"] for r in known_recs}
    bugs = {(r["bug_level"], extract_mod._bug_norm(r)) for r in known_recs if extract_mod._bug_norm(r)}
    have = {(r["model_canonical"], r["bug_level"], extract_mod._bug_norm(r)) for r in known_recs}
    missing = sorted(((m, lv, b) for m in roster for lv, b in bugs if (m, lv, b) not in have),
                     key=lambda x: (x[0], _LEVEL_ORDER.get(x[1], 99), x[1], x[2]))
    if missing:
        shown = "；".join(f"{m} × {lv} {b}" for m, lv, b in missing[:_MISSING_CELLS_SHOWN])
        more = f" 等 {len(missing)} 格" if len(missing) > _MISSING_CELLS_SHOWN else ""
        out.append(f"疑似漏提：{shown}{more}（按名单推断）")
    for s in sorted(title_series):
        if any(r.get("model_series") == s or r.get("model_canonical", "").startswith(s)
               for r in known_recs):
            continue
        unidentified = [r for r in unknown if models.series_from_raw(r.get("model_raw", "")) == s]
        if unidentified:
            out.append(f"标题提到 {s}，但 {len(unidentified)} 条记录模型未识别（见上）")
        else:
            out.append(f"标题提到 {s} 但无任何记录（疑似漏提）")
    if transcript and _BASIC_RE.search(transcript):
        aid = ex.get("video_id", "")
        for m in sorted(roster):
            n = len({extract_mod.record_id(aid, r) for r in known_recs
                     if r["model_canonical"] == m and r.get("bug_level") in _BASIC_LEVELS})
            if n < _BASIC_TOTAL:
                out.append(f"{m} 基础题只提取到 {n}/{_BASIC_TOTAL} 道（疑似漏提批量公布的题）")
    return out


def _write_decision_snapshot(ex: dict, p: dict, known_b) -> None:
    """把决策时点版本集写回 extract.json（M08）：仅更新 *_at_decision 与 decided_at，
    known_versions_used（提取输入 A）不改写。仅 v2 产物写（旧产物无该字段、不动）。"""
    if ex.get("schema_rev") != extract_mod.SCHEMA_REV:
        return
    ex["known_versions_used_at_decision"] = sorted([list(t) for t in known_b])
    ex["decided_at"] = time.time()
    try:
        util.atomic_write_text(p["extract"], json.dumps(ex, ensure_ascii=False, indent=2))
    except OSError:
        pass


def process_task(conn, task) -> str:
    """处理一个任务，返回落定状态。异常内部转 retryable/terminal。

    恢复起点按产物前推（C3/2j）：产物齐全（transcript + 有效 extract）时跳过上游
    网络/下载/ASR，直接决策+渲染——不因抖音 detail API 临时不通而卡死齐全的任务
    （codex R09 反向依赖上游）。"""
    aweme_id = task["aweme_id"]
    chat_id = task["chat_id"] or ""
    p = _paths(aweme_id)
    Path(p["dir"]).mkdir(parents=True, exist_ok=True)
    try:
        # 恢复捷径：先看最下游产物
        transcript = _read_if_present(p["transcript"])
        if transcript is not None:
            db.set_status(conn, aweme_id, db.EXTRACTING)
            ex = extract_mod.load_valid_extract(p["extract"], transcript=transcript,
                                                expected_video_id=aweme_id)
            if ex is not None:
                return _finish(conn, aweme_id, chat_id, ex, p)

        # 需要 transcript：确保有 video（已在盘则跳过下载，detail 失败不致命）
        deadline = time.monotonic() + config.TASK_BUDGET_S  # C4 任务总预算
        if transcript is None:
            _check_budget(deadline)
            db.set_status(conn, aweme_id, db.DOWNLOADING)
            title = _ensure_video(aweme_id, p, task)
            _check_budget(deadline)
            db.set_status(conn, aweme_id, db.TRANSCRIBING)
            from . import asr
            transcript = asr.video_to_transcript(p["video"], p["wav"], p["transcript"])
        else:
            title = task["title"] or ""

        # extract（缓存读回过 validate，坏则留证重建 C3）
        _check_budget(deadline)
        db.set_status(conn, aweme_id, db.EXTRACTING)
        ex = extract_mod.load_valid_extract(p["extract"], transcript=transcript,
                                            expected_video_id=aweme_id)
        if ex is None:
            known_a = db.list_known_versions(conn)  # 提取输入集合 A（build 前读）
            ex = extract_mod.build_extract(aweme_id=aweme_id, title=title,
                                           transcript=transcript, known=known_a)
            util.atomic_write_text(p["extract"],
                                   json.dumps(ex, ensure_ascii=False, indent=2))
        return _finish(conn, aweme_id, chat_id, ex, p)

    except _Terminal as e:
        conn.rollback()  # C1：清掉任何半完成事务再走终态
        db.finalize_task(conn, aweme_id, db.TERMINAL_FAILED, error=str(e)[:300],
                         chat_id=chat_id, content=f"❌ 处理失败（不再重试）：{e}")
        _cleanup_media(p)
        return db.TERMINAL_FAILED
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        status = db.mark_retry_or_terminal(conn, aweme_id, str(e)[:300], chat_id=chat_id)
        if status == db.TERMINAL_FAILED:
            _cleanup_media(p)
        return status


def reprocess(conn, aweme_id: str) -> str:
    """2g：用现有 transcript 以当前 prompt/别名表重跑提取+决策+渲染（不重开裁决——
    apply_decisions 凭指纹继承 approved/rejected_conflict）。需先取数据目录 flock（调用方）。"""
    p = _paths(aweme_id)
    transcript = _read_if_present(p["transcript"])
    if transcript is None:
        raise extract_mod.ExtractError(f"无 transcript，无法重跑：{aweme_id}")
    task = db.get_task(conn, aweme_id)
    title = _prior_title(p["extract"]) or ((task["title"] if task else "") or "")
    known_a = db.list_known_versions(conn)  # 提取输入集合 A（build 前读）
    ex = extract_mod.build_extract(aweme_id=aweme_id, title=title, transcript=transcript,
                                   asr_model=_prior_asr_model(p["extract"]), known=known_a)
    util.atomic_write_text(p["extract"], json.dumps(ex, ensure_ascii=False, indent=2))
    with lock.publish_lock:
        known_b = db.list_known_versions(conn)
        counts = extract_mod.apply_decisions(conn, aweme_id, ex, known=known_b)
        _write_decision_snapshot(ex, p, known_b)
        render_board(conn)
    return (f"reprocess {aweme_id}: auto_ok={counts['auto_ok']} pending={counts['pending']} "
            f"rev={ex.get('result_rev')}")


def retranscribe(conn, aweme_id: str) -> str:
    """强制用主 ASR（Gladia）重转：删 transcript+extract → 走完整管线重下载+转写+提取+
    渲染。用于修复此前落到兜底 ASR（SenseVoice 糊模型名）的视频。需先取 flock（调用方）。"""
    p = _paths(aweme_id)
    Path(p["transcript"]).unlink(missing_ok=True)
    Path(p["extract"]).unlink(missing_ok=True)
    if db.get_task(conn, aweme_id) is None:  # CLI 手动处理的视频可能无 task 行
        detail = douyin.fetch_detail(aweme_id)
        title = douyin.meta_from_detail(detail)["title"]
        db.insert_task(conn, aweme_id=aweme_id, channel=CHANNEL,
                       raw_link=f"https://www.douyin.com/video/{aweme_id}",
                       chat_id="", sender_id="", title=title)
    db.set_status(conn, aweme_id, db.RECEIVED)
    return process_task(conn, db.get_task(conn, aweme_id))


class _Terminal(Exception):
    """不可重试的失败（超限等）。"""


def _load_board_snapshot(conn) -> tuple[list[dict], set[str]]:
    """调用方须持 publish_lock；读取已校验产物及可见决策。"""
    from channels.token_bug import board
    ch_dir = config.channel_dir(CHANNEL)
    extracts = []
    for ex in board.load_extracts(ch_dir):
        try:  # 单个坏 extract.json 不放倒榜单（cf5 #5）：schema 层校验跳过
            extract_mod.validate_extract(ex)
            extracts.append(ex)
        except extract_mod.ExtractError:
            continue
    return extracts, db.board_visible_ids(conn)


def render_board(conn) -> str:
    """C8 publish_render：读产物→校验→渲染→原子写，全程持发布锁（防并发旧覆盖新）。"""
    from channels.token_bug import board
    ch_dir = config.channel_dir(CHANNEL)
    with lock.publish_lock:
        extracts, visible = _load_board_snapshot(conn)
        md = board.render(extracts, visible, extract_mod.record_id)
        util.atomic_write_text(ch_dir / "board.md", md)
    return md


def build_ability_card(conn) -> tuple[list[str], dict | None]:
    """锁内取一致快照，锁外统计和渲染；不写业务数据。"""
    from channels.token_bug import ability
    with lock.publish_lock:
        extracts, visible = _load_board_snapshot(conn)
    records, videos = ability.collect(extracts, visible, extract_mod.record_id)
    report = ability.compute(records, videos)
    return ability.render_text(report), ability.render_card(report)
