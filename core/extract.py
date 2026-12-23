"""频道无关的提取执行：调 claude CLI、schema 校验、证据子串校验、记录指纹与决策。

术语纠错在这里做（SenseVoice 不支持 hotword）：prompt 注入模型别名表 + 提取后按
别名表二次归一。record_id 用事实字段指纹，不含 confidence（confidence 每次重判）。
"""
from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from jsonschema import Draft202012Validator

from . import config, db, models as models_mod

EXTRACTOR_VERSION = "token_bug/2"
SCHEMA_REV = 2
_CH_DIR = config.ROOT / "channels" / "token_bug"
_PROMPT_PATH = _CH_DIR / "extract_prompt.md"
_MODELS_PATH = _CH_DIR / "models.yml"
_SCHEMA_PATH = config.ROOT / "schemas" / "token_bug.extract.schema.json"
_SCHEMA_V2_PATH = config.ROOT / "schemas" / "token_bug.extract.v2.schema.json"

# 旧轨（无 schema_rev）：既有 schema；v2 轨：新 schema（带 series 三字段 + schema_rev）
_SCHEMA = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
_validator = Draft202012Validator(_SCHEMA)
_record_validator = Draft202012Validator(_SCHEMA["properties"]["records"]["items"])
_SCHEMA_V2 = json.loads(_SCHEMA_V2_PATH.read_text(encoding="utf-8"))
_validator_v2 = Draft202012Validator(_SCHEMA_V2)
_record_validator_v2 = Draft202012Validator(_SCHEMA_V2["properties"]["records"]["items"])


class ExtractError(Exception):
    pass


def _prompt_template() -> str:
    return _PROMPT_PATH.read_text(encoding="utf-8")


def prompt_hash() -> str:
    """prompt 模板 + 模型表的**静态**联合哈希（不含 known_versions；本量入 rid 语义）。"""
    h = hashlib.sha256()
    h.update(_prompt_template().encode())
    h.update(_MODELS_PATH.read_text(encoding="utf-8").encode())
    return h.hexdigest()[:12]


def prompt_full_hash(prompt: str) -> str:
    """实际发送 prompt 的哈希（含注入的 known_versions；溯源用，不入 rid）。"""
    return hashlib.sha256(prompt.encode()).hexdigest()[:12]


def _series_table(data: dict, known: set[tuple[str, str, str]]) -> str:
    """把系列表渲染为 prompt 注入文本：每系列一段（系列名 + 别名 + 昵称 + 变体 + 已知版本）。"""
    known_by_series: dict[str, list[str]] = {}
    for s, v, var in sorted(known):
        try:
            known_by_series.setdefault(s, []).append(
                models_mod.compose_canonical(s, v, var, data=data))
        except models_mod.ConfigError:
            continue
    lines = []
    for series, cfg in data.items():
        parts = [f"- {series}（模板 {cfg['format']}）"]
        aliases = cfg.get("aliases") or []
        nicks = (cfg.get("nicknames") or []) + [
            n for vc in (cfg.get("variants") or {}).values() for n in ((vc or {}).get("nicknames") or [])]
        if aliases:
            parts.append(f"  别名: {', '.join(aliases)}")
        if nicks:
            parts.append(f"  昵称(随期变版本,勿绑版本号): {', '.join(nicks)}")
        variants = list((cfg.get("variants") or {}).keys())
        if variants:
            parts.append(f"  变体: {', '.join(variants)}")
        kv = known_by_series.get(series)
        if kv:
            parts.append(f"  已知版本: {', '.join(kv)}")
        lines.append("\n".join(parts))
    return "\n".join(lines)


def _build_prompt(transcript: str, title: str = "",
                  known: set[tuple[str, str, str]] | None = None,
                  template: str | None = None) -> str:
    """template=None 用当前频道模板（生产路径）；评测脚本可传入旧/候选模板文本。"""
    data = models_mod.load_series()
    series_table = _series_table(data, known or set())
    series_names = "\n".join(f"- {s}" for s in data)
    tpl = _prompt_template() if template is None else template
    return (tpl.replace("{SERIES_LIST}", series_names)
               .replace("{SERIES_TABLE}", series_table)
               .replace("{TITLE}", title or "（无标题）")
               .replace("{TRANSCRIPT}", transcript))


# 每个等级的满分（第1轮做对得满分；机会数=满分）。得分反推轮次：rounds=满分-score+1。
MAX_SCORE = {"青铜": 1, "白银": 1, "黄金": 2, "钻石": 3, "王者": 3}
# 博主可能追加轮次（如王者打平后追加到第5轮）；超出满分轮次做对=已解 0 分。此为防垃圾值的上限。
MAX_ROUND = 9


def derive_solved_rounds(level: str, score: int) -> tuple[bool, int | None]:
    """【旧轨/legacy 用】由等级+得分反推 (solved, rounds)。得分越界返回 (None,None)。
    注意：score=0 一律判 not solved——无法区分「第 maxs+1 轮才解出(白做0分)」与「没做对」，
    这正是 v2 轮次驱动要修的问题（见 derive_from_round）。"""
    maxs = MAX_SCORE.get(level)
    if maxs is None or score < 0 or score > maxs:
        return (None, None)  # type: ignore[return-value]
    if score == 0:
        return (False, None)
    return (True, maxs - score + 1)


def derive_from_round(level: str, solved_round: int) -> tuple[bool, int | None, int | None]:
    """【v2 轮次驱动】由 (等级, 第几轮做对) 反推 (solved, score, rounds)。
    solved_round: 0=没做对；1..maxs=第 n 轮解出（score=maxs-n+1）；maxs+1..MAX_ROUND=常规轮次
    之后（含博主追加轮）才解出（"白做"，已解但 0 分）。越界（<0 或 >MAX_ROUND，或非整数）
    → (None,None,None) 表示无效。
    规则（用户 2026-09 确认）：钻石/王者 1轮=3 2轮=2 3轮=1 4轮=0(已解)；黄金 1轮=2 2轮=1
    3轮=0(已解)；青铜/白银 1轮=1 2轮=0(已解)；0=没做对。追加轮（如王者第5轮）同样已解 0 分。"""
    maxs = MAX_SCORE.get(level)
    if maxs is None or not isinstance(solved_round, int) or solved_round < 0 or solved_round > MAX_ROUND:
        return (None, None, None)  # type: ignore[return-value]
    if solved_round == 0:
        return (False, 0, None)
    return (True, max(0, maxs - solved_round + 1), solved_round)


# bug_id 首字母 → 等级映射（一致性校验；未知前缀不判冲突，避免误伤新命名）
_PREFIX_LEVEL = {"B": "青铜", "S": "白银", "G": "黄金", "D": "钻石", "K": "王者", "W": "王者"}


def _bug_norm(r: dict) -> str:
    return (r.get("bug_id", "") or "").strip().upper()


def _model_key(r: dict) -> str:
    """未知模型用 raw 归一区分，避免不同未知模型误合并同一 rid（C2）。"""
    mc = r.get("model_canonical", "")
    if mc == "UNKNOWN":
        return "UNKNOWN:" + _normalize_quote(r.get("model_raw", ""))
    return mc


def _bug_slot(r: dict) -> str:
    """空 bug_id 用 evidence 指纹占位，避免空 bug_id 相互碰撞合并（C2）。
    批量公布题（batch_slot="<score>-<k>"）按组内序号占位：同一句证据的 N 道题身份互异、与输出顺序无关。"""
    bn = _bug_norm(r)
    if bn:
        return bn
    if r.get("batch_slot"):
        return "b:" + r["batch_slot"]
    return "e:" + hashlib.sha256(_normalize_quote(r.get("evidence_quote", "")).encode()).hexdigest()[:8]


def _attempt_key(aweme_id: str, r: dict) -> str:
    """同一次对战尝试的键（不含 score）：同 attempt 出现不同 score = 矛盾组。"""
    return f"{aweme_id}|{_model_key(r)}|{r['bug_level']}|{_bug_slot(r)}"


def _record_id(aweme_id: str, r: dict) -> str:
    # 身份 = attempt_key + score（编码 solved/rounds）；不含 confidence；顺序无关。
    key = f"{_attempt_key(aweme_id, r)}|{r.get('score')}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _backfill_bug_ids(records: list[dict]) -> tuple[list[dict], int]:
    """空 bug_id 回填：某等级本视频恰好只有 1 个非空 bug_id → 该等级空 bug_id 记录填成它
    （使同格记录 attempt_key 对齐，矛盾组机制才能触发）；0 或 ≥2 个不动；批量记录（batch_slot）不回填。返回新列表（浅拷贝，
    不改入参）与回填条数。"""
    ids: dict[str, set[str]] = {}
    for r in records:
        if _bug_norm(r):
            ids.setdefault(r.get("bug_level"), set()).add(_bug_norm(r))
    out, n = [], 0
    for r in records:
        r = dict(r)
        only = ids.get(r.get("bug_level"), set())
        if not _bug_norm(r) and not r.get("batch_slot") and len(only) == 1:
            r["bug_id"] = next(iter(only))
            n += 1
        out.append(r)
    return out, n


# ---------- 批量公布题（plan batch-bugs D-A）----------
_BATCH_LEVELS = ("青铜", "白银", "黄金")   # 基础题；钻石/王者博主逐题验证，不允许批量
_BASIC_PER_LEVEL = 5                      # 基础题每等级上限（容量闸）：史山考核 3 道、第一代史山 25 题每级 5 道
_BATCH_MAX = 9


def _batch_invalid(r: dict, bc) -> str | None:
    if not isinstance(bc, int) or isinstance(bc, bool) or not 1 <= bc <= _BATCH_MAX:
        return f"batch_count={bc!r} 越界"
    if r.get("bug_level") not in _BATCH_LEVELS:
        return f"{r.get('bug_level')} 不允许批量"
    if _bug_norm(r):
        return "带 bug_id 的记录不能批量"
    return None


def _expand_batches(aweme_id: str, records: list[dict], dropped: list[dict]
                    ) -> tuple[list[dict], list[dict]]:
    """把带 _batch_count 的记录确定性展开（与输出顺序无关）：
    按 (model_key, 等级, score) 分组，组内**取最大 N**（同组多条视为同一批题的重复描述，保守合并）；
    证据取 N 最大者，平局取归一化 quote 最小、再取原文最小；confidence 取组内最小再封顶 0.6；
    容量闸：点名编号数 + 该等级各组 N 之和 > _BASIC_PER_LEVEL(5) → 该模型该等级 batch 全丢（点名记录保留）。
    展开记录写 batch_slot="<score>-<k>"。返回 (新记录列表, batch_merged)。"""
    plain = [r for r in records if "_batch_count" not in r]
    groups: dict[tuple, list[dict]] = {}
    for r in records:
        if "_batch_count" in r:
            groups.setdefault((_model_key(r), r["bug_level"], r["score"]), []).append(r)
    if not groups:
        return plain, []
    named: dict[tuple, set] = {}
    for r in plain:
        if _bug_norm(r):
            named.setdefault((_model_key(r), r["bug_level"]), set()).add(_bug_norm(r))
    chosen: dict[tuple, tuple[int, dict, list[dict]]] = {}
    for key, rs in groups.items():
        src = min(rs, key=lambda r: (-r["_batch_count"], _normalize_quote(r["evidence_quote"]),
                                     r["evidence_quote"]))
        chosen[key] = (src["_batch_count"], src, rs)
    load: dict[tuple, int] = {}
    for (mk, lv, _sc), (n, _src, _rs) in chosen.items():
        load[(mk, lv)] = load.get((mk, lv), 0) + n
    out, merged_info = list(plain), []
    for key in sorted(chosen, key=lambda k: (k[0], k[1], -k[2])):
        n, src, rs = chosen[key]
        mk, lv, sc = key
        if len(named.get((mk, lv), set())) + load[(mk, lv)] > _BASIC_PER_LEVEL:
            for r in rs:
                rec = {k: v for k, v in r.items() if k != "_batch_count"}
                dropped.append({"record": dict(rec, batch_count=r["_batch_count"]),
                                "reason": "batch 超容量"})
            continue
        conf = min(min(r.get("confidence", 0) for r in rs), SEGMENTED_CONFIDENCE_CAP)
        base = {k: v for k, v in src.items() if k != "_batch_count"}
        for k in range(1, n + 1):
            out.append(dict(base, bug_id="", batch_slot=f"{sc}-{k}", confidence=conf))
        if len(rs) > 1:
            merged_info.append({"model": src.get("model_canonical") if src.get("model_canonical") != "UNKNOWN"
                                else src.get("model_raw", ""),
                                "level": lv, "score": sc, "merged": len(rs) - 1,
                                "quotes": sorted({r["evidence_quote"] for r in rs})})
    return out, merged_info


def _bug_prefix_conflict(r: dict) -> bool:
    """bug_id 已知前缀却指向别的等级（如 G005 标成钻石）→ 冲突（降 pending）。
    未知前缀不判冲突（可能是新命名规则）。"""
    bn = _bug_norm(r)
    if not bn:
        return False
    mapped = _PREFIX_LEVEL.get(bn[0])
    return mapped is not None and mapped != r.get("bug_level")


def _providers() -> list[tuple[str, str | None]]:
    """按后端返回 (transport, model) 尝试链（主在前，兜底在后）。
    agy 后端：LLM_MODEL 走 agy 主通道（可为 `latest:<glob>`），LLM_MODEL_FALLBACK 走 :8317 兜底。"""
    if config.LLM_BACKEND == "claude":
        return [("claude", None)]
    if config.LLM_BACKEND == "agy":
        return [("agy", config.LLM_MODEL),
                *[("openai", m) for m in config.LLM_MODEL_FALLBACK]]
    return [("openai", m) for m in [config.LLM_MODEL, *config.LLM_MODEL_FALLBACK]]


def _dispatch(transport: str, model: str | None, prompt: str, *, timeout: int) -> str:
    if transport == "agy":
        return _call_agy(prompt, timeout=timeout, model=model)
    if transport == "claude":
        return _call_claude(prompt, timeout=timeout)
    return _call_openai(prompt, timeout=timeout, model=model)


# ---------- agy 模型「跟随最新」：LLM_MODEL=latest:<glob>（agy 无 latest 别名）----------
_LATEST_PREFIX = "latest:"
_LATEST_TTL = 6 * 3600        # 解析结果缓存
_BAD_TTL = 6 * 3600           # 报 invalid 的模型拉黑时长
_RERESOLVE_MIN_GAP = 600      # 坏模型期内重新解析的最小间隔
_latest_lock = threading.Lock()
_latest_cache: dict[str, tuple[str, float]] = {}   # glob -> (model, resolved_at)
_bad_models: dict[str, float] = {}                 # model -> marked_at
_last_resolve_try: dict[str, float] = {}           # glob -> 上次解析尝试时刻


class ModelResolveError(Exception):
    pass


def _agy_models() -> list[str]:
    """`agy models` 第一列（tab 分隔）。失败抛 ModelResolveError。"""
    try:
        rc, out, err = _run_cli([config.AGY_BIN, "models"], timeout=30, env=_agy_env(),
                                name="agy models", cwd=_empty_cwd())
    except ExtractError as e:
        raise ModelResolveError(str(e)) from e
    if rc != 0:
        raise ModelResolveError(f"agy models 退出码 {rc}: {err[:200]}")
    ids = [ln.split("\t", 1)[0].strip() for ln in out.splitlines() if "\t" in ln]
    if not ids:
        raise ModelResolveError("agy models 无模型行")
    return ids


def _pick_latest(ids: list[str], glob: str, bad: set[str]) -> str | None:
    """glob 中 `*` 匹配到的片段须是纯数字版本（3.8 / 3.10）；按数字元组取最大，并列取 id 字典序最大。"""
    rx = re.compile("^" + re.escape(glob).replace(r"\*", r"(\d+(?:\.\d+)*)") + "$")
    best = None
    for mid in ids:
        if mid in bad:
            continue
        m = rx.match(mid)
        if not m:
            continue
        key = (tuple(int(x) for g in m.groups() for x in g.split(".")), mid)
        if best is None or key > best:
            best = key
    return best[1] if best else None


def resolve_agy_model(spec: str, *, force: bool = False) -> str:
    """把 LLM_MODEL 解析成 agy 真实模型 id。显式名原样返回；`latest:<glob>` 见 plan batch-bugs D-E 状态表。
    解析失败且无可用旧值 → ModelResolveError（调用方走兜底，分类 resolve_failed）。"""
    if not spec or not spec.startswith(_LATEST_PREFIX):
        return spec
    glob = spec[len(_LATEST_PREFIX):]
    now = time.time()
    with _latest_lock:
        for mdl, t in list(_bad_models.items()):
            if now - t > _BAD_TTL:
                del _bad_models[mdl]
        cached = _latest_cache.get(glob)
        if cached and not force and now - cached[1] < _LATEST_TTL and cached[0] not in _bad_models:
            return cached[0]
        if (cached and cached[0] in _bad_models and not force
                and now - _last_resolve_try.get(glob, 0) < _RERESOLVE_MIN_GAP):
            raise ModelResolveError(f"{cached[0]} 已失效，{_RERESOLVE_MIN_GAP}s 内不重复解析")
        _last_resolve_try[glob] = now
        try:
            picked = _pick_latest(_agy_models(), glob, set(_bad_models))
        except ModelResolveError:
            picked = None
        if picked:
            _latest_cache[glob] = (picked, now)
            return picked
        if cached and cached[0] not in _bad_models:
            return cached[0]  # 解析失败沿用上次成功值
        raise ModelResolveError(f"latest:{glob} 无可用模型")


def _reset_latest_cache() -> None:
    """测试/进程重启语义：清空解析缓存与坏模型标记。"""
    with _latest_lock:
        _latest_cache.clear()
        _bad_models.clear()
        _last_resolve_try.clear()


def _classify_failure(e: Exception) -> str:
    """主通道失败原因 → 固定分类（不把原始错误文本带进回执/extract）。"""
    msg = str(e).lower()
    if isinstance(e, ModelResolveError):
        return "resolve_failed"
    if "invalid model selection" in msg or "not recognized as a known model" in msg:
        return "invalid_model"
    if "超时" in msg or "timeout" in msg or "timed out" in msg:
        return "timeout"
    if "返回空" in msg or "no output produced" in msg:
        return "empty_output"
    if any(k in msg for k in ("auth", "401", "403", "sign in", "unauthorized")):
        return "auth"
    return "other"


def _call_llm(prompt: str, *, timeout: int | None = None) -> tuple[str, str, str | None]:
    """主通道 + 兜底链；每个尝试重试一次（偶发超时/空返回/授权不可用）。
    返回 (文本, 实际 "transport:model", 降级分类|None)：结果来自兜底时带主通道失败分类。"""
    timeout = timeout or config.LLM_TIMEOUT
    last: Exception | None = None
    primary_fail: str | None = None
    for idx, (transport, model) in enumerate(_providers()):
        spec = model
        for attempt in range(2):
            try:
                if transport == "agy":
                    model = resolve_agy_model(spec)
                out = _dispatch(transport, model, prompt, timeout=timeout)
                if out.strip():
                    return out, f"{transport}:{model or 'default'}", (primary_fail if idx else None)
                last = ExtractError("LLM 返回空")
            except ModelResolveError as e:
                last = e
                break
            except ExtractError as e:
                last = e
                cls = _classify_failure(e)
                if transport == "agy" and cls == "invalid_model" and spec and spec.startswith(_LATEST_PREFIX):
                    # 选中的模型下线：拉黑并强制重新解析一次（每次调用至多一次），新模型再试
                    with _latest_lock:
                        _bad_models[model] = time.time()
                    try:
                        if resolve_agy_model(spec, force=True) != model and attempt == 0:
                            continue
                    except ModelResolveError:
                        pass
                    break
                # 授权不可用/服务不可用/模型无效 → 直接切下一个通道
                if cls == "invalid_model" or any(
                        k in str(e) for k in ("auth_unavailable", "503", "unavailable")):
                    break
        if idx == 0 and last is not None:
            primary_fail = _classify_failure(last)
    raise last or ExtractError("LLM 调用失败")


def _agy_env() -> dict:
    env = dict(os.environ)
    if config.AGY_PROXY:
        env["HTTPS_PROXY"] = config.AGY_PROXY
        env["HTTP_PROXY"] = config.AGY_PROXY
        env.setdefault("NO_PROXY", "127.0.0.1,localhost")
    return env


_EMPTY_CWD: str | None = None


def _empty_cwd() -> str:
    """agy 子进程的工作目录：进程内复用一个空临时目录（在仓库目录下跑时模型会尝试调工具、
    被 headless 拒绝 → 空输出）。"""
    global _EMPTY_CWD
    if _EMPTY_CWD is None or not os.path.isdir(_EMPTY_CWD):
        _EMPTY_CWD = tempfile.mkdtemp(prefix="vreader-agy-")
    return _EMPTY_CWD


def _call_agy(prompt: str, *, timeout: int = 300, model: str | None = None) -> str:
    """调 agy（Antigravity CLI）print 模式，返回模型文本。生产直连不通，按
    config.AGY_PROXY 注入 HTTP 代理 env（agy 是 Go 二进制，认标准 HTTPS_PROXY）。
    cwd 为空临时目录；输出含 `no output produced`（工具被 headless 拒绝）按错误处理。"""
    cmd = [config.AGY_BIN, "-p", prompt, "--model", model or resolve_agy_model(config.LLM_MODEL),
           "--print-timeout", f"{timeout}s"]
    rc, out, err = _run_cli(cmd, timeout=timeout + 30, env=_agy_env(), name="agy CLI",
                            cwd=_empty_cwd())
    if rc != 0:
        raise ExtractError(f"agy CLI 退出码 {rc}: {err[:300]}")
    if "no output produced" in out or "no output produced" in err:
        raise ExtractError("agy 无输出（no output produced）")
    return out or ""


def _run_cli(cmd: list[str], *, timeout: int, env: dict | None = None,
             name: str = "CLI", cwd: str | None = None) -> tuple[int, str, str]:
    """跑外部 CLI（自立进程组）；超时 killpg 杀整棵执行树后代，避免遗留 ffmpeg 等孤儿。"""
    import signal
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=env, start_new_session=True, cwd=cwd)
    except FileNotFoundError as e:
        raise ExtractError(f"{name} 未找到: {cmd[0]}") from e
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)  # 杀整组（含后代）
        except (ProcessLookupError, OSError):
            pass
        try:
            proc.communicate(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        raise ExtractError(f"{name} 超时") from e
    return proc.returncode, out or "", err or ""


def _call_openai(prompt: str, *, timeout: int = 300, model: str | None = None) -> str:
    """调 OpenAI 兼容端点（:8317 cliproxy 的 oc-qwen3.8-flash 等）。"""
    import urllib.request
    import urllib.error
    model = model or config.LLM_MODEL
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
    }).encode()
    # cliproxy 的 opencode 出口（oc-* 及 glm-5.3 等不带前缀的）强制要会话头；任意 UUID、仅路由用，
    # 其他模型忽略，故一律带上
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {config.LLM_API_KEY}",
        "x-opencode-session": str(uuid.uuid4()),
    }
    req = urllib.request.Request(
        config.LLM_BASE_URL.rstrip("/") + "/chat/completions", data=body,
        method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.URLError as e:
        raise ExtractError(f"LLM 请求失败: {e}") from e
    except (TimeoutError, OSError) as e:  # 读响应超时/连接中断：须转 ExtractError 才会走兜底链
        raise ExtractError(f"LLM 请求超时或中断: {e}") from e
    except json.JSONDecodeError as e:
        raise ExtractError(f"LLM 响应非 JSON: {e}") from e
    if data.get("error"):
        raise ExtractError(f"LLM 错误: {data['error']}")
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError) as e:
        raise ExtractError(f"LLM 响应缺 content: {str(data)[:200]}") from e


def _call_claude(prompt: str, *, timeout: int = 300) -> str:
    """调 claude CLI，返回助手文本。"""
    rc, out, err = _run_cli(
        [config.CLAUDE_BIN, "-p", prompt, "--output-format", "json"],
        timeout=timeout, name="claude CLI")
    if rc != 0:
        raise ExtractError(f"claude CLI 退出码 {rc}: {err[:300]}")
    try:
        env = json.loads(out)
    except json.JSONDecodeError as e:
        raise ExtractError(f"claude CLI 输出非 JSON: {out[:200]}") from e
    return env.get("result") or env.get("text") or ""


def _parse_records_json(text: str) -> list[dict]:
    """从助手文本里抠出 JSON 对象并取 records。"""
    t = text.strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.MULTILINE).strip()
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end < 0:
        raise ExtractError(f"提取输出中无 JSON 对象: {text[:200]}")
    try:
        obj = json.loads(t[start:end + 1])
    except json.JSONDecodeError as e:
        raise ExtractError(f"提取 JSON 解析失败: {e}") from e
    recs = obj.get("records")
    if not isinstance(recs, list):
        raise ExtractError("提取 JSON 缺 records 数组")
    return recs


def _normalize_quote(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


# 分段证据（省略号拼接的有序多段原文）：兜底接受，但强制人工复核（confidence 封顶）
_SEGMENT_MIN_LEN = 8
_SEGMENT_MAX_GAP = 800
SEGMENTED_CONFIDENCE_CAP = 0.6

# 剥掉 LLM 自加的证据前缀后至少要保留的长度（与 prompt 的「≥12 字」一致，防剥出碎片引文）
_STRIP_MIN_LEN = 12
_LABEL_JOIN = r"[\s\-_·:：]*"


def _strip_own_bug_label(quote: str, level: str, bug_id: str) -> tuple[str, str] | None:
    """剥掉 LLM 自加在证据开头的「本条等级 + 本条编号」前缀（如 王者BUGK005…）。

    仅当开头恰为本条自己的 level + bug_id（容许空格/「BUG」/分隔符，忽略大小写）时返回
    (剥后引文, 原前缀)；编号不符（如 王者BUG003 配 K005）或剥后过短 → None。"""
    if not level or not bug_id:
        return None
    raw = quote or ""
    lead = len(raw) - len(raw.lstrip())
    pat = rf"^{re.escape(level)}{_LABEL_JOIN}(?:bug{_LABEL_JOIN})?{re.escape(bug_id)}"
    m = re.match(pat, raw[lead:], re.IGNORECASE)
    if m is None:
        return None
    rest = raw[lead + m.end():].lstrip(" \t\r\n:：-·_")
    if len(_normalize_quote(rest)) < _STRIP_MIN_LEN:
        return None
    return rest, m.group(0)


def _evidence_segments(quote: str) -> list[str]:
    """按省略号（... / …）切段，每段归一化，去空段。"""
    segs = (_normalize_quote(x) for x in re.split(r"\.{3,}|…+", quote or ""))
    return [x for x in segs if x]


def _evidence_in_transcript(quote: str, norm_tx: str) -> bool:
    """证据是否为转写原文：单段 = 归一化子串（原口径）；多段 = 每段 ≥8 字，且存在一组
    按序出现位置（后段起点 ≥ 前段终点、间隔 ≤800，偏移按归一化字符串计）。
    每段枚举全部出现位置做可行性传播（不做首次出现贪心）。"""
    segs = _evidence_segments(quote)
    if len(segs) <= 1:
        return _normalize_quote(quote) in norm_tx
    if any(len(x) < _SEGMENT_MIN_LEN for x in segs):
        return False
    ends: list[int] | None = None  # 上一段所有可行出现的终点
    for seg in segs:
        starts = [m.start() for m in re.finditer(f"(?={re.escape(seg)})", norm_tx)]
        if ends is not None:
            starts = [p for p in starts
                      if any(e <= p <= e + _SEGMENT_MAX_GAP for e in ends)]
        if not starts:
            return False
        ends = [p + len(seg) for p in starts]
    return True


def validate_extract(extract: dict, *, transcript: str | None = None,
                     expected_video_id: str | None = None, data: dict | None = None) -> None:
    """统一产物校验入口（C3/M06 双轨）：读回缓存/reprocess 前必过，否则视为不可信。
    判轨单位是**整个文件**（envelope 定轨，M13）：
    - 有 schema_rev → **只接受 2**（未知修订一律拒），按 v2 全套校验（每条须带 series
      三字段且 compose(series,version,variant)==canonical，或 UNKNOWN 三字段空）。
    - 无 schema_rev（旧产物）→ canonical 必须 ∈ 冻结 LEGACY_CANONICALS ∪ {UNKNOWN}。
    公共：video_id 匹配 + 逐记录 schema + derive 一致 + evidence 归一非空(≥4)且子串。
    data：系列表覆盖（仅校正命令提交前预校验新变体用）；None=load_series()。
    失败抛 ExtractError。"""
    rev = extract.get("schema_rev")
    if rev is not None and rev != SCHEMA_REV:
        raise ExtractError(f"未知 schema_rev: {rev}（只接受 {SCHEMA_REV}）")
    v2 = rev is not None
    validator = _validator_v2 if v2 else _validator
    rec_validator = _record_validator_v2 if v2 else _record_validator
    errs = sorted(validator.iter_errors(extract), key=lambda e: list(e.path))
    if errs:
        raise ExtractError(f"envelope schema: {errs[0].message}")
    if expected_video_id is not None and extract.get("video_id") != expected_video_id:
        raise ExtractError(f"video_id 不匹配: {extract.get('video_id')} != {expected_video_id}")
    data = (data if data is not None else models_mod.load_series()) if v2 else None
    norm_tx = _normalize_quote(transcript) if transcript is not None else None
    for r in extract["records"]:
        rerrs = sorted(rec_validator.iter_errors(r), key=lambda e: list(e.path))
        if rerrs:
            raise ExtractError(f"record schema: {rerrs[0].message}")
        if v2:  # 轮次驱动：solved/score/rounds 必须与 solved_round 一致
            solved, score, rounds = derive_from_round(r.get("bug_level"), r.get("solved_round"))
            if (solved is None or r.get("solved") != solved
                    or r.get("score") != score or r.get("rounds") != rounds):
                raise ExtractError(
                    f"solved/score/rounds 与 solved_round 不一致: {r.get('bug_level')} "
                    f"solved_round={r.get('solved_round')}")
        else:  # legacy：得分驱动
            solved, rounds = derive_solved_rounds(r.get("bug_level"), r.get("score"))
            if solved is None or r.get("solved") != solved or r.get("rounds") != rounds:
                raise ExtractError(
                    f"solved/rounds 与 score 不一致: {r.get('bug_level')} score={r.get('score')}")
        _validate_canonical(r, v2, data)
        q = _normalize_quote(r.get("evidence_quote", ""))
        if len(q) < 4:
            raise ExtractError("evidence 归一后过短(<4)")
        if norm_tx is not None and not _evidence_in_transcript(r.get("evidence_quote", ""), norm_tx):
            raise ExtractError("evidence 非转写子串")


def _validate_canonical(r: dict, v2: bool, data: dict | None) -> None:
    mc = r["model_canonical"]
    if not v2:
        if mc not in models_mod.LEGACY_CANONICALS and mc != "UNKNOWN":
            raise ExtractError(f"legacy canonical 非法（不在冻结名单也非 UNKNOWN）: {mc}")
        return
    s, v, var = r.get("model_series", ""), r.get("model_version", ""), r.get("model_variant", "")
    if mc == "UNKNOWN":
        if s or v or var:
            raise ExtractError("UNKNOWN 记录 series/version/variant 必须为空")
        return
    if not (s and v):
        raise ExtractError(f"v2 记录缺 series/version: {mc}")
    try:
        composed = models_mod.compose_canonical(s, v, var, data=data)
    except models_mod.ConfigError as e:
        raise ExtractError(f"v2 记录三元组无法拼合: {e}") from e
    if composed != mc:
        raise ExtractError(f"compose(series,version,variant)≠canonical: {composed} != {mc}")


def load_valid_extract(extract_path: str, *, transcript: str | None = None,
                       expected_video_id: str | None = None) -> dict | None:
    """读回缓存 extract.json 并校验（C3 留证重建）：不存在/空/坏 → 返回 None，坏文件
    另存为 .bad.<ts> 保留证据（下游据此重新提取）。校验通过才返回 dict。"""
    p = Path(extract_path)
    if not p.exists() or p.stat().st_size == 0:
        return None
    try:
        ex = json.loads(p.read_text(encoding="utf-8"))
        validate_extract(ex, transcript=transcript, expected_video_id=expected_video_id)
        return ex
    except (json.JSONDecodeError, ExtractError, OSError) as e:
        try:
            p.rename(p.with_suffix(f".json.bad.{int(time.time())}"))
        except OSError:
            pass
        print(f"[extract] 缓存 extract.json 校验失败，留证重建: {e}", flush=True)
        return None


def _fuzzy_evidence_span(quote: str, transcript: str) -> tuple[str, int] | None:
    """Find one near matching original transcript span for a single evidence segment.

    Sellers DP allows the match to start anywhere. Each cell carries the smallest
    and largest start of its cheapest paths, enough to detect disjoint best spans.
    """
    segments = _evidence_segments(quote)
    if len(segments) != 1 or len(segments[0]) < 20:
        return None
    needle = segments[0]
    limit = min(3, len(needle) // 20)
    idx_map = [i for i, char in enumerate(transcript) if not char.isspace()]
    norm_tx = "".join(transcript[i] for i in idx_map)
    if not norm_tx:
        return None

    # (distance, earliest start, latest start) for each needle prefix.
    prev = [(i, 0, 0) for i in range(len(needle) + 1)]
    best = limit + 1
    first_start = last_start = first_end = last_end = 0
    for end, char in enumerate(norm_tx, 1):
        curr = [(0, end, end)]
        for i, wanted in enumerate(needle, 1):
            deletion = curr[i - 1][0] + 1
            insertion = prev[i][0] + 1
            substitution = prev[i - 1][0] + (wanted != char)
            distance = min(deletion, insertion, substitution)
            tied = [cell for cost, cell in (
                (deletion, curr[i - 1]), (insertion, prev[i]),
                (substitution, prev[i - 1])) if cost == distance]
            curr.append((distance, min(cell[1] for cell in tied),
                         max(cell[2] for cell in tied)))
        distance, earliest, latest = curr[-1]
        if distance < best:
            best = distance
            first_start, last_start = earliest, latest
            first_end = last_end = end
        elif distance == best:
            first_start = min(first_start, earliest)
            last_start = max(last_start, latest)
            first_end = min(first_end, end)
            last_end = end
        prev = curr
    if best == 0 or best > limit or last_start >= first_end:  # 0：仅差省略号等非文字，维持丢弃
        return None
    return transcript[idx_map[first_start]:idx_map[last_end - 1] + 1], best


def build_extract(*, aweme_id: str, title: str, transcript: str,
                  claude_text: str | None = None, asr_model: str | None = None,
                  known: set[tuple[str, str, str]] | None = None) -> dict:
    """把 LLM 输出组装为 v2 extract 对象并做全部校验；不写库。校验失败抛 ExtractError。
    LLM 输出 model_raw + model_series/version/variant（不出 canonical）；代码经**提及锚定**
    解析出 canonical + 归一三元组（M02/M03）。
    known：本次注入 prompt 的已知版本三元组集合（溯源 known_versions_used，M08）；None=空。
    asr_model：显式指定该转写的 ASR 引擎（reprocess 不重转时传原引擎）。"""
    known = known or set()
    data = models_mod.load_series()
    anchors = models_mod.build_anchors(transcript, title, data=data)
    prompt = _build_prompt(transcript, title, known=known)
    llm_model, fallback_reason = None, None
    if claude_text is None:
        claude_text, llm_model, fallback_reason = _call_llm(prompt)
    raw_records = _parse_records_json(claude_text)

    norm_tx = _normalize_quote(transcript)
    records, dropped, evidence_repaired = [], [], []
    for r in raw_records:
        r = dict(r)
        # 批量公布题（D-A）：LLM 用 batch_count 表达「N 道未念编号、结果相同的题」，展开在循环后做
        bc = r.pop("batch_count", None)
        if bc is not None:
            bad = _batch_invalid(r, bc)
            if bad:
                dropped.append({"record": dict(r, batch_count=bc), "reason": f"batch 非法: {bad}"})
                continue
        # 提及锚定解析（LLM 的 raw/series/version/variant 不可信，须过源文本锚定）
        canonical, series, version, variant = models_mod.resolve_record(
            r.get("model_raw", ""), r.get("model_series", ""),
            r.get("model_version", ""), r.get("model_variant", ""), anchors,
            data=data, known=known)
        r["model_canonical"] = canonical
        r["model_series"], r["model_version"], r["model_variant"] = series, version, variant
        # 轮次驱动（v2）：LLM 出「第几轮做对」，代码反推 solved/score/rounds（确定性）
        level, sr = r.get("bug_level"), r.get("solved_round")
        if not isinstance(sr, int):
            dropped.append({"record": r, "reason": f"solved_round 非整数: {sr}"})
            continue
        solved, score, rounds = derive_from_round(level, sr)
        if solved is None:
            dropped.append({"record": r, "reason": f"{level} solved_round={sr} 越界"})
            continue
        r["solved"], r["score"], r["rounds"] = solved, score, rounds
        # 逐记录校验：坏记录丢弃（不入榜），不拖垮整条视频
        rerrs = sorted(_record_validator_v2.iter_errors(r), key=lambda e: list(e.path))
        if rerrs:
            dropped.append({"record": r, "reason": rerrs[0].message})
            continue
        # 证据必须是转写原文（归一化后子串；或省略号分隔的有序多段）
        original_quote = r.get("evidence_quote", "")
        quote = original_quote
        if not _evidence_in_transcript(quote, norm_tx):
            # LLM 常在证据开头自加「等级+编号」（王者BUGK005…），剥离后再校（P0-1）
            hit = _strip_own_bug_label(quote, r.get("bug_level") or "", r.get("bug_id") or "")
            if hit is not None:
                quote = hit[0]
        if not _evidence_in_transcript(quote, norm_tx):
            repaired = _fuzzy_evidence_span(quote, transcript)
            if repaired is None:
                dropped.append({"record": r, "reason": "evidence 非转写子串"})
                continue
            matched_quote, edits = repaired
            if not _evidence_in_transcript(matched_quote, norm_tx):
                dropped.append({"record": r, "reason": "evidence 非转写子串"})
                continue
            r["evidence_quote"] = matched_quote
            r["confidence"] = min(r["confidence"], SEGMENTED_CONFIDENCE_CAP)
            evidence_repaired.append({"original_quote": original_quote,
                                      "matched_quote": matched_quote, "edits": edits})
        else:
            if quote != original_quote:
                # 剥前缀后精确命中：引文仍是原文，不降置信度
                r["evidence_quote"] = quote
            if len(_evidence_segments(quote)) > 1:
                # 分段证据只证明每段是原文、证明不了拼起来支持结论 → 强制人工复核
                r["confidence"] = min(r.get("confidence", 0), SEGMENTED_CONFIDENCE_CAP)
        if bc is not None:
            r["_batch_count"] = bc
        records.append(r)
    records, batch_merged = _expand_batches(aweme_id, records, dropped)
    records, n_backfill = _backfill_bug_ids(records)
    if n_backfill:
        print(f"[extract] bug_id 回填 {n_backfill} 条", flush=True)

    used = sorted([list(t) for t in known])
    extract = {
        "schema_rev": SCHEMA_REV,
        "video_id": aweme_id,
        "title": title,
        "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "extractor_version": EXTRACTOR_VERSION,
        "prompt_hash": prompt_hash(),
        "prompt_full_hash": prompt_full_hash(prompt),
        "known_versions_used": used,
        "known_versions_snapshot": _snapshot(known),
        "asr_model": asr_model or _asr_model_id(),
        "records": records,
        "dropped_count": len(dropped),
        "dropped": dropped,
        "evidence_repaired": evidence_repaired,
    }
    if batch_merged:
        extract["batch_merged"] = batch_merged
    if llm_model:
        extract["llm_model"] = llm_model
    if fallback_reason:
        extract["llm_fallback_reason"] = fallback_reason
    extract["result_rev"] = result_rev(aweme_id, records)
    # 空 records 不再当失败重试（agy M-02/cf5#11）：显式 no_content 终态成功。
    if not records:
        extract["no_content"] = True
    errs = sorted(_validator_v2.iter_errors(extract), key=lambda e: list(e.path))
    if errs:
        raise ExtractError(f"extract schema 校验失败: {errs[0].message}")
    return extract


def _snapshot(known: set[tuple[str, str, str]]) -> str:
    """已知版本集摘要（sha256 前 12 位，顺序无关）。"""
    payload = "|".join("/".join(t) for t in sorted(known))
    return hashlib.sha256(payload.encode()).hexdigest()[:12]


_LEVEL_WORDS = ["青铜", "白银", "黄金", "钻石", "王者"]
_HOTWORD_CAP = 100


def gladia_hotwords(conn=None) -> list[str]:
    """Gladia 热词（预算与运维）：系列裸名 + 等级词**固定保留**（不参与截断），剩余名额
    给拼合 canonical——按 known_versions.created_at 降序、同时间按三元组字典序，总量截断至
    100。conn=None 时开只读短连接读已提交版本集（读消费点，M05）；库缺失则仅返回固定词。"""
    data = models_mod.load_series()
    fixed = list(data.keys()) + _LEVEL_WORDS
    close = False
    if conn is None:
        try:
            conn = db.connect(str(config.DATA_DIR / "vreader.db"))
            close = True
        except Exception:  # noqa: BLE001
            conn = None
    canon: list[str] = []
    if conn is not None:
        try:
            rows = db.known_versions_rows(conn)
            rows = sorted(rows, key=lambda r: (-r["created_at"], r["series"],
                                               r["version"], r["variant"]))
            for r in rows:
                try:
                    canon.append(models_mod.compose_canonical(
                        r["series"], r["version"], r["variant"], data=data))
                except models_mod.ConfigError:
                    pass
        except Exception:  # noqa: BLE001 库无表/损坏 → 仅固定词
            pass
        finally:
            if close:
                conn.close()
    budget = max(0, _HOTWORD_CAP - len(fixed))
    return fixed + canon[:budget]


def _asr_model_id() -> str:
    try:
        from . import asr
        return asr.model_id()
    except Exception:
        return "SenseVoiceSmall"


def _dedup_records(aweme_id: str, records: list[dict]) -> tuple[dict[str, dict], int]:
    """规则1 完全重复（同 rid）：留 confidence 最高，其余计 dup。顺序无关。
    返回 (rid→record, dup_count)。"""
    by_rid: dict[str, dict] = {}
    dup = 0
    for r in records:
        rid = _record_id(aweme_id, r)
        if rid not in by_rid:
            by_rid[rid] = r
        else:
            dup += 1
            if r.get("confidence", 0) > by_rid[rid].get("confidence", 0):
                by_rid[rid] = r
    return by_rid, dup


def _conflict_rids(aweme_id: str, by_rid: dict[str, dict]) -> set[str]:
    """规则2 矛盾组：同 attempt_key 出现多个不同 score（rid 不同）→ 全组成员冲突。"""
    groups: dict[str, list[str]] = {}
    for rid, r in by_rid.items():
        groups.setdefault(_attempt_key(aweme_id, r), []).append(rid)
    out: set[str] = set()
    for members in groups.values():
        if len(members) > 1:
            out.update(members)
    return out


def _record_triple(r: dict) -> tuple[str, str, str] | None:
    """v2 记录的 (series,version,variant)；旧记录（无 model_series 字段）→ None。"""
    if "model_series" not in r:
        return None
    return (r.get("model_series", ""), r.get("model_version", ""), r.get("model_variant", ""))


def _title_versions(title: str) -> dict[str, set[str]]:
    """标题里的 (系列→版本) 提及，版本已过 norm_version + version_map 并补 .0 孪生。"""
    if not title:
        return {}
    data = models_mod.load_series()
    out: dict[str, set[str]] = {}
    for s, vs in models_mod.build_anchors("", title, data=data)["title_versions"].items():
        for v in vs:
            mv = models_mod._apply_version_map(s, models_mod.norm_version(v), data)
            out.setdefault(s, set()).update(x for x in (mv, models_mod._dot0_twin(mv)) if x)
    return out


def is_historical_suspect(r: dict, title_versions: dict[str, set[str]]) -> bool:
    """疑似历史回顾：标题点了本系列的版本，但本条版本不在其中（如标题 GLM5.4、记录 GLM 5.3，
    多为博主拿往期成绩对比）。标题没提本系列、或没给版本 → 不判（标题常只列部分选手）。"""
    tri = _record_triple(r)
    if tri is None or r.get("model_canonical") == "UNKNOWN" or not tri[1]:
        return False
    tv = title_versions.get(tri[0])
    return bool(tv) and tri[1] not in tv


def _classify(r: dict, is_conflict: bool,
              known: set[tuple[str, str, str]] | None, suspect: bool = False) -> str:
    """新记录的初始决策（裁决恒存的不走此处）。known=None 时不做新版本判定
    （旧记录/未传集合场景）。已知版本只免除「新版本」这一项，低置信/空bug_id/冲突照旧。"""
    if is_conflict:
        return db.PENDING_CONFLICT
    if r.get("model_canonical") == "UNKNOWN":
        return db.PENDING_UNKNOWN                 # 2c' 模型未知 → 待补别名表
    if suspect:
        return db.PENDING_SUSPECT                 # 疑似历史回顾 → 批量排除，逐条确认
    tri = _record_triple(r)
    if known is not None and tri is not None and tri not in known:
        return db.PENDING_NEW_VERSION              # M04 合法三元组但版本未登记 → 首次确认
    if not _bug_norm(r):
        return db.PENDING                          # 规则6 空 bug_id 一律不 auto_ok
    if _bug_prefix_conflict(r):
        return db.PENDING                          # 2c' bug_id 前缀与等级不一致 → 降级
    if r.get("confidence", 0) >= config.CONFIDENCE_THRESHOLD:
        return db.AUTO_OK
    return db.PENDING


def apply_decisions(conn, aweme_id: str, extract: dict,
                    known: set[tuple[str, str, str]] | None = None) -> dict:
    """归并七规则重判决策（C2）。auto_ok/pending 每次按本次重算；APPROVED 与
    rejected_conflict 凭指纹继承（裁决恒存，规则3）；消失记录置 stale（跳过裁决）。
    known：决策时点已提交的已知版本集合（M04/M05，由入口在 publish_lock 内读好传入）；
    None = 不做新版本判定。"""
    ev, ph = extract["extractor_version"], extract["prompt_hash"]
    by_rid, dup = _dedup_records(aweme_id, extract["records"])
    conflict = _conflict_rids(aweme_id, by_rid)
    tv = _title_versions(extract.get("title") or "")
    counts: dict[str, int] = {}
    keep_ids = set(by_rid)
    # 规则5：曾 approved 但本次缺失的记录会被 stale，单独计数用于 ⚠️ 提示
    before = {row["record_id"]: row["decision"] for row in db.list_decisions_for_video(conn, aweme_id)}
    for rid, r in by_rid.items():
        prev = db.get_decision(conn, rid)
        if prev and prev["decision"] in db.PERSISTENT_DECISIONS:
            counts[prev["decision"]] = counts.get(prev["decision"], 0) + 1  # 恒存继承
            continue
        decision = _classify(r, rid in conflict, known, is_historical_suspect(r, tv))
        db.upsert_decision(conn, record_id=rid, aweme_id=aweme_id, decision=decision,
                           extractor_version=ev, prompt_hash=ph, commit=False)
        counts[decision] = counts.get(decision, 0) + 1
    counts["stale"] = db.mark_stale(conn, aweme_id, keep_ids, commit=False)
    conn.commit()
    counts["approved_stale"] = sum(
        1 for rid, dec in before.items() if dec == db.APPROVED and rid not in keep_ids)
    # 便捷别名：pending 汇总（三态之和），供回执文案
    counts["dup"] = dup
    counts.setdefault("auto_ok", 0)
    counts["pending"] = (counts.get(db.PENDING, 0) + counts.get(db.PENDING_UNKNOWN, 0)
                         + counts.get(db.PENDING_CONFLICT, 0)
                         + counts.get(db.PENDING_NEW_VERSION, 0)
                         + counts.get(db.PENDING_SUSPECT, 0))
    return counts


def record_id(aweme_id: str, r: dict) -> str:  # 供测试/board 用
    return _record_id(aweme_id, r)


def result_rev(aweme_id: str, records: list[dict]) -> str:
    """本次结果版本 = 全部 rid 排序后的哈希（C9）；确认命令绑此版本防错认旧内容。"""
    ids = sorted(_record_id(aweme_id, r) for r in records)
    return hashlib.sha256("|".join(ids).encode()).hexdigest()[:12]


def _maybe_register(conn, r: dict, approver: str) -> str | None:
    """若记录带有效三元组且尚未登记 → register_known_version（同事务），返回其 canonical；
    否则返回 None。UNKNOWN / 缺 series|version 不登记（M04：只登记有效三元组）。"""
    tri = _record_triple(r)
    if not tri or r.get("model_canonical") == "UNKNOWN" or not (tri[0] and tri[1]):
        return None
    known = db.list_known_versions(conn)
    if models_mod.known_spelling(known, *tri) != tri[1]:
        return None
    if tri in known:
        return None
    db.register_known_version(conn, tri[0], tri[1], tri[2], approver, commit=False)
    return r["model_canonical"]


def twin_blocked_pending(conn, aweme_id: str) -> list[tuple[str, str, str]]:
    """列出旧产物中因已登记 .0 孪生版本而不能批量确认的新版本记录。"""
    p = _paths_extract(aweme_id)
    if p is None:
        return []
    try:
        ex = json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    by_rid, _ = _dedup_records(aweme_id, ex.get("records", []))
    known = db.list_known_versions(conn)
    out = []
    for rid, r in by_rid.items():
        d = db.get_decision(conn, rid)
        tri = _record_triple(r)
        if not d or d["decision"] != db.PENDING_NEW_VERSION or not tri:
            continue
        stored = models_mod.known_spelling(known, *tri)
        if stored == tri[1]:
            continue
        try:
            registered = models_mod.compose_canonical(tri[0], stored, tri[2])
        except models_mod.ConfigError:
            continue
        out.append((rid, r["model_canonical"], registered))
    return out


def approve_pending_for_video(conn, aweme_id: str, approver: str) -> tuple[int, list[str]]:
    """批量确认入口（M04）：把本视频 PENDING / PENDING_NEW_VERSION 置 APPROVED，且对
    **本次实际被批准且带有效三元组**的新版本记录同事务 register_known_version（绝不遍历
    extract 全量）。返回 (批准数, 新登记的 canonical 列表)。extract 缺失/损坏 → 直接失败
    返回 (0, [])，不产生任何 APPROVED（M05）。"""
    p = _paths_extract(aweme_id)
    if p is None:
        return 0, []
    try:
        ex = json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0, []
    by_rid, _ = _dedup_records(aweme_id, ex.get("records", []))
    ev, ph = ex.get("extractor_version", ""), ex.get("prompt_hash", "")
    now = time.time()
    approved = 0
    registered: list[str] = []
    known = db.list_known_versions(conn)
    try:
        for rid, r in by_rid.items():
            d = db.get_decision(conn, rid)
            if not d or d["decision"] not in (db.PENDING, db.PENDING_NEW_VERSION):
                continue
            was_new = d["decision"] == db.PENDING_NEW_VERSION
            tri = _record_triple(r)
            if was_new and tri and models_mod.known_spelling(known, *tri) != tri[1]:
                continue
            db.upsert_decision(conn, record_id=rid, aweme_id=aweme_id, decision=db.APPROVED,
                               extractor_version=ev, prompt_hash=ph,
                               approved_by=approver, approved_at=now, commit=False)
            approved += 1
            if was_new:
                reg = _maybe_register(conn, r, approver)
                if reg:
                    registered.append(reg)
                    known.add(tri)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return approved, registered


def confirm_conflict_member(conn, aweme_id: str, rid: str, approver: str) -> tuple[bool, str]:
    """逐条确认冲突组成员（规则4/C2.4）：确认该成员 APPROVED，同组其余未裁决成员置
    rejected_conflict（同事务）。组内已有 APPROVED → 拒绝（反向改判走 3-15）。
    rid 可为完整 16 位或 ≥6 位前缀。返回 (成功?, 文案)。"""
    p = _paths_extract(aweme_id)
    if p is None:
        return False, f"找不到该视频的提取结果（{aweme_id}）"
    ex = json.loads(Path(p).read_text(encoding="utf-8"))
    by_rid, _ = _dedup_records(aweme_id, ex.get("records", []))
    matches = [x for x in by_rid if x == rid or x.startswith(rid)]
    if not matches:
        return False, f"没有匹配 {rid} 的记录"
    if len(matches) > 1:
        return False, f"{rid} 前缀不唯一，请多给几位"
    target = matches[0]
    ak = _attempt_key(aweme_id, by_rid[target])
    group = [x for x in by_rid if _attempt_key(aweme_id, by_rid[x]) == ak]
    for g in group:  # 组内已有 APPROVED → 一律拒绝再确认
        d = db.get_decision(conn, g)
        if d and d["decision"] == db.APPROVED:
            return False, "该冲突组已有裁决，不能再确认（反向改判待实现 vr改判）"
    import time as _t
    db.upsert_decision(conn, record_id=target, aweme_id=aweme_id, decision=db.APPROVED,
                       extractor_version=ex.get("extractor_version", ""),
                       prompt_hash=ex.get("prompt_hash", ""),
                       approved_by=approver, approved_at=_t.time(), commit=False)
    # 修掉「冲突里的新版本永不登记」漏洞（M04）：冲突成员分类为 pending_conflict（非
    # pending_new_version），故按「三元组未登记」判定，胜者若带新版本则同事务登记。
    registered = _maybe_register(conn, by_rid[target], approver)
    for g in group:
        if g == target:
            continue
        d = db.get_decision(conn, g)
        if not d or d["decision"] not in db.PERSISTENT_DECISIONS:
            db.upsert_decision(conn, record_id=g, aweme_id=aweme_id,
                               decision=db.REJECTED_CONFLICT,
                               extractor_version=ex.get("extractor_version", ""),
                               prompt_hash=ex.get("prompt_hash", ""), commit=False)
    conn.commit()
    msg = (f"已确认该冲突成员入榜，同组其余 {len(group) - 1} 条标记为落败。" if len(group) > 1
           else "已确认该记录入榜。")
    if registered:
        msg += f"\n已登记新版本：{registered}（此后该版本不再因新版本待确认）"
    return True, msg


def _paths_extract(aweme_id: str) -> str | None:
    p = config.video_dir("token_bug", aweme_id) / "extract.json"
    return str(p) if p.exists() else None


_DECISION_LABEL = {
    db.AUTO_OK: "已上榜", db.APPROVED: "已确认上榜", db.PENDING: "待确认",
    db.PENDING_UNKNOWN: "待确认(模型未知)", db.PENDING_CONFLICT: "待确认(矛盾)",
    db.PENDING_NEW_VERSION: "待确认(新版本)", db.PENDING_SUSPECT: "待确认(疑似历史回顾)",
    db.REJECTED_CONFLICT: "冲突落败", db.STALE: "已过期", db.EXPIRED: "已过期",
}


def detail_view(conn, aweme_id: str) -> str:
    """/detail：视频提取明细（含 rid 短码/decision/完整证据），供人工审阅与逐条确认。"""
    p = _paths_extract(aweme_id)
    if p is None:
        return f"找不到该视频的提取结果（{aweme_id}）。"
    ex = json.loads(Path(p).read_text(encoding="utf-8"))
    by_rid, _ = _dedup_records(aweme_id, ex.get("records", []))
    lines = [f"📋 {aweme_id} 明细（result_rev={ex.get('result_rev', '?')}）"]
    if not by_rid:
        lines.append("（无有效记录）")
    batch_groups: dict[tuple, list[str]] = {}
    for rid, r in by_rid.items():
        if r.get("batch_slot"):
            batch_groups.setdefault((_model_key(r), r["bug_level"], r.get("score")), []).append(rid)
    shown_groups: set = set()
    for rid, r in by_rid.items():
        d = db.get_decision(conn, rid)
        label = _DECISION_LABEL.get(d["decision"], d["decision"]) if d else "?"
        if r.get("batch_slot"):
            # 批量公布题：同组合并一行（推断的数量须人工核对），列出各记录码
            gkey = (_model_key(r), r["bug_level"], r.get("score"))
            if gkey in shown_groups:
                continue
            shown_groups.add(gkey)
            rids = batch_groups[gkey]
            result = f"第{r['rounds']}轮做对" if r.get("solved") else "没做对"
            lines.append(f"批量 ×{len(rids)}（推断，未念编号）｜{r['model_canonical']}｜{r['bug_level']}｜"
                         f"{result}｜conf={r.get('confidence')} → {label}")
            lines.append(f"    记录码：{' '.join(x[:8] for x in rids)}")
            lines.append(f"    证据：{r.get('evidence_quote', '')}")
            continue
        lines.append(
            f"[{rid[:8]}] {r['model_canonical']} · {r['bug_level']} · score={r.get('score')} · "
            f"conf={r.get('confidence')} → {label}")
        # UNKNOWN/新版本：展示 raw 原文 + 归一三元组，让管理员看清一次确认的影响
        if d and d["decision"] in (db.PENDING_UNKNOWN, db.PENDING_NEW_VERSION):
            tri = "/".join(x for x in (r.get("model_series", ""), r.get("model_version", ""),
                                       r.get("model_variant", "")) if x)
            lines.append(f"    raw原文：{r.get('model_raw', '')}"
                         + (f" · 归一：{tri}" if tri else " · 归一：未能锚定"))
        if d and d["decision"] == db.PENDING_SUSPECT:
            lines.append(f"    ⚠️ 标题只列了本系列的其他版本，疑似博主回顾往期成绩；属实发 "
                         f"vr确认 {aweme_id} {rid[:8]} 入榜，否则不用管（批量确认不含它）")
        lines.append(f"    证据：{r.get('evidence_quote', '')}")
    return "\n".join(lines)


# ---------- 校正命令：改名 + 登记 + 确认（V-M16）----------

def _transcript_text(aweme_id: str) -> str | None:
    tp = config.video_dir("token_bug", aweme_id) / "transcript.txt"
    try:
        return tp.read_text(encoding="utf-8")
    except OSError:
        return None


def resume_pending_corrections(conn, aweme_id: str | None = None) -> bool:
    """恢复未完成校正（CAS，不覆盖停机期被 reprocess 改写的新产物）。
    命令路径传 aweme_id 限当前视频；serve 启动传 None 全量。返回是否**补写过**任何产物
    （供调用方决定是否重渲染 board）。"""
    from . import util
    wrote = False
    for op in db.list_committed_ops(conn, aweme_id):
        p = _paths_extract(op["aweme_id"])
        cur_bytes = None
        if p is not None:
            try:
                cur_bytes = Path(p).read_bytes()
            except OSError:
                cur_bytes = None
        cur_sha = hashlib.sha256(cur_bytes).hexdigest() if cur_bytes is not None else None
        if cur_sha == op["target_extract_sha256"]:
            db.mark_op_status(conn, op["op_id"], db.CORR_DONE,
                              resolved_at=time.time(), commit=True)          # 已写过，幂等收尾
        elif cur_sha == op["source_extract_sha256"] and p is not None:
            util.atomic_write_text(p, op["target_extract_json"])            # 补写目标
            db.mark_op_status(conn, op["op_id"], db.CORR_DONE,
                              resolved_at=time.time(), commit=True)
            wrote = True
        else:
            db.mark_op_status(conn, op["op_id"], db.CORR_NEEDS_REVIEW,
                              last_error="盘上 extract 与 source/target 均不符（疑似停机期被 "
                              "reprocess 改写），需人工 --resolve-correction", commit=True)
    return wrote


def _load_for_correction(conn, aweme_id: str):
    """校正前置：恢复本视频未完成 op（仍未完成则阻断）+ 读产物。
    → (err, p, source_sha, ex, by_rid)；err 非 None 时其余为 None。"""
    # 1. 先恢复本视频未完成 op；仍未完成（committed/needs_review）→ 阻断新校正
    resume_pending_corrections(conn, aweme_id)
    op = db.unfinished_op_for(conn, aweme_id)
    if op is not None:
        return (f"该视频有未完成校正（op {op['op_id'][:8]}，状态 {op['status']}）"
                f"{'：' + op['last_error'] if op['last_error'] else ''}\n"
                f"请停 serve 后执行：python -m core.cli --resolve-correction "
                f"{op['op_id']} <keep-file|apply-journal>"), None, None, None, None
    # 2. 纯读 + 计算（零副作用）
    p = _paths_extract(aweme_id)
    if p is None:
        return f"找不到该视频的提取结果（{aweme_id}）。", None, None, None, None
    try:
        source_bytes = Path(p).read_bytes()
    except OSError as e:
        return f"读取产物失败：{e}", None, None, None, None
    source_sha = hashlib.sha256(source_bytes).hexdigest()
    try:
        ex = json.loads(source_bytes.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return f"产物 JSON 解析失败：{e}", None, None, None, None
    by_rid, _ = _dedup_records(aweme_id, ex.get("records", []))
    return None, p, source_sha, ex, by_rid


def correct_all_unknown(conn, aweme_id: str, series_in: str, version_in: str, variant_in: str,
                        approver: str) -> tuple[bool, str]:
    """`vr确认 <vid> 全部未识别=系列/版本[/变体]`：把本视频所有 pending_unknown 记录（含批量题）
    一次校正为同一三元组并确认上榜，单事务 + 单条 journal op。其他状态的记录不动。
    批量记录整组一起改名，身份 b:<batch_slot> 不变，只有与目标模型已有记录撞身份才拒绝。
    调用方须已持 publish_lock。"""
    err, p, source_sha, ex, by_rid = _load_for_correction(conn, aweme_id)
    if err:
        return False, err
    rids = [rid for rid in by_rid
            if (d := db.get_decision(conn, rid)) is not None and d["decision"] == db.PENDING_UNKNOWN]
    if not rids:
        return False, f"该视频没有未识别（pending_unknown）的记录（{aweme_id}）。"
    return _apply_correction(conn, aweme_id, p, source_sha, ex, rids,
                             series_in, version_in, variant_in, approver)


def correct_and_confirm(conn, aweme_id: str, correction, approver: str) -> tuple[bool, str]:
    """校正某待确认记录的模型三元组并确认上榜（一步：改 extract 四字段 → 登记 known_version →
    决策=APPROVED → 落盘），崩溃可自愈（correction_operations journal + CAS 恢复）。
    `correction` 为 routing.Correction（rid/result_rev/series/version/variant）。
    调用方（handle_confirm）须已持 publish_lock、并已校验 result_rev。"""
    err, p, source_sha, ex, by_rid = _load_for_correction(conn, aweme_id)
    if err:
        return False, err
    matches = [x for x in by_rid if x == correction.rid or x.startswith(correction.rid)]
    if not matches:
        return False, f"没有匹配 {correction.rid} 的记录（明细可能已更新，请重看 vr明细 {aweme_id}）。"
    if len(matches) > 1:
        return False, f"{correction.rid} 前缀不唯一，请多给几位。"
    old_rid = matches[0]
    if by_rid[old_rid].get("batch_slot"):
        # 批量记录整组共用身份序号，逐条改名会与目标模型已有的 b:<score>-k 撞身份（plan batch-bugs D-A）
        return False, ("批量记录（未念编号、按组展开）不支持单条校正，未识别的请用 "
                       f"vr确认 {aweme_id} 全部未识别=<系列>/<版本>[/<变体>] 整视频一起改；"
                       "其他情况用 ops/repair_extract.py 整组改（delete + add，可带 manual_triple）。")
    # 状态门禁
    d = db.get_decision(conn, old_rid)
    if d is None or d["decision"] not in (db.PENDING, db.PENDING_UNKNOWN, db.PENDING_NEW_VERSION,
                                          db.PENDING_SUSPECT):
        cur = d["decision"] if d else "无决策"
        if cur == db.PENDING_CONFLICT:
            return False, (f"该记录是矛盾组（{cur}），请用 vr确认 {aweme_id} <记录码> 逐条裁决，"
                           f"不走校正。")
        return False, (f"该记录当前状态为 {cur}，不可校正"
                       f"（仅 pending/pending_unknown/pending_new_version/pending_suspect 可校正）。")
    return _apply_correction(conn, aweme_id, p, source_sha, ex, [old_rid],
                             correction.series, correction.version, correction.variant, approver)


def _apply_correction(conn, aweme_id: str, p, source_sha: str, ex: dict, old_rids: list[str],
                      series_in: str, version_in: str, variant_in: str,
                      approver: str) -> tuple[bool, str]:
    """把 old_rids（已过状态门禁）一起改成同一三元组并确认：单事务 + 单条 journal op
    （多条时 op 的 old_rid/new_rid 列存逗号拼接，仅供展示；恢复只靠 target json + sha CAS）。"""
    from . import util
    # 归一三元组（人工即权威，不锚定；已知系列下的新变体无条件接受，V-M17）
    data = models_mod.load_series()
    try:
        canonical, series, stored_version, variant = models_mod.normalize_triple(
            series_in, version_in, variant_in,
            data=data, allow_new_variant=True, known=db.list_known_versions(conn))
    except models_mod.ConfigError as e:
        return False, f"模型名无法归一：{e}"
    new_variant = bool(variant) and variant not in models_mod._series_variants(data[series])
    if new_variant:  # 尚未入库：用临时系列表预校验，提交登记后 load_series 自然可见
        data = models_mod.add_variant(data, series, variant)
    # 3. 构造 corrected_ex：改所有等于 old_rid 的记录（dedup 组），保留 raw/得分/证据
    corrected_ex = copy.deepcopy(ex)
    recs = corrected_ex.get("records", [])
    orig_rids = [_record_id(aweme_id, r) for r in recs]
    pairs: list[tuple[str, str, dict]] = []   # (old_rid, new_rid, 代表记录)
    for old_rid in old_rids:
        idxs = [i for i, x in enumerate(orig_rids) if x == old_rid]
        if not idxs:
            return False, "内部错误：未定位到待改记录。"
        for i in idxs:
            r = recs[i]
            r["model_series"], r["model_version"] = series, stored_version
            r["model_variant"], r["model_canonical"] = variant, canonical
        pairs.append((old_rid, _record_id(aweme_id, recs[idxs[0]]), recs[idxs[0]]))
    corrected_ex["result_rev"] = result_rev(aweme_id, recs)
    # 决策溯源快照（仅 v2 产物；known_versions_used/snapshot 不改）
    known_before = db.list_known_versions(conn)
    known_after = known_before | {(series, stored_version, variant)}
    if corrected_ex.get("schema_rev") == SCHEMA_REV:
        corrected_ex["known_versions_used_at_decision"] = sorted([list(t) for t in known_after])
        corrected_ex["decided_at"] = time.time()
    # 校验前置（有 transcript 则传，含 evidence 子串校验）
    try:
        validate_extract(corrected_ex, transcript=_transcript_text(aweme_id),
                         expected_video_id=aweme_id, data=data)
    except ExtractError as e:
        return False, f"校正后产物校验失败：{e}"
    # 精确字节（步骤 6 写入同一串，保证下次恢复 CAS 命中 target_sha）
    target_json = json.dumps(corrected_ex, ensure_ascii=False, indent=2)
    target_sha = hashlib.sha256(target_json.encode("utf-8")).hexdigest()
    # 4. 碰撞检查（仅 rid 变化时）：改名后彼此撞身份（多个未识别其实是同一格）或撞已有记录 → 拒绝
    new_rids = [n for _, n, _ in pairs]
    if len(set(new_rids)) != len(new_rids):
        return False, ("校正后有记录身份重合（同一题被提成了几个不同的未识别模型），拒绝；"
                       "请 vr明细 后逐条校正。")
    for old_rid, new_rid, _ in pairs:
        if new_rid != old_rid and db.get_decision(conn, new_rid) is not None:
            return False, (f"校正后记录码 {new_rid[:8]} 与本视频已有记录冲突，拒绝"
                           f"（避免误合并/误带确认）。")
    # 5. 自控单事务
    op_id = uuid.uuid4().hex
    now = time.time()
    ev, ph = corrected_ex.get("extractor_version", ""), corrected_ex.get("prompt_hash", "")
    try:
        db.register_known_version(conn, series, stored_version, variant, approver, commit=False)
        for old_rid, new_rid, _ in pairs:
            if new_rid == old_rid:
                cur = conn.execute(
                    "UPDATE record_decisions SET decision=?, approved_by=?, approved_at=?"
                    " WHERE record_id=? AND aweme_id=?",
                    (db.APPROVED, approver, now, old_rid, aweme_id))
                if cur.rowcount != 1:
                    conn.rollback()
                    return False, "内部错误：决策行更新未命中，已回滚。"
            else:
                cur = conn.execute(
                    "UPDATE record_decisions SET decision=? WHERE record_id=? AND aweme_id=?",
                    (db.STALE, old_rid, aweme_id))
                if cur.rowcount != 1:
                    conn.rollback()
                    return False, "内部错误：旧决策行更新未命中，已回滚。"
                conn.execute(
                    "INSERT INTO record_decisions(record_id, aweme_id, decision, extractor_version,"
                    " prompt_hash, approved_by, approved_at, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (new_rid, aweme_id, db.APPROVED, ev, ph, approver, now, now))
        db.insert_correction_op(conn, op_id=op_id, aweme_id=aweme_id,
                                old_rid=",".join(o for o, _, _ in pairs),
                                new_rid=",".join(new_rids), target_extract_json=target_json,
                                source_sha=source_sha, target_sha=target_sha, commit=False)
        conn.commit()
    except sqlite3.IntegrityError as e:
        conn.rollback()
        return False, f"并发/唯一约束冲突，已回滚：{e}"
    except Exception:
        conn.rollback()
        raise
    # 6. 文件最后落（写同一 target_json）
    try:
        util.atomic_write_text(p, target_json)
    except OSError:
        return False, ("版本已登记、决策已更新，产物写入待恢复；重发本命令或重启服务将自动补齐。")
    db.mark_op_status(conn, op_id, db.CORR_DONE, resolved_at=time.time(), commit=True)
    tri = f"{series}/{stored_version}" + (f"/{variant}" if variant else "")
    tail = f"\n新变体 {series} {variant} 已登记，此后自动识别。" if new_variant else ""
    if len(pairs) == 1:
        old_rid, new_rid, _ = pairs[0]
        return True, (f"已校正 [{old_rid[:8]}]→[{new_rid[:8]}]：{canonical}"
                      f"（三元组 {tri}），已登记版本并确认上榜。" + tail)
    lines = [f"已把 {len(pairs)} 条未识别记录校正为 {canonical}（三元组 {tri}），已登记版本并确认上榜："]
    for old_rid, new_rid, r in pairs:
        bug = r.get("bug_id") or ("批量" + r["batch_slot"] if r.get("batch_slot") else "无编号")
        lines.append(f"  [{old_rid[:8]}]→[{new_rid[:8]}] {r.get('bug_level', '')} {bug}"
                     f" · {r.get('score', 0)} 分 · 原文名「{r.get('model_raw', '')}」")
    lines.append(f"合计 {sum(r.get('score', 0) for _, _, r in pairs)} 分。"
                 "请核对原文名：若混入了别的模型，需按回滚手册人工回退。")
    return True, "\n".join(lines) + tail


def resolve_correction(conn, op_id: str, mode: str) -> tuple[bool, str]:
    """人工解决 needs_review 校正 op（CLI，须停 serve、持 DataDirLock）。
    keep-file：以当前盘上产物为准重判决策（保留已登记的全局版本）；
    apply-journal：落盘本次校正目标产物。两者置 done 前均重渲染 board。"""
    from . import util, pipeline
    op = db.get_correction_op(conn, op_id)
    if op is None:
        return False, f"op 不存在：{op_id}"
    if op["status"] != db.CORR_NEEDS_REVIEW:
        return False, f"op {op_id} 状态为 {op['status']}，仅 needs_review 可解（拒绝覆盖历史 op）。"
    aweme_id = op["aweme_id"]
    p = _paths_extract(aweme_id)
    if mode == "keep-file":
        if p is None:
            return False, "找不到当前产物文件。"
        try:
            ex = json.loads(Path(p).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            return False, f"读取当前产物失败：{e}"
        apply_decisions(conn, aweme_id, ex, known=db.list_known_versions(conn))
        pipeline.render_board(conn)
        db.mark_op_status(conn, op_id, db.CORR_DONE, resolved_at=time.time(), commit=True)
        return True, (f"已按当前盘上产物重判决策（保留全局版本登记、仅回退产物），"
                      f"op {op_id[:8]} → done。")
    if mode == "apply-journal":
        dest = p or str(config.video_dir("token_bug", aweme_id) / "extract.json")
        try:
            util.atomic_write_text(dest, op["target_extract_json"])
        except OSError as e:
            return False, f"落盘失败：{e}"
        pipeline.render_board(conn)
        db.mark_op_status(conn, op_id, db.CORR_DONE, resolved_at=time.time(), commit=True)
        return True, f"已落盘本次校正目标产物，op {op_id[:8]} → done。"
    return False, "mode 必须是 keep-file 或 apply-journal。"
