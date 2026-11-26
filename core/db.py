"""SQLite 持久层。

并发纪律（learnings concurrency/sqlite-shared-connection-threads）：连接绝不跨线程
共享——每个线程/请求调用 connect() 各持一个连接；WAL + busy_timeout；写用短事务。
原子领取用 BEGIN IMMEDIATE（可移植，不依赖 RETURNING，兼容 macOS 系统 libsqlite3）。
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

# 任务状态
RECEIVED = "received"
DOWNLOADING = "downloading"
TRANSCRIBING = "transcribing"
EXTRACTING = "extracting"
RENDERING = "rendering"
SUCCEEDED = "succeeded"
RETRYABLE_FAILED = "retryable_failed"
TERMINAL_FAILED = "terminal_failed"

NONTERMINAL = (RECEIVED, DOWNLOADING, TRANSCRIBING, EXTRACTING, RENDERING)
TERMINAL = (SUCCEEDED, TERMINAL_FAILED)
MAX_RETRY = 2

# 决策（C2/C9）
AUTO_OK = "auto_ok"
PENDING = "pending"                 # 普通低置信：批量确认可批
PENDING_UNKNOWN = "pending_unknown"  # 模型名未知：批量排除，补别名表后 reprocess
PENDING_CONFLICT = "pending_conflict"  # 同一 attempt 矛盾得分：逐条确认（组内无裁决时）
PENDING_NEW_VERSION = "pending_new_version"  # 三元组合法但版本未登记：vr确认 一次入库
PENDING_SUSPECT = "pending_suspect"  # 疑似历史回顾（标题同系列只列别的版本）：批量排除，逐条确认
APPROVED = "approved"
REJECTED_CONFLICT = "rejected_conflict"  # 冲突组落败方：裁决恒存
EXPIRED = "expired"
STALE = "stale"
BOARD_VISIBLE = (AUTO_OK, APPROVED)
# 凭指纹继承（apply_decisions 遇到旧裁决不重判）：人工批准与冲突拒绝
PERSISTENT_DECISIONS = (APPROVED, REJECTED_CONFLICT)
# mark_stale 豁免（缺失也不置 stale）：仅 rejected_conflict（裁决恒存，消除"stale 抹拒绝
# 再现重开"反例）。APPROVED 缺失仍照常 stale（规则5，带 ⚠️ 单独计数提示）。
STALE_EXEMPT = (REJECTED_CONFLICT,)
PENDING_KINDS = (PENDING, PENDING_UNKNOWN, PENDING_CONFLICT, PENDING_NEW_VERSION, PENDING_SUSPECT)
# 会过期的待确认态（pending_conflict 不过期——冲突需人工裁决，不该静默 expire）
EXPIRABLE_PENDING = (PENDING, PENDING_UNKNOWN, PENDING_NEW_VERSION, PENDING_SUSPECT)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  aweme_id     TEXT PRIMARY KEY,
  channel      TEXT NOT NULL,
  raw_link     TEXT NOT NULL,
  chat_id      TEXT,
  sender_id    TEXT,
  title        TEXT,
  status       TEXT NOT NULL,
  retry_count  INTEGER NOT NULL DEFAULT 0,
  next_retry_at REAL NOT NULL DEFAULT 0,
  error        TEXT,
  created_at   REAL NOT NULL,
  updated_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, next_retry_at);

CREATE TABLE IF NOT EXISTS notification_outbox (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id       TEXT NOT NULL,
  content       TEXT NOT NULL,
  created_at    REAL NOT NULL,
  sent_at       REAL,
  attempt_count INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL DEFAULT 0,
  last_attempt_at REAL,
  last_error    TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_undelivered ON notification_outbox(sent_at, next_attempt_at);

CREATE TABLE IF NOT EXISTS record_decisions (
  record_id     TEXT PRIMARY KEY,
  aweme_id      TEXT NOT NULL,
  decision      TEXT NOT NULL,
  extractor_version TEXT,
  prompt_hash   TEXT,
  approved_by   TEXT,
  approved_at   REAL,
  created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_aweme ON record_decisions(aweme_id);

CREATE TABLE IF NOT EXISTS known_versions (
  series      TEXT NOT NULL,
  version     TEXT NOT NULL,
  variant     TEXT NOT NULL DEFAULT '',
  source      TEXT NOT NULL CHECK (source IN ('seed','confirm')),
  approved_by TEXT,
  created_at  REAL NOT NULL,
  PRIMARY KEY (series, version, variant)
);

-- 校正操作 journal（V-M16）：记录「改名+登记+确认」的持久操作，供崩溃恢复（CAS）。
-- status: committed（DB 已提交、文件待写/待校验） | done（文件已落） | needs_review（人工介入）。
CREATE TABLE IF NOT EXISTS correction_operations (
  op_id                 TEXT PRIMARY KEY,
  aweme_id              TEXT NOT NULL,
  old_rid               TEXT NOT NULL,
  new_rid               TEXT NOT NULL,
  target_extract_json   TEXT NOT NULL,
  source_extract_sha256 TEXT NOT NULL,
  target_extract_sha256 TEXT NOT NULL,
  status                TEXT NOT NULL,
  last_error            TEXT,
  created_at            REAL NOT NULL,
  resolved_at           REAL
);
CREATE INDEX IF NOT EXISTS idx_corrop_status ON correction_operations(status);
-- 每视频至多一条未完成（committed）op：正常路径必须前一条 done 才建下一条。
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_committed_corrop_per_aweme
  ON correction_operations(aweme_id) WHERE status='committed';
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def connect_ro(db_path: str | Path) -> sqlite3.Connection:
    """严格只读连接：mode=ro + query_only=ON，**不写 journal_mode、不建表、不 init**。
    供进程外只读查询（如 --list-corrections）在 serve 运行时安全打开库，规避
    learnings sqlite-wal-external-writable-connection（外部可写连接 checkpoint+unlink -wal）。"""
    conn = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def init(db_path: str | Path) -> None:
    """建表 + 幂等 seed known_versions（serve 与 CLI 写路径同经此路径，M07）。"""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(_SCHEMA)
        seed_known_versions(conn, commit=False)
        conn.commit()
    finally:
        conn.close()


# ---------- tasks ----------

def insert_task(conn: sqlite3.Connection, *, aweme_id: str, channel: str,
                raw_link: str, chat_id: str, sender_id: str, title: str) -> bool:
    """返回 True=新建，False=已存在（幂等）。"""
    now = time.time()
    try:
        conn.execute(
            "INSERT INTO tasks(aweme_id, channel, raw_link, chat_id, sender_id, title,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (aweme_id, channel, raw_link, chat_id, sender_id, title, RECEIVED, now, now))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False


def requeue_failed_task(conn: sqlite3.Connection, aweme_id: str, *, raw_link: str,
                        chat_id: str, sender_id: str) -> bool:
    """用户重发已 terminal_failed 的链接：重置为 received（retry_count 清零）。
    条件 UPDATE 只动 terminal_failed 行；返回 True=已重新排队。"""
    cur = conn.execute(
        "UPDATE tasks SET status=?, retry_count=0, next_retry_at=0, error=NULL,"
        " raw_link=?, chat_id=?, sender_id=?, updated_at=? WHERE aweme_id=? AND status=?",
        (RECEIVED, raw_link, chat_id, sender_id, time.time(), aweme_id, TERMINAL_FAILED))
    conn.commit()
    return cur.rowcount > 0


def claim_next(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """原子领取一个可执行任务（received 或到点的 retryable_failed）。"""
    now = time.time()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM tasks WHERE (status=? OR (status=? AND next_retry_at<=?))"
            " ORDER BY created_at LIMIT 1",
            (RECEIVED, RETRYABLE_FAILED, now)).fetchone()
        if row is None:
            conn.commit()
            return None
        conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE aweme_id=?",
                     (DOWNLOADING, now, row["aweme_id"]))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return conn.execute("SELECT * FROM tasks WHERE aweme_id=?", (row["aweme_id"],)).fetchone()


def set_status(conn: sqlite3.Connection, aweme_id: str, status: str,
               *, error: str | None = None) -> None:
    conn.execute("UPDATE tasks SET status=?, error=?, updated_at=? WHERE aweme_id=?",
                 (status, error, time.time(), aweme_id))
    conn.commit()


def finalize_task(conn: sqlite3.Connection, aweme_id: str, status: str, *,
                  error: str | None = None, chat_id: str | None = None,
                  content: str | None = None, retry_count: int | None = None,
                  next_retry_at: float | None = None) -> None:
    """C1 事务所有权：终态/退避状态更新 + （可选）通知写 outbox，同一连接一次 commit；
    异常 rollback 后 re-raise（有 chat_id 的任务任何终态路径必经此带通知）。"""
    now = time.time()
    sets = ["status=?", "error=?", "updated_at=?"]
    vals: list = [status, error, now]
    if retry_count is not None:
        sets.append("retry_count=?"); vals.append(retry_count)
    if next_retry_at is not None:
        sets.append("next_retry_at=?"); vals.append(next_retry_at)
    vals.append(aweme_id)
    try:
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE aweme_id=?", vals)
        if chat_id and content:
            enqueue_notification(conn, chat_id, content, commit=False)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def mark_retry_or_terminal(conn: sqlite3.Connection, aweme_id: str, error: str,
                           *, backoff_base: float = 60.0,
                           chat_id: str | None = None) -> str:
    """失败后按 retry_count 决定 retryable 还是 terminal。返回落定的状态。
    落 terminal 时，通知与状态在同一事务写出（C1，无静默失败）。"""
    row = conn.execute("SELECT retry_count FROM tasks WHERE aweme_id=?", (aweme_id,)).fetchone()
    rc = (row["retry_count"] if row else 0) + 1
    if rc > MAX_RETRY:
        content = f"❌ 处理失败（已重试耗尽）：{error[:120]}" if chat_id else None
        finalize_task(conn, aweme_id, TERMINAL_FAILED, error=error,
                      chat_id=chat_id, content=content, retry_count=rc)
        return TERMINAL_FAILED
    next_at = time.time() + backoff_base * (2 ** (rc - 1))
    finalize_task(conn, aweme_id, RETRYABLE_FAILED, error=error,
                  retry_count=rc, next_retry_at=next_at)
    return RETRYABLE_FAILED


def recover_nonterminal(conn: sqlite3.Connection) -> int:
    """启动恢复：把卡在执行中的任务递增 retry_count 后置回 received（毒丸防护，cf5 #1
    ——反复崩溃进程的任务不无限恢复）；超 MAX_RETRY 的置 terminal 并写通知。
    返回置回 received（可再领取）的数量。RECEIVED 态任务（未启动）不动、不计次。"""
    rows = conn.execute(
        "SELECT aweme_id, chat_id, retry_count FROM tasks WHERE status IN (?,?,?,?)",
        (DOWNLOADING, TRANSCRIBING, EXTRACTING, RENDERING)).fetchall()
    now = time.time()
    recovered = 0
    for r in rows:
        rc = r["retry_count"] + 1
        if rc > MAX_RETRY:
            content = "❌ 处理失败（多次中断已放弃）。可重新发链接重试。" if r["chat_id"] else None
            finalize_task(conn, r["aweme_id"], TERMINAL_FAILED,
                          error="recover: 超过恢复次数上限（疑似毒丸）",
                          chat_id=r["chat_id"], content=content, retry_count=rc)
        else:
            finalize_task(conn, r["aweme_id"], RECEIVED, retry_count=rc, next_retry_at=0)
            recovered += 1
    return recovered


def count_active(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE status IN (?,?,?,?,?,?)",
        (RECEIVED, DOWNLOADING, TRANSCRIBING, EXTRACTING, RENDERING, RETRYABLE_FAILED)
    ).fetchone()["c"]


def get_task(conn: sqlite3.Connection, aweme_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tasks WHERE aweme_id=?", (aweme_id,)).fetchone()


# ---------- notification outbox ----------

def enqueue_notification(conn: sqlite3.Connection, chat_id: str, content: str,
                         *, commit: bool = True) -> None:
    """写通知。commit=False 时由调用方在同一事务提交（与状态更新原子）。"""
    conn.execute(
        "INSERT INTO notification_outbox(chat_id, content, created_at, next_attempt_at)"
        " VALUES (?,?,?,?)", (chat_id, content, time.time(), 0.0))
    if commit:
        conn.commit()


def claim_due_notifications(conn: sqlite3.Connection, limit: int = 10) -> list[sqlite3.Row]:
    now = time.time()
    return conn.execute(
        "SELECT * FROM notification_outbox WHERE sent_at IS NULL AND next_attempt_at<=?"
        " ORDER BY id LIMIT ?", (now, limit)).fetchall()


def mark_notification_sent(conn: sqlite3.Connection, nid: int) -> None:
    now = time.time()
    conn.execute("UPDATE notification_outbox SET sent_at=?, last_attempt_at=? WHERE id=?",
                 (now, now, nid))
    conn.commit()


def mark_notification_failed(conn: sqlite3.Connection, nid: int, err: str,
                             *, backoff_base: float = 30.0, max_backoff: float = 1800.0) -> None:
    now = time.time()
    row = conn.execute("SELECT attempt_count FROM notification_outbox WHERE id=?", (nid,)).fetchone()
    ac = (row["attempt_count"] if row else 0) + 1
    delay = min(backoff_base * (2 ** (ac - 1)), max_backoff)
    conn.execute(
        "UPDATE notification_outbox SET attempt_count=?, last_attempt_at=?, last_error=?,"
        " next_attempt_at=? WHERE id=?", (ac, now, err[:500], now + delay, nid))
    conn.commit()


def outbox_health(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) c, MIN(created_at) oldest FROM notification_outbox WHERE sent_at IS NULL"
    ).fetchone()
    oldest_age = (time.time() - row["oldest"]) if row["oldest"] else 0
    return {"undelivered": row["c"], "oldest_age_s": round(oldest_age, 1)}


# ---------- record decisions ----------

def upsert_decision(conn: sqlite3.Connection, *, record_id: str, aweme_id: str,
                    decision: str, extractor_version: str, prompt_hash: str,
                    approved_by: str | None = None, approved_at: float | None = None,
                    commit: bool = True) -> None:
    conn.execute(
        "INSERT INTO record_decisions(record_id, aweme_id, decision, extractor_version,"
        " prompt_hash, approved_by, approved_at, created_at) VALUES (?,?,?,?,?,?,?,?)"
        " ON CONFLICT(record_id) DO UPDATE SET decision=excluded.decision,"
        " extractor_version=excluded.extractor_version, prompt_hash=excluded.prompt_hash",
        (record_id, aweme_id, decision, extractor_version, prompt_hash,
         approved_by, approved_at, time.time()))
    if commit:
        conn.commit()


def get_decision(conn: sqlite3.Connection, record_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM record_decisions WHERE record_id=?", (record_id,)).fetchone()


def mark_stale(conn: sqlite3.Connection, aweme_id: str, keep_ids: set[str],
               *, commit: bool = True) -> int:
    """当前 extract 已不含的记录置 stale；裁决恒存的（approved/rejected_conflict）跳过
    ——裁决不是产物状态，记录本次缺失不抹裁决（C2.3，消除 stale 抹拒绝再现重开的反例）。"""
    rows = conn.execute(
        "SELECT record_id, decision FROM record_decisions WHERE aweme_id=?", (aweme_id,)).fetchall()
    n = 0
    for r in rows:
        if r["record_id"] not in keep_ids and r["decision"] not in STALE_EXEMPT:
            conn.execute("UPDATE record_decisions SET decision=? WHERE record_id=?",
                         (STALE, r["record_id"]))
            n += 1
    if commit:
        conn.commit()
    return n


def list_decisions_for_video(conn: sqlite3.Connection, aweme_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT record_id, decision FROM record_decisions WHERE aweme_id=?", (aweme_id,)).fetchall()


def approve_pending_for_video(conn: sqlite3.Connection, aweme_id: str, approver: str) -> int:
    """批量确认：PENDING 与 PENDING_NEW_VERSION 均置 APPROVED（M04）。新版本登记由
    上层 extract.approve_pending_for_video 在同事务内逐条 register_known_version 完成。"""
    now = time.time()
    cur = conn.execute(
        "UPDATE record_decisions SET decision=?, approved_by=?, approved_at=? WHERE aweme_id=?"
        " AND decision IN (?,?)",
        (APPROVED, approver, now, aweme_id, PENDING, PENDING_NEW_VERSION))
    conn.commit()
    return cur.rowcount


def expire_old_pending(conn: sqlite3.Connection, older_than_s: float) -> int:
    """过期 pending / pending_unknown / pending_new_version / pending_suspect（pending_conflict 不过期）。"""
    cutoff = time.time() - older_than_s
    q = ",".join("?" * len(EXPIRABLE_PENDING))
    cur = conn.execute(
        f"UPDATE record_decisions SET decision=? WHERE decision IN ({q}) AND created_at<?",
        (EXPIRED, *EXPIRABLE_PENDING, cutoff))
    conn.commit()
    return cur.rowcount


# ---------- known_versions（新版本首次确认制，M04/M07）----------

def seed_known_versions(conn: sqlite3.Connection, *, commit: bool = True) -> int:
    """从 models.yml 的 seed_versions / seed_variant_versions 幂等播种（source='seed'）。
    INSERT OR IGNORE：重复 seed 无操作；已有 confirm 行不被覆盖（保原审计）。返回尝试行数。"""
    from . import models
    data = models.load_series()
    now = time.time()
    rows = []
    for series, cfg in data.items():
        for v in (cfg.get("seed_versions") or []):
            rows.append((series, models.norm_version(str(v)), ""))
        for variant, vers in (cfg.get("seed_variant_versions") or {}).items():
            for v in vers:
                rows.append((series, models.norm_version(str(v)), variant))
    for series, version, variant in rows:
        conn.execute(
            "INSERT OR IGNORE INTO known_versions(series, version, variant, source,"
            " approved_by, created_at) VALUES (?,?,?,'seed',NULL,?)",
            (series, version, variant, now))
    if commit:
        conn.commit()
    return len(rows)


def register_known_version(conn: sqlite3.Connection, series: str, version: str,
                           variant: str, approver: str | None, *, commit: bool = False) -> None:
    """登记一个已知版本（source='confirm'）。只收调用方 conn，**禁止内部
    connect/init/BEGIN/commit**（沿用 upsert_decision(commit=False) 惯例，M05）。
    INSERT OR IGNORE：已存在（含 seed 行）不覆盖、不改审计。"""
    conn.execute(
        "INSERT OR IGNORE INTO known_versions(series, version, variant, source,"
        " approved_by, created_at) VALUES (?,?,?,'confirm',?,?)",
        (series, version, variant or "", approver, time.time()))
    if commit:
        conn.commit()


def list_known_versions(conn: sqlite3.Connection) -> set[tuple[str, str, str]]:
    """读已提交的已知版本三元组集合（供 prompt 注入/热词/决策判定）。"""
    rows = conn.execute("SELECT series, version, variant FROM known_versions").fetchall()
    return {(r["series"], r["version"], r["variant"]) for r in rows}


def known_versions_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """读全部 known_versions 行（含 source/created_at，供热词排序/明细）。"""
    return conn.execute(
        "SELECT series, version, variant, source, created_at FROM known_versions").fetchall()


def board_visible_ids(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT record_id FROM record_decisions WHERE decision IN (?,?)",
                        BOARD_VISIBLE).fetchall()
    return {r["record_id"] for r in rows}


# ---------- 校正操作 journal（V-M16）----------
CORR_COMMITTED = "committed"
CORR_DONE = "done"
CORR_NEEDS_REVIEW = "needs_review"


def insert_correction_op(conn: sqlite3.Connection, *, op_id: str, aweme_id: str,
                         old_rid: str, new_rid: str, target_extract_json: str,
                         source_sha: str, target_sha: str,
                         commit: bool = False) -> None:
    """写 committed journal 行（只收调用方 conn，commit=False 惯例，对齐 register_known_version）。
    部分唯一索引 idx_one_committed_corrop_per_aweme 保证每视频至多一条 committed。"""
    conn.execute(
        "INSERT INTO correction_operations(op_id, aweme_id, old_rid, new_rid,"
        " target_extract_json, source_extract_sha256, target_extract_sha256,"
        " status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (op_id, aweme_id, old_rid, new_rid, target_extract_json, source_sha, target_sha,
         CORR_COMMITTED, time.time()))
    if commit:
        conn.commit()


def unfinished_op_for(conn: sqlite3.Connection, aweme_id: str) -> sqlite3.Row | None:
    """返回该视频未完成（committed 或 needs_review）的 op 行，或 None。"""
    return conn.execute(
        "SELECT * FROM correction_operations WHERE aweme_id=? AND status IN (?,?)"
        " ORDER BY created_at, op_id LIMIT 1",
        (aweme_id, CORR_COMMITTED, CORR_NEEDS_REVIEW)).fetchone()


def list_committed_ops(conn: sqlite3.Connection, aweme_id: str | None = None) -> list[sqlite3.Row]:
    """按 (created_at, op_id) 升序列出 committed 行；aweme_id=None 为全量（启动恢复用）。"""
    if aweme_id is None:
        return conn.execute(
            "SELECT * FROM correction_operations WHERE status=? ORDER BY created_at, op_id",
            (CORR_COMMITTED,)).fetchall()
    return conn.execute(
        "SELECT * FROM correction_operations WHERE status=? AND aweme_id=? ORDER BY created_at, op_id",
        (CORR_COMMITTED, aweme_id)).fetchall()


def get_correction_op(conn: sqlite3.Connection, op_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM correction_operations WHERE op_id=?", (op_id,)).fetchone()


def mark_op_status(conn: sqlite3.Connection, op_id: str, status: str, *,
                   last_error: str | None = None, resolved_at: float | None = None,
                   commit: bool = False) -> None:
    conn.execute(
        "UPDATE correction_operations SET status=?, last_error=?, resolved_at=? WHERE op_id=?",
        (status, last_error, resolved_at, op_id))
    if commit:
        conn.commit()


def list_all_corrections(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """列全部 op（供 --list-corrections 只读展示），按 created_at 升序。"""
    return conn.execute(
        "SELECT op_id, aweme_id, old_rid, new_rid, status, last_error, created_at, resolved_at"
        " FROM correction_operations ORDER BY created_at, op_id").fetchall()


# ---------- rid 迁移（C9/V-M15：身份键改造的生产兼容收尾）----------

_MIGRATE_PRIORITY = {
    APPROVED: 5, REJECTED_CONFLICT: 4,
    PENDING_CONFLICT: 3, PENDING_UNKNOWN: 3, PENDING: 3, PENDING_SUSPECT: 3,
    AUTO_OK: 2, STALE: 1, EXPIRED: 1,
}


def _merge_decision_rows(rows: list[sqlite3.Row], target_rid: str, aweme_id: str) -> dict:
    """合并多源为目标行：优先级 APPROVED>rejected>pending>auto_ok>stale/expired；
    多个 APPROVED 取最早 approved_at（保留其 approved_by/at）。返回目标行字段 dict。"""
    best = max(rows, key=lambda r: (_MIGRATE_PRIORITY.get(r["decision"], 0),
                                    -(r["approved_at"] or float("inf"))
                                    if r["decision"] == APPROVED else 0))
    approvers = [r for r in rows if r["decision"] == APPROVED]
    approver = min(approvers, key=lambda r: (r["approved_at"] or float("inf"))) if approvers else None
    return {
        "record_id": target_rid, "aweme_id": aweme_id, "decision": best["decision"],
        "extractor_version": best["extractor_version"], "prompt_hash": best["prompt_hash"],
        "approved_by": approver["approved_by"] if approver else None,
        "approved_at": approver["approved_at"] if approver else None,
        "created_at": min(r["created_at"] for r in rows),
    }


def migrate_rid_group(conn: sqlite3.Connection, target_rid: str, source_rids: list[str],
                      aweme_id: str, *, expected_before: dict[str, str] | None = None) -> str:
    """把一组源 rid 合并迁移到 target_rid（单事务，v6 C9）。
    - 前置校验：源行现状须与审计单登记一致（expected_before），不符 → 拒绝该组。
    - APPROVED 与 rejected_conflict 并存（理论不应出现）→ 拒绝，标人工。
    - DELETE 显式排除 target_rid（防 INSERT 后 DELETE 全部源把目标删掉，v6 修订）。
    - 幂等：非目标源均已消失 ∧ 目标行==预期合并结果 → no-op。
    返回 'migrated' | 'noop' | 'rejected_precondition' | 'rejected_manual'。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        q = ",".join("?" * len(source_rids))
        rows = conn.execute(
            f"SELECT * FROM record_decisions WHERE record_id IN ({q})", source_rids).fetchall()
        present = {r["record_id"]: r for r in rows}
        if expected_before is not None:
            for rid, exp in expected_before.items():
                cur = present.get(rid)
                if (cur["decision"] if cur else None) != exp:
                    conn.rollback()
                    return "rejected_precondition"
        decs = {r["decision"] for r in rows}
        if APPROVED in decs and REJECTED_CONFLICT in decs:
            conn.rollback()
            return "rejected_manual"
        non_target = [rid for rid in source_rids if rid != target_rid]
        target_now = present.get(target_rid)
        merged = _merge_decision_rows(rows, target_rid, aweme_id) if rows else None
        # 幂等判据：非目标源均已消失 ∧ 目标行 == 预期合并结果
        if all(rid not in present for rid in non_target) and target_now is not None and merged is not None:
            if (target_now["decision"] == merged["decision"]
                    and target_now["approved_by"] == merged["approved_by"]):
                conn.rollback()
                return "noop"
        if merged is None:
            conn.rollback()
            return "noop"
        if non_target:
            dq = ",".join("?" * len(non_target))
            conn.execute(f"DELETE FROM record_decisions WHERE record_id IN ({dq})", non_target)
        conn.execute(
            "INSERT OR REPLACE INTO record_decisions(record_id, aweme_id, decision,"
            " extractor_version, prompt_hash, approved_by, approved_at, created_at)"
            " VALUES (:record_id,:aweme_id,:decision,:extractor_version,:prompt_hash,"
            ":approved_by,:approved_at,:created_at)", merged)
        conn.commit()
        return "migrated"
    except Exception:
        conn.rollback()
        raise
