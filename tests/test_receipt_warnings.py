"""WP-D：回执透明化（丢弃原因聚合）+ 名单×bug 疑似漏格告警。"""
import json

from core import config, db, extract, pipeline


def _r(model, level, bug, series=None):
    return {"model_canonical": model, "model_series": series or model.split(" ")[0],
            "bug_level": level, "bug_id": bug}


def _full(models, bugs):
    return [_r(m, lv, b) for m in models for lv, b in bugs]


BUGS3 = [("黄金", "G006"), ("钻石", "D003"), ("王者", "K005")]
M3 = ["GPT 6 Sol", "Grok 4.7", "Claude Opus 5.5"]


def test_missing_two_cells():
    recs = [r for r in _full(M3, BUGS3)
            if not (r["model_canonical"] == "Claude Opus 5.5" and r["bug_id"] in ("G006", "K005"))]
    for r in recs:
        if r["model_canonical"].startswith("Claude"):
            r["model_series"] = "Claude Opus"
    w = pipeline._receipt_warnings({"records": recs}, set())
    assert w == ["疑似漏提：Claude Opus 5.5 × 黄金 G006；Claude Opus 5.5 × 王者 K005（按名单推断）"]


def test_full_matrix_no_warning():
    assert pipeline._receipt_warnings({"records": _full(M3, BUGS3), "dropped_count": 0}, set()) == []


def test_unknown_and_empty_bug_counted_not_in_matrix():
    recs = _full(["GPT 6 Sol"], BUGS3) + [
        {"model_canonical": "UNKNOWN", "model_series": "", "bug_level": "黄金", "bug_id": "G009"},
        _r("GPT 6 Sol", "钻石", ""),
    ]
    w = pipeline._receipt_warnings({"records": recs}, set())
    assert "未识别模型 1 条" in w and "缺 bug 编号 1 条" in w
    assert not any("疑似漏提" in x for x in w)  # UNKNOWN 记录的 bug 不扩充矩阵


def test_truncate_over_5():
    recs = [_r("A 1", "黄金", f"G00{i}") for i in range(1, 6)] + [_r("B 1", "钻石", "D001")]
    w = pipeline._receipt_warnings({"records": recs}, set())
    assert len(w) == 1 and w[0].count("×") == 5 and "等 6 格" in w[0]


def test_dropped_reasons_aggregated_sorted():
    ex = {"records": _full(["GPT 6 Sol"], BUGS3), "dropped_count": 3, "dropped": [
        {"reason": "evidence 非转写子串"}, {"reason": "黄金 solved_round=9 越界"},
        {"reason": "evidence 非转写子串"}]}
    w = pipeline._receipt_warnings(ex, set())
    assert w == ["丢弃 3 条：evidence 非转写子串 2 条、黄金 solved_round=9 越界 1 条"]


def test_title_series_absent_reported():
    w = pipeline._receipt_warnings({"records": _full(["GPT 6 Sol"], BUGS3)}, {"Grok", "GPT"})
    assert w == ["标题提到 Grok 但无任何记录（疑似漏提）"]


def _unk(raw, level, bug):
    return {"model_canonical": "UNKNOWN", "model_raw": raw, "model_series": "",
            "model_version": "", "model_variant": "", "bug_level": level, "bug_id": bug,
            "score": 0, "rounds": None, "solved": False,
            "evidence_quote": "证据" * 10, "confidence": 0.95}


def test_unknown_hints_candidates_and_commands():
    r = _unk("DeepSick Flash", "王者", "K005")
    ex = {"video_id": "7703", "records": [r]}
    known = {("DeepSeek", "4", "Flash"), ("DeepSeek", "4.1", "Flash")}
    w = pipeline._receipt_warnings(ex, {"DeepSeek"}, known)
    text = "\n".join(w)
    assert "未识别模型 1 条" in text
    assert "候选：DeepSeek V4.1 Flash、DeepSeek V4 Flash" in text  # 版本新→旧
    rid = extract.record_id("7703", r)[:8]
    assert f"👉 修正：vr确认 7703 {rid}=DeepSeek/4.1/Flash" in text
    assert "标题提到 DeepSeek，但 1 条记录模型未识别（见上）" in w
    assert not any("无任何记录" in x for x in w)


def test_unknown_hints_spaced_asr_garble_deep_thick():
    """7715：Gladia 糊成「Deep Thick Flash」（带空格）也要给候选与修正命令。"""
    r = _unk("Deep Thick Flash", "钻石", "D001")
    ex = {"video_id": "7715", "records": [r]}
    known = {("DeepSeek", "4", "Flash"), ("DeepSeek", "4.1", "Flash")}
    text = "\n".join(pipeline._receipt_warnings(ex, {"DeepSeek"}, known))
    assert "Deep Thick Flash（候选：DeepSeek V4.1 Flash、DeepSeek V4 Flash）" in text
    rid = extract.record_id("7715", r)[:8]
    assert f"👉 修正：vr确认 7715 {rid}=DeepSeek/4.1/Flash" in text


def test_unknown_without_known_set_keeps_plain_line():
    ex = {"video_id": "7703", "records": [_unk("DeepSick Flash", "王者", "K005")]}
    assert pipeline._receipt_warnings(ex, set()) == ["未识别模型 1 条"]


def test_dropped_identity_reported():
    ex = {"video_id": "v", "records": [], "dropped_count": 1,
          "dropped": [{"reason": "evidence 非转写子串",
                       "record": {"model_canonical": "GPT 6 Astra", "bug_level": "王者",
                                  "bug_id": "K005"}}]}
    w = pipeline._receipt_warnings(ex, set())
    assert "丢弃 1 条：evidence 非转写子串 1 条" in w
    assert "丢失内容：GPT 6 Astra × 王者 K005（该格缺榜）" in w


def test_bare_title_series_without_version_is_reported_when_absent():
    from core import models
    a = models.build_anchors("", "AI大乱斗 Grok 对战 GPT 6 Sol")
    ts = set(a["versions"]) | a["series"]
    assert "Grok" in ts
    w = pipeline._receipt_warnings({"records": _full(["GPT 6 Sol"], BUGS3)}, ts)
    assert "标题提到 Grok 但无任何记录（疑似漏提）" in w
    assert not any("GPT" in x for x in w)


def test_model_in_all_bugs_not_reported():
    w = pipeline._receipt_warnings({"records": _full(M3, BUGS3)}, {"GPT", "Grok"})
    assert w == []


# ---- 真实路径：_finish → notification_outbox ----
TX = ("黄金G006 Kimi K3 第一轮的修改结果 没有问题恭喜加两分 "
      "黄金G006 GLM5.3 第一轮的修改结果 同样正确加两分 "
      "钻石D003 Kimi K3 第一轮的修改结果 做对了加三分")


def _setup(conn, data_dir, monkeypatch, recs, aid="v1"):
    monkeypatch.setattr(config, "GLADIA_API_KEY", "")
    db.insert_task(conn, aweme_id=aid, channel="token_bug", raw_link="x",
                   chat_id="c", sender_id="s", title="Kimi K3 对战 GLM5.3")
    ex = extract.build_extract(aweme_id=aid, title="Kimi K3 对战 GLM5.3", transcript=TX,
                               claude_text=json.dumps({"records": recs}, ensure_ascii=False))
    p = pipeline._paths(aid)
    p["dir"].mkdir(parents=True, exist_ok=True)
    return ex, p


def _outbox(conn):
    return conn.execute("SELECT content FROM notification_outbox").fetchone()["content"]


def _rec(raw, level, bug, ev, sr=1):
    return {"model_raw": raw, "bug_level": level, "bug_id": bug, "solved_round": sr,
            "evidence_quote": ev, "confidence": 0.9}


def test_finish_receipt_has_drop_missing_and_detail(conn, data_dir, monkeypatch):
    recs = [_rec("Kimi K3", "黄金", "G006", "Kimi K3 第一轮的修改结果 没有问题恭喜加两分"),
            _rec("GLM5.3", "黄金", "G006", "GLM5.3 第一轮的修改结果 同样正确加两分"),
            _rec("Kimi K3", "钻石", "D003", "Kimi K3 第一轮的修改结果 做对了加三分"),
            _rec("GLM5.3", "钻石", "D003", "GLM5.3 第一轮...这句不在转写里面啊啊啊")]
    ex, p = _setup(conn, data_dir, monkeypatch, recs)
    pipeline._finish(conn, "v1", "c", ex, p)
    msg = _outbox(conn)
    assert "⚠️ 丢弃 1 条：evidence 非转写子串 1 条" in msg
    assert "⚠️ 疑似漏提：GLM-5.3 × 钻石 D003（按名单推断）" in msg
    assert msg.count("vr明细 v1") == 1


def test_finish_receipt_unchanged_without_warnings(conn, data_dir, monkeypatch):
    recs = [_rec("Kimi K3", "黄金", "G006", "Kimi K3 第一轮的修改结果 没有问题恭喜加两分"),
            _rec("GLM5.3", "黄金", "G006", "GLM5.3 第一轮的修改结果 同样正确加两分")]
    ex, p = _setup(conn, data_dir, monkeypatch, recs)
    pipeline._finish(conn, "v1", "c", ex, p)
    counts = {"auto_ok": 0, "pending": 0}
    for r in db.list_decisions_for_video(conn, "v1"):
        counts["auto_ok" if r["decision"] == db.AUTO_OK else "pending"] += 1
    expect = (f"✅ 已处理：Kimi K3 对战 GLM5.3（v1，rev {ex['result_rev']}）\n"
              f"提取 2 条记录（自动上榜 {counts['auto_ok']}，待确认 {counts['pending']}）")
    if counts["pending"]:
        expect += "\n👉 查看明细：vr明细 v1\n👉 批量确认：vr确认 v1"
    assert _outbox(conn) == expect


def test_finish_no_content_carries_drop_line_and_detail(conn, data_dir, monkeypatch):
    recs = [_rec("Kimi K3", "黄金", "G006", "完全不存在于转写中的一句伪证据文本")]
    ex, p = _setup(conn, data_dir, monkeypatch, recs)
    assert ex.get("no_content")
    pipeline._finish(conn, "v1", "c", ex, p)
    msg = _outbox(conn)
    assert "⚠️ 丢弃 1 条：evidence 非转写子串 1 条" in msg and "👉 查看明细：vr明细 v1" in msg


# ---- batch-bugs D-B / D-A / D-E 回执 ----

def _basic(model, n, start=0):
    lv = ["青铜", "白银", "黄金"]
    return [dict(_r(model, lv[i % 3], f"{'BSG'[i % 3]}00{i}"), score=1) for i in range(start, start + n)]


def test_basic_count_warns_when_short():
    ex = {"video_id": "v", "records": _basic("Hunyuan 4.0", 8)}
    w = pipeline._receipt_warnings(ex, set(), transcript="这九个基础bug一共12分")
    assert "Hunyuan 4.0 基础题只提取到 8/9 道（疑似漏提批量公布的题）" in w


def test_basic_count_ok_when_nine():
    ex = {"video_id": "v", "records": _basic("Hunyuan 4.0", 9)}
    assert not [x for x in pipeline._receipt_warnings(ex, set(), transcript="9道基础题")
                if "基础题只提取到" in x]


def test_basic_count_needs_mention():
    ex = {"video_id": "v", "records": _basic("Hunyuan 4.0", 2)}
    assert not [x for x in pipeline._receipt_warnings(ex, set(), transcript="今天打钻石")
                if "基础题只提取到" in x]


def test_basic_count_dedups_rid_and_skips_unknown():
    recs = _basic("Hunyuan 4.0", 8) + _basic("Hunyuan 4.0", 1)  # 第 9 条与第 1 条同 rid
    recs += [dict(_r("UNKNOWN", "青铜", "B009"), score=1)]
    ex = {"video_id": "v", "records": recs}
    w = pipeline._receipt_warnings(ex, set(), transcript="九个基础bug")
    assert "Hunyuan 4.0 基础题只提取到 8/9 道（疑似漏提批量公布的题）" in w
    assert not [x for x in w if x.startswith("UNKNOWN 基础题")]


def test_batch_merged_hint_only_for_distinct_quotes():
    g = {"model": "Hunyuan 4.0", "level": "白银", "score": 1, "merged": 1, "quotes": ["甲甲甲甲甲甲甲甲甲甲", "乙乙乙乙乙乙乙乙乙乙"]}
    w = pipeline._receipt_warnings({"records": [], "batch_merged": [g]}, set())
    assert "Hunyuan 4.0 白银 有 2 条批量描述被合并，请在明细核对数量" in w
    g2 = dict(g, quotes=["甲甲甲甲甲甲甲甲甲甲", "甲甲甲甲甲甲甲甲甲甲"])
    assert not [x for x in pipeline._receipt_warnings({"records": [], "batch_merged": [g2]}, set())
                if "批量描述被合并" in x]


def test_batch_records_not_counted_as_missing_bug_id():
    recs = [dict(_r("Hunyuan 4.0", "青铜", ""), batch_slot="1-1"), _r("Hunyuan 4.0", "黄金", "")]
    w = pipeline._receipt_warnings({"records": recs}, set())
    assert "缺 bug 编号 1 条" in w
