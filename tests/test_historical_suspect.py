"""疑似历史回顾闸：标题点了某系列的版本、记录却是该系列别的版本（博主拿往期成绩对比）→
pending_suspect：不 auto_ok、批量确认跳过、明细提示、逐条确认可入榜；回执名单推断排除它。
回归视频 7712103042400783659（标题 GLM5.4，「之前5.3是无论如何也没能把它做对过的」被提成 5.3 auto_ok）。"""
import json

from core import config, db, extract as ex_mod, pipeline, util

TITLE = "GLM5.4，多想一次，大有不同"
TX = ("这是三个月前同等参数规模的GLM-5.3的成绩大家参考一下\n王者bugK005 当年5.3是无论如何也没能把它做对过的今天轮到5.4了\n"
      "王者bugk005glm5.4第二轮正在验证中漂亮漂亮\n")


def _rec(raw, ver, quote, rnd, conf):
    return {"model_raw": raw, "model_series": "GLM", "model_version": ver, "model_variant": "",
            "bug_level": "王者", "bug_id": "K005", "solved_round": rnd,
            "evidence_quote": quote, "confidence": conf}


def _build(conn, aid, title=TITLE, recs=None):
    recs = recs or [
        _rec("GLM-5.3", "5.3", "当年5.3是无论如何也没能把它做对过的", 0, 0.98),
        _rec("glm5.4", "5.4", "王者bugk005glm5.4第二轮正在验证中", 2, 0.97),
    ]
    db.register_known_version(conn, "GLM", "5.3", "", "seed", commit=True)
    known = db.list_known_versions(conn)
    ex = ex_mod.build_extract(aweme_id=aid, title=title, transcript=TX,
                              claude_text=json.dumps({"records": recs}, ensure_ascii=False),
                              known=known)
    d = config.video_dir("token_bug", aid)
    d.mkdir(parents=True, exist_ok=True)
    util.atomic_write_text(str(d / "extract.json"), json.dumps(ex, ensure_ascii=False))
    counts = ex_mod.apply_decisions(conn, aid, ex, known=known)
    by_ver = {r["model_version"]: ex_mod.record_id(aid, r) for r in ex["records"]}
    return ex, counts, by_ver


def _dec(conn, rid):
    return db.get_decision(conn, rid)["decision"]


def test_older_version_of_title_series_is_suspect(conn):
    ex, counts, rid = _build(conn, "hs1")
    assert _dec(conn, rid["5.3"]) == db.PENDING_SUSPECT        # 不再 auto_ok
    assert _dec(conn, rid["5.4"]) == db.PENDING_NEW_VERSION
    assert counts["auto_ok"] == 0 and counts["pending"] == 2


def test_batch_confirm_skips_suspect_single_confirm_approves(conn):
    _, _, rid = _build(conn, "hs2")
    n, reg = ex_mod.approve_pending_for_video(conn, "hs2", "admin")
    assert n == 1 and reg == ["GLM-5.4"]
    assert _dec(conn, rid["5.3"]) == db.PENDING_SUSPECT
    ok, msg = ex_mod.confirm_conflict_member(conn, "hs2", rid["5.3"][:8], "admin")
    assert ok and msg.startswith("已确认该记录入榜")
    assert _dec(conn, rid["5.3"]) == db.APPROVED


def test_detail_shows_suspect_hint(conn):
    _build(conn, "hs3")
    view = ex_mod.detail_view(conn, "hs3")
    assert "待确认(疑似历史回顾)" in view and "批量确认不含它" in view


def test_no_suspect_when_title_lacks_series_version(conn):
    _, _, rid = _build(conn, "hs4", title="国模一哥的复仇之战")
    assert _dec(conn, rid["5.3"]) == db.AUTO_OK                # 标题不给版本 → 闸不介入


def test_dot0_twin_in_title_not_suspect():
    tv = ex_mod._title_versions("Step5 挑战祖传代码")
    r = {"model_series": "Step", "model_version": "5.0", "model_variant": "Preview",
         "model_canonical": "Step 5.0 Preview"}
    assert not ex_mod.is_historical_suspect(r, tv)
    r2 = dict(r, model_version="3.7", model_variant="Flash", model_canonical="Step 3.7 Flash")
    assert ex_mod.is_historical_suspect(r2, tv)


def test_receipt_excludes_suspect_from_roster(conn):
    ex, _, _ = _build(conn, "hs5", recs=[
        dict(_rec("GLM-5.3", "5.3", "当年5.3是无论如何也没能把它做对过的", 0, 0.98), bug_level="黄金",
             bug_id=""),
        _rec("glm5.4", "5.4", "王者bugk005glm5.4第二轮正在验证中", 2, 0.97),
    ])
    w = "\n".join(pipeline._receipt_warnings(ex, {"GLM"}))
    assert "疑似历史回顾 1 条" in w
    assert "疑似漏提" not in w                                  # 5.3 不进名单，不报假漏格
