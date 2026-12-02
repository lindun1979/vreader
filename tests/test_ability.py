"""能力卡片的样本、排名与呈现契约。"""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from channels.token_bug import ability


def rec(model, level="王者", bug="K005", rounds=1, solved=True, **extra):
    return {"model_canonical": model, "bug_level": level, "bug_id": bug,
            "rounds": rounds, "solved": solved, **extra}


def ex(vid, *rows, asr="gladia-v2"):
    return {"video_id": vid, "asr_model": asr, "records": list(rows)}


def gathered(extracts):
    visible = {r.get("rid", f'{e["video_id"]}:{r["model_canonical"]}:{r["bug_id"]}:{r.get("rounds")}')
               for e in extracts for r in e["records"]}
    return ability.collect(extracts, visible,
                           lambda vid, r: r.get("rid", f'{vid}:{r["model_canonical"]}:{r["bug_id"]}:{r.get("rounds")}'))


def test_ranking_contract_manual_percentiles_ties_and_order():
    extracts = [ex(str(i), rec("A"), rec("B", rounds=2), rec("C", solved=False), rec("D"))
                for i in range(4)]
    records, videos = gathered(extracts)
    report = ability.compute(records, videos)
    rows = report["hard"]
    assert [r["model"] for r in rows] == ["A", "D", "B", "C"]
    assert [r["win_rate"] for r in rows] == pytest.approx([10 / 12, 10 / 12, 4 / 12, 0])
    assert [r["adj"] for r in rows] == pytest.approx([1, 1, 0, -2])
    assert [r["composite"] for r in rows] == pytest.approx([250 / 3, 250 / 3, 100 / 3, 0])
    assert all(r["adj_n"] == 4 for r in rows)
    assert rows[0]["solved"] == 4 and rows[-1]["solved"] == 0
    assert rows[0]["avg_round"] == 1 and rows[-1]["avg_round"] is None
    shuffled = list(reversed(records))
    assert ability.compute(shuffled, videos) == report


def test_ranking_contract_single_reference_missing_signals_and_minimum():
    rows = [dict(rec("Solo", bug="K004", rounds=i), vid=str(i)) for i in range(1, 5)]
    report = ability.compute(rows, [])
    solo = report["hard"][0]
    assert solo["composite"] == 50 and solo["flags"] == ["no_h2h"]
    assert solo["k004_solved"] == 4 and solo["adj_n"] == 4
    rows = [dict(rec(m, bug=f'K{i}'), vid=str(i)) for i in range(4) for m in ("A", "B")]
    rows += [dict(rec("NoSignal", bug=f'X{i}'), vid=f'x{i}') for i in range(4)]
    rows += [dict(rec("Small"), vid="small")]
    report = ability.compute(rows, [])
    assert [r["model"] for r in report["hard"]] == ["A", "B"]
    assert all(r["composite"] == 50 and r["flags"] == ["no_adj"] and
               r["adj_n"] == 0 and r["adj"] is None for r in report["hard"])
    assert {r["model"]: r["reason"] for r in report["hard_insufficient"]} == {
        "NoSignal": "no_signal", "Small": "below_min"}


def test_sample_contract_first_rid_visible_unknown_and_video_count():
    source = [ex("v", rec("First", rid="same", rounds=2, score=999, solved_round=9),
                 rec("Second", rid="same"), rec("UNKNOWN", rid="unknown"),
                 rec("Hidden", rid="hidden")), ex("empty", asr="sensevoice")]
    records, videos = ability.collect(source, {"same", "unknown"}, lambda vid, r: r["rid"])
    assert records == [{**source[0]["records"][0], "vid": "v"}]
    assert records[0] is not source[0]["records"][0]
    assert videos == [{"video_id": "v", "asr_model": "gladia-v2"},
                      {"video_id": "empty", "asr_model": "sensevoice"}]
    report = ability.compute(records, videos)
    assert report["n_videos"] == 2 and report["fallback_asr"] == 1
    assert ability.compute([], [videos[1]])["n_videos"] == 1


def test_sample_contract_legacy_rounds_pts_and_normalized_bug():
    rows = [dict(rec("A", bug="k004", rounds=4, schema_rev=2), vid="v"),
            dict(rec("B", bug=" K004 ", rounds=5), vid="v"),
            dict(rec("C", bug="K004", rounds=None, solved=True), vid="v"),
            dict(rec("A", bug="", rounds=2), vid="other"),
            dict(rec("A", bug="K004", rounds=1, solved=False, solved_round=1, score=99), vid="other")]
    report = ability.compute(rows, [])
    a = report["hard_insufficient"]
    assert {r["model"] for r in a} == {"A", "B", "C"}
    # 有效题均值由 0.5、0.1、3、0 四次尝试决定；空题号不参与。
    rows += [dict(rec("A", bug="K004", rounds=1), vid="third")]
    report = ability.compute(rows, [])
    a = report["hard"][0]
    assert a["model"] == "A" and a["n"] == 4 and a["k004_solved"] == 2
    assert a["adj_n"] == 3
    assert a["adj"] == pytest.approx((0.5 + 0 + 3) / 3 - (0.5 + 0.1 + 3 + 0 + 3) / 5)
    assert a["wins"] == 1 and a["losses"] == 1


def test_sample_contract_same_match_best_and_empty_bug():
    rows = [dict(rec("A", rounds=3), vid="v"), dict(rec("A", rounds=1), vid="v"),
            dict(rec("B", rounds=2), vid="v"), dict(rec("C", solved=False), vid="v"),
            dict(rec("A", bug=""), vid="v"), dict(rec("B", bug=""), vid="v")]
    rows += [dict(rec("A", bug=f'X{i}'), vid=f'solo{i}') for i in range(2)]
    report = ability.compute(rows, [])
    a = next(r for r in report["hard"] if r["model"] == "A")
    assert a["n"] == 5 and a["wins"] == 2 and a["losses"] == 0
    assert a["adj_n"] == 2  # K005 有四次可见尝试，含同模型重复


def test_sample_contract_batch_later_wilson_and_sort():
    rows = [dict(rec("A", "青铜", "", rounds=1, batch_slot=f'1-{i}'), vid="v") for i in range(6)]
    rows += [dict(rec("B", "白银", f'S{i}', rounds=3 if i == 0 else 2,
                      solved=i != 5), vid="v") for i in range(6)]
    rows += [dict(rec("C", "黄金", f'G{i}'), vid="v") for i in range(5)]
    report = ability.compute(rows, [])
    assert [r["model"] for r in report["exec"]] == ["A", "B"]
    assert report["exec"][0]["first"] == 6
    assert report["exec"][0]["wilson"] == pytest.approx(6 / (6 + 1.96**2))
    assert report["exec"][1]["later"] == 1 and report["exec"][1]["failed"] == 1
    assert report["exec_insufficient"] == [{"model": "C", "n": 5}]


def test_sample_contract_as_of_boundaries():
    seconds = int(datetime(2026, 12, 2, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    videos = [{"video_id": x, "asr_model": "gladia-v2"} for x in
              ("9" * 40, str(seconds << 32), "bad", "0", "-1")]
    assert ability.compute([], videos)["as_of"] == "2026-12-02"
    assert ability.compute([], [videos[0]])["as_of"] is None
    assert ability.compute([], [])["as_of"] is None


def test_render_missing_notes_empty_sections_and_same_models():
    rows = [dict(rec("Solo", bug="K004"), vid=str(i)) for i in range(4)]
    rows += [dict(rec("NoSignal", bug=f'X{i}'), vid=str(i)) for i in range(4)]
    rows += [dict(rec(m, bug=f'Y{i}'), vid=f'y{i}') for i in range(4) for m in ("PairA", "PairB")]
    report = ability.compute(rows, [{"video_id": "bad", "asr_model": "sensevoice"}])
    text = "".join(ability.render_text(report))
    card = ability.render_card(report)
    encoded = json.dumps(card, ensure_ascii=False)
    assert "无同场对手" in text and "无同场对手" in encoded
    assert "无有效难度样本" in text and "无有效难度样本" in encoded
    assert "无可比数据" in text and "无可比数据" in encoded
    assert "暂无达到门槛的模型" in text and "暂无达到门槛的模型" in encoded
    assert "兜底 ASR" in text and "兜底 ASR" in encoded
    assert card["schema"] == "2.0" and "|" not in text
    assert {"Solo", "NoSignal", "PairA", "PairB"} == {
        m for m in ("Solo", "NoSignal", "PairA", "PairB") if m in text and m in encoded}


def test_render_long_multibyte_name_and_card_limits():
    huge = "长" * 7000
    report = ability.compute([dict(rec(huge), vid=str(i)) for i in range(4)], [])
    parts = ability.render_text(report)
    assert len(parts) > 1 and all(len(p.encode("utf-8")) <= 18000 for p in parts)
    assert huge in "".join(parts)
    assert ability.render_card(report) is None  # 外层 JSON 转义后超过 28 KB
    rows = [dict(rec(f'模型{i:02d}'), vid=str(j)) for i in range(51) for j in range(4)]
    report = ability.compute(rows, [])
    assert ability.render_card(report) is None
    assert all(f'模型{i:02d}' in "".join(ability.render_text(report)) for i in range(51))


def test_render_many_multibyte_models_chunk_and_card_model_set():
    rows = [dict(rec(f'模型{i:03d}' + "长" * 145, "青铜"), vid=str(j))
            for i in range(45) for j in range(6)]
    report = ability.compute(rows, [])
    parts = ability.render_text(report)
    full = "".join(parts)
    assert len(parts) > 1 and all(len(p.encode("utf-8")) <= 18000 for p in parts)
    assert "|" not in full
    assert all(r["model"] in full for r in report["exec"])
    short = ability.compute(rows[:60], [])
    card = ability.render_card(short)
    assert card is not None
    card_models = {row["c1"] for element in card["body"]["elements"] if element["tag"] == "table"
                   for row in element["rows"]}
    assert card_models == {r["model"] for r in short["exec"]}
    assert all(model in "".join(ability.render_text(short)) for model in card_models)
