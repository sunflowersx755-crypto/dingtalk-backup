import json
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from dingtalk_backup import config, db, lock
from dingtalk_backup.config import Config, load_config
from dingtalk_backup.lock import SyncLock, SyncLockError


def test_ingest_projection_and_detail_protection(tmp_path):
    cfg = Config(tmp_path, self_sender_ids=("demo",))
    base = dict(conversationId="c", messageId="m", text="初稿", time="2025-01-01",
                senderId="demo", senderName="测试发送者")
    fields = dict(quotedMessage={"text": "引用"}, forwarded=[{"content": "内容"}],
                  forwardMessages=[{"text": "转发"}], resourceRefs=[{"mediaId": "i"}],
                  resources=[{"fileId": "f", "fileName": "Demo_1.txt"}],
                  reactions=[{"emoji": "👍"}], emotionReplyList=[{"emoji": "🌿"}])
    with db.open_rw(":memory:") as conn:
        db.init_schema(conn, cfg)
        msg_id = db.ingest(conn, base)
        db.ingest(conn, base | fields, detailed=True)
        for empty in (None, [], {}, [{"short": True}]):
            assert db.ingest(conn, base | dict.fromkeys(fields, empty) | {"text": "终稿"}) == msg_id
        raw = json.loads(conn.execute("SELECT raw_json FROM messages").fetchone()[0])
        assert all(raw[k] == v for k, v in fields.items())
        assert db.search_messages(conn, "初稿") == []
        assert db.search_messages(conn, "终稿", cid="other") == []
        for q in ("终稿", "引用", "转发", "demo_", "发送者"):
            hit, = db.search_messages(conn, q)
            assert hit["is_self"] and hit["highlights"]
        stats = db.get_stats(conn)
        assert stats["messages"] == stats["contacts"] == 1
        assert stats["attachments"] == 2
        assert conn.execute("SELECT count(*) FROM messages_fts").fetchone()[0] == 1


@pytest.mark.parametrize("empty", [None, "", [], {}])
def test_brief_empty_fields_preserve_detail_and_search(tmp_path, empty):
    fields = dict(text="完整正文", content={"text": "正文"}, senderName="发送者", conversationTitle="会话",
                  quotedMessage={"text": "引用"})
    base = dict(conversationId="c", messageId="m", time="2025-01-01")
    with db.open_rw(":memory:") as conn:
        db.init_schema(conn, Config(tmp_path))
        db.ingest(conn, base | fields, detailed=True)
        db.ingest(conn, base | dict.fromkeys(fields, empty))
        assert json.loads(conn.execute("SELECT raw_json FROM messages").fetchone()[0]) == base | fields
        hit, = db.search_messages(conn, "完整正文")
        assert (hit["sender_name"], hit["title"]) == ("发送者", "会话")


def test_posix_archive_permissions(tmp_path, monkeypatch):
    cfg = Config(tmp_path)
    folder = cfg.db_path.parent
    folder.mkdir(mode=0o755)
    if os.name != "posix":
        posix = Mock(wraps=os)
        posix.name = "posix"
        posix.chmod = Mock()
        for module in (config, db, lock):
            monkeypatch.setattr(module, "os", posix)
        monkeypatch.setitem(sys.modules, "fcntl", Mock(LOCK_EX=2, LOCK_NB=4))
    with SyncLock(cfg.lock_path):
        with db.open_rw(cfg.db_path) as conn:
            db.init_schema(conn, cfg)
        config.write_identity(cfg)
    if os.name == "posix":
        assert folder.stat().st_mode & 0o777 == 0o700
        for path in (cfg.db_path, tmp_path / "config.toml"):
            assert path.stat().st_mode & 0o777 == 0o600
    else:
        calls = posix.chmod.call_args_list
        assert calls[:2] == [call(folder, 0o700), call(cfg.db_path, 0o600)]
        path, mode = calls[2].args
        assert Path(path).match(".config-*.tmp") and mode == 0o600


def test_readonly_and_wal(tmp_path):
    cfg = Config(tmp_path)
    cfg.db_path.parent.mkdir()
    with db.open_rw(cfg.db_path) as conn:
        db.init_schema(conn, cfg)
    with db.open_ro(cfg.db_path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM messages")


def test_lock_contention_and_release(tmp_path):
    path = tmp_path / "test.lock"
    with SyncLock(path):
        with pytest.raises(SyncLockError):
            with SyncLock(path):
                pytest.fail("second writer")
    with SyncLock(path):
        assert path.exists()


def test_config_priority(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('port=1234\nself_name="demo"\n', encoding="utf-8")
    monkeypatch.setenv("DDB_ROOT", str(tmp_path))
    monkeypatch.setenv("DDB_PORT", "4321")
    monkeypatch.setenv("DDB_SELF_SENDER_IDS", "a,b")
    assert load_config().port == 4321
    assert load_config().self_sender_ids == ("a", "b")
    assert load_config(port=2345).port == 2345
    assert load_config().self_name == "demo"
    with pytest.raises(ValueError):
        load_config(host="0.0.0.0")


def test_recompute_dual_ids_contacts_counts_and_direct_peers(legacy):
    with db.open_rw(legacy.db_path) as conn:
        db.ensure_schema(conn)
        for mid, raw in [
            ("old", {"senderId": "earlier"}),
            ("other", {"senderId": "u2", "senderOpenDingTalkId": "open-other"}),
            ("mine", {"sender": {"userId": "u1", "openDingTalkId": "open-me"}}),
        ]:
            db.ingest(conn, raw, cid="both", mid=mid, tm="2025-01-01", kind="direct")
        db.ingest(conn, {"senderId": "open-me"}, cid="only", mid="m", tm="2025-01-01", kind="direct")
        db.remember(conn, "group", kind="group", peer_id="open-me")
        db.recompute_self_flags(conn, ["open-me"])
        assert dict(conn.execute("SELECT cid,peer_id FROM conversations")) == {
            "c": "", "both": "open-other", "only": "", "group": "open-me"}
        assert conn.execute("SELECT my_message_count FROM conversations WHERE cid='both'").fetchone()[0] == 1
        assert conn.execute("SELECT is_self FROM contacts WHERE sender_id='u1'").fetchone()[0] == 1
        db.recompute_self_flags(conn, ["open-other"])
        assert dict(conn.execute("SELECT mid,is_self FROM messages WHERE cid='both'")) == {
            "old": 0, "other": 1, "mine": 0}
        assert dict(conn.execute("SELECT sender_id,is_self FROM contacts WHERE sender_id IN ('u1','u2')")) == {
            "u1": 0, "u2": 1}
        db.recompute_self_flags(conn, [])
        for table, column in (("messages", "is_self"), ("contacts", "is_self"),
                              ("conversations", "my_message_count")):
            assert conn.execute(f"SELECT sum({column}) FROM {table}").fetchone()[0] == 0


def test_upgrade_checks_binding_and_sync_lock_before_writing(legacy):
    with SyncLock(legacy.lock_path):
        with pytest.raises(ValueError, match="配置与归档绑定身份不一致"):
            db.upgrade_if_needed(legacy.db_path, "demo:other")
        with pytest.raises(SyncLockError):
            db.upgrade_if_needed(legacy.db_path, legacy.bound_profile)
        with db.open_ro(legacy.db_path) as conn:
            assert db.needs_upgrade(conn)
            assert conn.execute("SELECT count(message_id) FROM attachments").fetchone()[0] == 2
    db.upgrade_if_needed(legacy.db_path)
    with SyncLock(legacy.lock_path):
        db.upgrade_if_needed(legacy.db_path, legacy.bound_profile)
        with pytest.raises(ValueError, match="配置与归档绑定身份不一致"):
            db.upgrade_if_needed(legacy.db_path, "demo:other")


def test_upgrade_idempotent_retains_metadata_and_fts(legacy):
    with db.open_rw(legacy.db_path) as conn:
        raw = conn.execute("SELECT id,raw_json FROM messages ORDER BY id").fetchall()
        for _ in range(2):
            db.ensure_schema(conn)
            assert not db.needs_upgrade(conn)
            assert conn.execute("SELECT id,raw_json FROM messages ORDER BY id").fetchall() == raw
            assert [tuple(row) for row in conn.execute("""SELECT cid,mid,resource_type,resource_id,file_name,
                media_kind,status FROM attachments ORDER BY resource_id""")] == [
                ("c", "m", "mediaId", "a", "sample.png", "image", "pending"),
                ("c", "m", "fileId", "b", "sample.txt", "file", "pending")]
            assert [tuple(row) for row in conn.execute("""SELECT has_media,has_quote,has_forward,has_reactions
                FROM messages ORDER BY id""")] == [(1, 1, 1, 1), (0, 0, 0, 0)]
            assert tuple(conn.execute("""SELECT message_count,date_count,my_message_count,last_preview,
                first_time,last_time FROM conversations""").fetchone()) == (
                2, 2, 0, "最新", "2015-01-01 00:00:00", "2015-01-02 00:00:00")
            assert db.search_messages(conn, "测试")[0]["id"] == 12
            assert db.get_stats(conn)["cross_scan"] == 1429286400
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_upgrade_rolls_back_unmatched_attachment(legacy):
    with db.open_rw(legacy.db_path) as conn:
        conn.execute("INSERT INTO attachments VALUES (NULL,'fileId','orphan','test.bin','file')")
        with pytest.raises(ValueError, match="无法关联"):
            db.ensure_schema(conn)
        assert db.needs_upgrade(conn)
        assert conn.execute("SELECT count(message_id),count(*) FROM attachments").fetchone()[:] == (2, 3)
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='old_attachments'").fetchone()
