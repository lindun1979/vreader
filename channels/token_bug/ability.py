"""token_bug 能力排名：从可见记录生成统计报告、文本和飞书卡片。"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from itertools import combinations
from zoneinfo import ZoneInfo

from channels.token_bug.board import _TRUSTED_ASR


def collect(extracts: list[dict], visible: set[str], record_id_fn) -> tuple[list[dict], list[dict]]:
    records, videos, seen = [], [], set()
    for ex in extracts:
        vid = ex["video_id"]
        videos.append({"video_id": vid, "asr_model": ex.get("asr_model")})
        for r in ex["records"]:
            rid = record_id_fn(vid, r)
            if rid not in visible or rid in seen:
                continue
            seen.add(rid)
            if r["model_canonical"] != "UNKNOWN":
                records.append({**r, "vid": vid})
    return records, videos


def _rounds(r: dict) -> int:
    return max(1, r.get("rounds") or 0) if r["solved"] else 0


def _pts(r: dict) -> float:
    if not r["solved"]:
        return 0
    return {1: 3, 2: 2, 3: 1, 4: 0.5}.get(_rounds(r), 0.1)


def _percentiles(values: dict[str, float]) -> dict[str, float]:
    rounded = {m: round(v, 9) for m, v in values.items()}
    all_values = list(rounded.values())
    if len(all_values) == 1:
        return {m: 50.0 for m in rounded}
    n = len(all_values)
    return {m: 100 * (sum(x < v for x in all_values)
                      + 0.5 * (sum(x == v for x in all_values) - 1)) / (n - 1)
            for m, v in rounded.items()}


def _as_of(videos: list[dict]) -> str | None:
    dates = []
    for video in videos:
        try:
            value = int(video["video_id"])
            if value <= 0:
                continue
            date = datetime.fromtimestamp(value >> 32, ZoneInfo("Asia/Shanghai"))
            if 2016 <= date.year <= 2100:
                dates.append(date.date())
        except (TypeError, OverflowError, OSError, ValueError):
            continue
    return max(dates).isoformat() if dates else None


def compute(records: list[dict], videos: list[dict]) -> dict:
    hard, basic = defaultdict(list), defaultdict(list)
    for r in records:
        level = r["bug_level"]
        model = r["model_canonical"]
        if level in ("钻石", "王者"):
            hard[model].append(r)
        elif level in ("青铜", "白银", "黄金"):
            basic[model].append(r)

    by_bug, by_match = defaultdict(list), defaultdict(lambda: defaultdict(list))
    for rows in hard.values():
        for r in rows:
            bug = (r.get("bug_id") or "").strip().upper()
            if bug:
                by_bug[(r["bug_level"], bug)].append(_pts(r))
                by_match[(r["vid"], r["bug_level"], bug)][r["model_canonical"]].append(r)
    means = {bug: sum(points) / len(points) for bug, points in by_bug.items()
             if len(points) >= 3}

    results = defaultdict(lambda: [0, 0, 0])
    for models in by_match.values():
        best = {m: max(rs, key=lambda r: (bool(r["solved"]), -_rounds(r) if r["solved"] else 0))
                for m, rs in models.items()}
        for (a, ra), (b, rb) in combinations(best.items(), 2):
            ka = (bool(ra["solved"]), -_rounds(ra) if ra["solved"] else 0)
            kb = (bool(rb["solved"]), -_rounds(rb) if rb["solved"] else 0)
            if ka > kb:
                results[a][0] += 1
                results[b][1] += 1
            elif ka < kb:
                results[b][0] += 1
                results[a][1] += 1
            else:
                results[a][2] += 1
                results[b][2] += 1

    eligible, hard_insufficient = {}, []
    for model, rows in hard.items():
        n = len(rows)
        if n < 4:
            hard_insufficient.append({"model": model, "n": n, "reason": "below_min"})
            continue
        wins, losses, ties = results[model]
        matches = wins + losses + ties
        adjusted = [_pts(r) - means[(r["bug_level"], (r.get("bug_id") or "").strip().upper())]
                    for r in rows if (r["bug_level"], (r.get("bug_id") or "").strip().upper()) in means]
        solved_rounds = [_rounds(r) for r in rows if r["solved"]]
        eligible[model] = {
            "model": model, "n": n, "solved": len(solved_rounds),
            "avg_round": sum(solved_rounds) / len(solved_rounds) if solved_rounds else None,
            "wins": wins, "losses": losses, "ties": ties,
            "win_rate": (wins + 0.5 * ties) / matches if matches else None,
            "adj": sum(adjusted) / len(adjusted) if adjusted else None,
            "adj_n": len(adjusted),
            "k004_solved": sum(r["solved"] and (r.get("bug_id") or "").strip().upper() == "K004"
                                for r in rows),
        }
    h2h_pct = _percentiles({m: r["win_rate"] for m, r in eligible.items()
                            if r["win_rate"] is not None})
    adj_pct = _percentiles({m: r["adj"] for m, r in eligible.items() if r["adj"] is not None})
    hard_rows = []
    for model, row in eligible.items():
        flags = []
        scores = []
        if model in h2h_pct:
            scores.append(h2h_pct[model])
        else:
            flags.append("no_h2h")
        if model in adj_pct:
            scores.append(adj_pct[model])
        else:
            flags.append("no_adj")
        if not scores:
            hard_insufficient.append({"model": model, "n": row["n"], "reason": "no_signal"})
            continue
        hard_rows.append({**row, "composite": sum(scores) / len(scores), "flags": flags})
    hard_rows.sort(key=lambda r: (-r["composite"], -r["n"], r["model"]))
    hard_insufficient.sort(key=lambda r: (-r["n"], r["model"]))

    exec_rows, exec_insufficient = [], []
    z = 1.96
    for model, rows in basic.items():
        n = len(rows)
        if n < 6:
            exec_insufficient.append({"model": model, "n": n})
            continue
        first = sum(r["solved"] and _rounds(r) == 1 for r in rows)
        second = sum(r["solved"] and _rounds(r) == 2 for r in rows)
        later = sum(r["solved"] and _rounds(r) >= 3 for r in rows)
        p = first / n
        wilson = (p + z * z / (2 * n) - z * ((p * (1 - p) + z * z / (4 * n)) / n) ** 0.5) / (1 + z * z / n)
        exec_rows.append({"model": model, "n": n, "first": first, "second": second,
                          "later": later, "failed": n - first - second - later, "wilson": wilson})
    exec_rows.sort(key=lambda r: (-r["wilson"], -r["n"], r["model"]))
    exec_insufficient.sort(key=lambda r: (-r["n"], r["model"]))
    return {"hard": hard_rows, "exec": exec_rows, "hard_insufficient": hard_insufficient,
            "exec_insufficient": exec_insufficient, "n_videos": len(videos),
            "as_of": _as_of(videos),
            "fallback_asr": sum(v.get("asr_model") != _TRUSTED_ASR for v in videos)}


def _notes(flags: list[str]) -> str:
    return "、".join({"no_h2h": "无同场对手", "no_adj": "无有效难度样本"}[f] for f in flags)


def _hard_cells(row: dict, rank: int) -> list[str]:
    return [str(rank), row["model"], str(int(row["composite"] + 0.5)),
            f'{row["wins"]}-{row["losses"]}-{row["ties"]}（{int(row["win_rate"] * 100 + 0.5)}%）'
            if row["win_rate"] is not None else "—",
            f'{row["solved"]}/{row["n"]}',
            f'{row["avg_round"]:.1f}' if row["avg_round"] is not None else "—",
            str(row["k004_solved"]), _notes(row["flags"]) or "—"]


def _exec_cells(row: dict, rank: int) -> list[str]:
    return [str(rank), row["model"], f'{row["first"]}/{row["n"]}',
            str(row["second"]), str(row["later"]), str(row["failed"])]


def _insufficient(report: dict) -> list[str]:
    lines = []
    for r in report["hard_insufficient"]:
        note = "（无可比数据）" if r["reason"] == "no_signal" else ""
        lines.append(f'复杂：{r["model"]}，{r["n"]} 次{note}')
    for r in report["exec_insufficient"]:
        lines.append(f'执行：{r["model"]}，{r["n"]} 次')
    return lines


def _footer(report: dict) -> list[str]:
    lines = ["口径：复杂能力按同场同题两两对决与难度调整分排名；追加轮机会因题而异。"
             "执行力按一次过率的 Wilson 95% 下界排名。"]
    if report["fallback_asr"]:
        lines.append(f'⚠️ {report["fallback_asr"]} 条视频使用兜底 ASR，模型名和成绩可能识别不准。')
    return lines


def render_text(report: dict) -> list[str]:
    lines = ["模型能力卡片", f'覆盖 {report["n_videos"]} 视频 · 截至 {report["as_of"] or "未知"}', "",
             "🧠 复杂问题能力", "排名  模型  综合分  对决 胜-负-平  解出  均轮  K004  备注"]
    lines.extend("  ".join(_hard_cells(r, i)[:7]) + (f'（{_notes(r["flags"])}）' if r["flags"] else "")
                 for i, r in enumerate(report["hard"], 1))
    if not report["hard"]:
        lines.append("暂无达到门槛的模型")
    lines.extend(["", "🛠 执行力", "排名  模型  一次过  二轮过  三轮+  失败"])
    lines.extend("  ".join(_exec_cells(r, i)) for i, r in enumerate(report["exec"], 1))
    if not report["exec"]:
        lines.append("暂无达到门槛的模型")
    lines.extend(["", "样本不足"])
    lines.extend(_insufficient(report) or ["无"])
    lines.extend(["", *_footer(report)])
    full = "\n".join(lines)
    segments = []
    while full:
        if len(full.encode("utf-8")) <= 18000:
            segments.append(full)
            break
        size = 0
        cut = 0
        for i, char in enumerate(full):
            size += len(char.encode("utf-8"))
            if size > 18000:
                break
            cut = i + 1
        newline = full.rfind("\n", 0, cut)
        if newline >= 0:
            cut = newline + 1
        segments.append(full[:cut])
        full = full[cut:]
    return segments


def _table(headers: list[str], rows: list[list[str]]) -> dict:
    names = [f'c{i}' for i in range(len(headers))]
    return {"tag": "table", "page_size": 10,
            "columns": [{"name": name, "display_name": header, "width": "auto"}
                        for name, header in zip(names, headers)],
            "rows": [dict(zip(names, cells)) for cells in rows]}


def render_card(report: dict) -> dict | None:
    if len(report["hard"]) > 50 or len(report["exec"]) > 50:
        return None
    elements = [{"tag": "markdown", "content": "🧠 **复杂问题能力**"}]
    if report["hard"]:
        elements.append(_table(["排名", "模型", "综合分", "对决 胜-负-平", "解出 x/n", "均轮", "K004", "备注"],
                               [_hard_cells(r, i) for i, r in enumerate(report["hard"], 1)]))
    else:
        elements.append({"tag": "markdown", "content": "暂无达到门槛的模型"})
    elements.append({"tag": "markdown", "content": "🛠 **执行力**"})
    if report["exec"]:
        elements.append(_table(["排名", "模型", "一次过 x/n", "二轮过", "三轮+", "失败"],
                               [_exec_cells(r, i) for i, r in enumerate(report["exec"], 1)]))
    else:
        elements.append({"tag": "markdown", "content": "暂无达到门槛的模型"})
    elements.append({"tag": "collapsible_panel", "expanded": False,
                     "header": {"title": {"tag": "plain_text", "content": "样本不足"}},
                     "elements": [{"tag": "markdown", "content": "\n".join(_insufficient(report) or ["无"])}]})
    elements.extend({"tag": "markdown", "content": line} for line in _footer(report))
    card = {"schema": "2.0", "header": {
        "title": {"tag": "plain_text", "content": "模型能力卡片"},
        "subtitle": {"tag": "plain_text", "content": f'覆盖 {report["n_videos"]} 视频 · 截至 {report["as_of"] or "未知"}'},
    }, "body": {"elements": elements}}
    if len(json.dumps(json.dumps(card, ensure_ascii=False)).encode()) > 28000:
        return None
    return card
