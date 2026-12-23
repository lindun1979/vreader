"""消息路由分类（skill_router 侧 M4 将镜像此契约）。

普通聊天不匹配任何意图（返回 None，不转发给 vreader）。命令三式：
  vr榜单 / /vreader 榜单            → board
  vr卡片 / /vreader 卡片            → card
  vr明细 <video_id>                → detail
  vr确认 <video_id> [rid8|rev:xxx] → confirm（批量 / 逐条冲突成员 / 绑版本）
"""
from __future__ import annotations

import re
from typing import NamedTuple


class Correction(NamedTuple):
    """`vr确认 <vid> <rid>@<result_rev>=<系列>/<版本>[/<变体>]` 的解析结果。"""
    rid: str
    result_rev: str
    series: str
    version: str
    variant: str


# 校正 token：记录码[@结果版本]=系列/版本[/变体]（@result_rev 可选；带则校验防陈旧明细；
# 整体无空格，走单 arg 槽）
_CORRECTION = re.compile(
    r"^([0-9A-Za-z]{6,})(?:@([0-9a-f]{6,}))?=([^/]+)/([^/]+)(?:/([^/]+))?$")

# 整视频校正 token：全部未识别=系列/版本[/变体]（本视频所有 pending_unknown，含批量题）
_CORRECT_ALL = re.compile(r"^全部未识别=([^/]+)/([^/]+)(?:/([^/]+))?$")

_DOUYIN_URL = re.compile(r"(v\.douyin\.com/|douyin\.com/(?:video|note)/|iesdouyin\.com/)")
# vr 与命令词之间允许可选空格（用户常写「vr 帮助」；vr帮助 / vr 帮助 都认）
_HELP = re.compile(r"^\s*(?:/vreader\s+帮助|vr\s*帮助)\s*$")
_BOARD = re.compile(r"^\s*(?:/vreader\s+榜单|vr\s*榜单)\s*$")
_CARD = re.compile(r"^\s*(?:/vreader\s+卡片|vr\s*卡片)\s*$")
_DETAIL = re.compile(r"^\s*(?:/vreader\s+明细|vr\s*明细)\s+(\S+)\s*$")
_CONFIRM = re.compile(r"^\s*(?:/vreader\s+确认|vr\s*确认)\s+(\S+)(?:\s+(\S+))?\s*$")


def classify(text: str) -> str | None:
    """返回 'ingest' | 'board' | 'card' | 'detail' | 'confirm' | 'help' | None。"""
    t = text or ""
    if _HELP.match(t):
        return "help"
    if _CONFIRM.match(t):
        return "confirm"
    if _DETAIL.match(t):
        return "detail"
    if _BOARD.match(t):
        return "board"
    if _CARD.match(t):
        return "card"
    if _DOUYIN_URL.search(t):
        return "ingest"
    return None


def parse_confirm(text: str) -> tuple[str, str | None]:
    """→ (video_id, arg)；arg 为逐条 rid 短码 / 'rev:<版本>' / None（批量）。"""
    m = _CONFIRM.match(text or "")
    if not m:
        return "", None
    return m.group(1), m.group(2)


def parse_detail(text: str) -> str:
    m = _DETAIL.match(text or "")
    return m.group(1) if m else ""


def parse_correction(arg: str) -> Correction | None:
    """把 confirm 的 arg（`rid@rev=系列/版本[/变体]`）解析为 Correction；不匹配 → None。
    variant 缺省为 ''。含 '=' 是「这是校正」的判定信号（由调用方先判）。"""
    m = _CORRECTION.match(arg or "")
    if not m:
        return None
    return Correction(rid=m.group(1), result_rev=m.group(2) or "", series=m.group(3),
                      version=m.group(4), variant=m.group(5) or "")


def parse_correct_all(arg: str) -> tuple[str, str, str] | None:
    """`全部未识别=系列/版本[/变体]` → (series, version, variant)；不匹配 → None。"""
    m = _CORRECT_ALL.match(arg or "")
    if not m:
        return None
    return m.group(1), m.group(2), m.group(3) or ""
