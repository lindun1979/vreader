"""能力卡片端点：响应、只读行为及发布快照的一致性。"""
import hashlib
import json
import threading
import time
from contextlib import closing, contextmanager
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from channels.token_bug import ability, board
from core import config, db, extract, pipeline, routing, service, util


def _record(rounds=1, *, level="王者", confidence=0.9, bug_id="K005"):
    score = max(0, extract.MAX_SCORE[level] - rounds + 1)
    return {"model_raw": "GLM-5.3", "model_canonical": "GLM-5.3",
            "bug_level": level, "bug_id": bug_id, "score": score,
            "solved": True, "rounds": rounds, "evidence_quote": "十个字以上的证据片段",
            "confidence": confidence}


def _extract(aid, records):
    return {"video_id": aid, "title": "t", "extracted_at": "x",
            "extractor_version": extract.EXTRACTOR_VERSION, "prompt_hash": "ph",
            "asr_model": "gladia-v2", "records": records,
            "result_rev": extract.result_rev(aid, records)}


def _save(ex):
    d = config.video_dir("token_bug", ex["video_id"])
    d.mkdir(parents=True, exist_ok=True)
    util.atomic_write_text(d / "extract.json", json.dumps(ex, ensure_ascii=False))


def _decision(conn, aid, record, state):
    db.upsert_decision(conn, record_id=extract.record_id(aid, record), aweme_id=aid,
                       decision=state, extractor_version="test", prompt_hash="test")


@contextmanager
def _server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), service._Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def _post(url, path="/card", raw=b"{}", *, signed=True, signature=None):
    headers = {"Content-Type": "application/json"}
    if signed:
        ts = str(int(time.time()))
        headers.update({"X-Timestamp": ts,
                        "X-Signature": signature if signature is not None else service.sign(ts, raw)})
    req = Request(url + path, data=raw, headers=headers, method="POST")
    try:
        with urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read())
    except HTTPError as err:
        return err.code, json.loads(err.read())


def _tables_hash(conn):
    result = {}
    for table in ("tasks", "record_decisions", "known_versions", "notification_outbox",
                  "correction_operations"):
        rows = [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        result[table] = hashlib.sha256(repr(rows).encode()).hexdigest()
    return result


def test_card_http_responses(conn, monkeypatch):
    monkeypatch.setattr(config, "HMAC_SECRET", "secret")
    aid = "card1"
    records = [_record(level="青铜", bug_id=f"B{i:03}") for i in range(6)]
    _save(_extract(aid, records))
    for record in records:
        _decision(conn, aid, record, db.AUTO_OK)
    with _server() as url:
        for signed, signature in ((False, None), (True, "bad")):
            code, body = _post(url, signed=signed, signature=signature)
            assert code == 401 and "card" not in body and "segments" not in body
        for path, raw, expected in (("/card", b"{", 400), ("/missing", b"{}", 404)):
            code, body = _post(url, path, raw)
            assert code == expected and "card" not in body and "segments" not in body
        code, body = _post(url)
        assert code == 200 and isinstance(body["card"], dict)
        assert body["segments"] and body["reply_text"] == "".join(body["segments"])
        monkeypatch.setattr(pipeline, "build_ability_card", lambda _: (_ for _ in ()).throw(RuntimeError("boom")))
        code, body = _post(url)
        assert code == 500 and "card" not in body and "segments" not in body


def test_card_visible_valid_and_read_only(conn, monkeypatch, data_dir):
    monkeypatch.setattr(config, "HMAC_SECRET", "secret")
    aid = "visible"
    records = [_record(level="青铜", bug_id=f"B{i:03}") for i in range(6)]
    records += [_record(level="青铜", bug_id="B100", confidence=0.5),
                _record(level="青铜", bug_id="B101", confidence=0.5)]
    _save(_extract(aid, records))
    for record, state in zip(records, [db.AUTO_OK] * 6 + [db.APPROVED, db.PENDING]):
        _decision(conn, aid, record, state)
    bad = _extract("broken", [_record()])
    bad["records"][0]["rounds"] = "invalid"
    _save(bad)
    board_path = config.channel_dir("token_bug") / "board.md"
    util.atomic_write_text(board_path, "existing board")
    before_hash, before_stat = _tables_hash(conn), board_path.stat().st_mtime_ns
    seen = []
    original = ability.compute

    def capture(records, videos):
        seen.append(records)
        return original(records, videos)

    monkeypatch.setattr(ability, "compute", capture)
    with _server() as url:
        code, body = _post(url)
    assert code == 200 and body["segments"]
    assert len(seen[0]) == 7
    assert {extract.record_id(aid, r) for r in seen[0]} == {
        extract.record_id(aid, r) for r in records[:7]}
    assert body["card"]["header"]
    assert _tables_hash(conn) == before_hash
    assert board_path.read_text() == "existing board" and board_path.stat().st_mtime_ns == before_stat


def test_board_regression(conn, monkeypatch):
    monkeypatch.setattr(config, "HMAC_SECRET", "secret")
    aid = "board1"
    ex = _extract(aid, [_record()])
    _save(ex)
    _decision(conn, aid, ex["records"][0], db.APPROVED)
    expected = board.render([ex], db.board_visible_ids(conn), extract.record_id)
    with _server() as url:
        code, body = _post(url, "/board")
    assert code == 200 and body["reply_text"].encode() == expected.encode()
    assert (config.channel_dir("token_bug") / "board.md").read_bytes() == expected.encode()


def test_snapshot_confirm_blocked(conn, monkeypatch):
    monkeypatch.setattr(config, "HMAC_SECRET", "secret")
    monkeypatch.setattr(config, "ADMIN_SENDER_ID", "admin")
    aid = "confirm1"
    ex = _extract(aid, [_record(confidence=0.5)])
    _save(ex)
    _decision(conn, aid, ex["records"][0], db.PENDING)
    entered, release, confirmed = threading.Event(), threading.Event(), threading.Event()
    original = db.board_visible_ids

    def pause(c):
        entered.set()
        assert release.wait(5)
        return original(c)

    monkeypatch.setattr(db, "board_visible_ids", pause)
    with _server() as url:
        response = {}
        reader = threading.Thread(target=lambda: response.setdefault("first", _post(url)))
        reader.start()
        assert entered.wait(5)

        def confirm():
            with closing(db.connect(service.db_path())) as other:
                service.handle_confirm(other, {"text": f"vr确认 {aid}", "sender_id": "admin"})
            confirmed.set()

        writer = threading.Thread(target=confirm)
        writer.start()
        assert not confirmed.wait(0.15)
        release.set()
        reader.join(5)
        writer.join(5)
        assert confirmed.is_set() and response["first"][0] == 200
        assert "GLM-5.3" not in response["first"][1]["reply_text"]
        assert "GLM-5.3" in _post(url)[1]["reply_text"]


def test_snapshot_cross_file_db(conn, monkeypatch):
    monkeypatch.setattr(config, "HMAC_SECRET", "secret")
    aid = "cross1"
    old, new = _extract(aid, [_record(1)]), _extract(aid, [_record(3)])
    rid_old, rid_new = (extract.record_id(aid, ex["records"][0]) for ex in (old, new))
    assert rid_old != rid_new
    _save(old)
    _decision(conn, aid, old["records"][0], db.APPROVED)
    entered, release, published = threading.Event(), threading.Event(), threading.Event()
    original_visible = db.board_visible_ids
    observed = []
    original_compute = ability.compute

    def pause(c):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return original_visible(c)

    def capture(records, videos):
        observed.append([(extract.record_id(r["vid"], r), r["rounds"]) for r in records])
        return original_compute(records, videos)

    monkeypatch.setattr(db, "board_visible_ids", pause)
    monkeypatch.setattr(ability, "compute", capture)

    def publish():
        with closing(db.connect(service.db_path())) as other:
            from core import lock
            with lock.publish_lock:
                _save(new)  # util.atomic_write_text：与生产发布相同的文件原语
                db.upsert_decision(other, record_id=rid_new, aweme_id=aid,
                                   decision=db.APPROVED, extractor_version="test", prompt_hash="test",
                                   commit=False)
                other.execute("UPDATE record_decisions SET decision=? WHERE record_id=?",
                              (db.STALE, rid_old))
                other.commit()
        published.set()

    with _server() as url:
        response = {}
        reader = threading.Thread(target=lambda: response.setdefault("first", _post(url)))
        reader.start()
        assert entered.wait(5)
        writer = threading.Thread(target=publish)
        writer.start()
        assert not published.wait(0.15)
        release.set()
        reader.join(5)
        writer.join(5)
        assert published.is_set() and response["first"][0] == 200
        assert _post(url)[0] == 200
    assert observed == [[(rid_old, 1)], [(rid_new, 3)]]
    old_with_new, _ = ability.collect([old], {rid_new}, extract.record_id)
    new_with_old, _ = ability.collect([new], {rid_old}, extract.record_id)
    assert len(old_with_new) == len(new_with_old) == 0


def test_routing_card():
    assert routing.classify("vr卡片") == "card"
    assert routing.classify("vr 卡片") == "card"
    assert routing.classify("/vreader 卡片") == "card"
    assert routing.classify("vr卡片 x") is None
    for text, kind in (("vr榜单", "board"), ("vr帮助", "help"),
                       ("vr明细 123", "detail"), ("vr确认 123", "confirm"),
                       ("https://v.douyin.com/abc", "ingest")):
        assert routing.classify(text) == kind


def test_card_direct_read_only(conn, monkeypatch):
    aid = "direct"
    ex = _extract(aid, [_record()])
    _save(ex)
    _decision(conn, aid, ex["records"][0], db.APPROVED)
    before = _tables_hash(conn)
    code, reply, extra = service.handle_card(conn, {})
    assert code == 200 and reply == "".join(extra["segments"])
    assert isinstance(extra["card"], dict)
    assert _tables_hash(conn) == before
    monkeypatch.setattr(ability, "render_card", lambda report: None)
    code, reply, extra = service.handle_card(conn, {})
    assert code == 200 and "card" not in extra and reply == "".join(extra["segments"])
