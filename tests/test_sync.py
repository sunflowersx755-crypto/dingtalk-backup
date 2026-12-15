import json
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from dingtalk_backup import cli, db, sync
from dingtalk_backup.config import Config, load_config
from dingtalk_backup.dws_client import DWSClient, DwsError, Message, Page
from dingtalk_backup.normalizer import parse_time

STOP = "2015-04-20"
AUTH = dict(authenticated=True, corp_id="demo-corp", user_id="demo-user", user_name="测试用户")
BOUND = "demo-corp:demo-user"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("real process"))
    monkeypatch.setattr("time.sleep", lambda *_: None)


@pytest.fixture
def archive(tmp_path):
    client = Mock()
    client.get_auth_status.return_value = AUTH
    client.fetch_list_all.return_value = Page([], True)
    client.fetch_recent_conversations.return_value = ([], True)
    client.fetch_conversation_list.return_value = ([], True)
    client.fetch_unread_chats.return_value = ([], True)
    client.fetch_chat_messages.return_value = Page([], True)
    return sync.run_init(Config(tmp_path), client=client), client


def test_binding_and_refuse_rebind(archive):
    cfg, client = archive
    client.get_auth_status.assert_called_once_with(None)
    assert cfg.bound_profile == BOUND
    assert cfg.self_name == AUTH["user_name"]
    assert cfg.self_sender_ids == ("demo-user",)
    sync.run_init(cfg, client=client, profile="demo", self_sender_ids=("extra", "demo-user"), self_name='"\n示例')
    assert load_config(cfg.root).self_sender_ids == ("demo-user", "extra")
    assert load_config(cfg.root).self_name == '"\n示例'
    previous = (cfg.root / "config.toml").read_bytes()
    client.get_auth_status.return_value = AUTH | {"user_id": "other"}
    with pytest.raises(ValueError, match="拒绝"):
        sync.run_init(Config(cfg.root), client=client)
    assert previous == (cfg.root / "config.toml").read_bytes()
    with db.open_ro(cfg.db_path) as conn:
        assert db.get_meta(conn, "bound_profile") == BOUND


def test_requires_login(tmp_path):
    client = Mock()
    client.get_auth_status.return_value = dict(authenticated=False)
    with pytest.raises(ValueError, match="dws auth login"):
        sync.run_init(Config(tmp_path), client=client)
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("kwargs", [{}, {"days": 0}, {"days": True}, {"days": -1}, {"days": 7, "full": True},
                                     {"since": STOP, "full": True}, {"since": "bad"}, {"since": STOP}])
def test_range_validation(archive, kwargs):
    cfg, client = archive
    with pytest.raises(ValueError):
        sync.run_sync(cfg, client=client, end=STOP, **kwargs)
    client.fetch_list_all.assert_not_called()


def test_future_end_rejected_before_sync(archive):
    cfg, client = archive
    with pytest.raises(ValueError, match="结束时间不能晚于当前时间"):
        sync.run_sync(cfg, days=1, end="2099-01-01", client=client)
    client.verify_profile.assert_not_called()
    client.fetch_list_all.assert_not_called()


def test_dual_track_history_forward_and_increment(archive):
    cfg, client = archive
    raw = dict(messageId="m", text="早期", time="2015-01-02")
    client.fetch_list_all.side_effect = lambda a, b, cursor: Page(
        [Message(raw, "cross")] if a.startswith("2015-01-01") else [], True)
    client.fetch_recent_conversations.return_value = ([{"conversationId": "recent"}], True)
    client.fetch_conversation_list.return_value = ([("list", "目录"), ("cross", "跨会话")], True)
    client.fetch_unread_chats.return_value = ([("unread", "")], True)

    def detail(cid, start, end, **options):
        if start.startswith("2015-01-01"):
            return Page([Message(raw | dict(quotedMessage={"text": "详情"}, resources=[{"fileId": "f"}]), cid)], True)
        return Page([], True)

    client.fetch_chat_messages.side_effect = detail
    lines = []
    trial = sync.run_sync(cfg, days=7, end=STOP, client=client, progress=lines.append)
    assert lines and trial["conversations"] == 4 and trial["messages"] == 0
    assert trial["cross_floor"] == parse_time("2015-04-13").timestamp()
    result = sync.run_sync(cfg, full=True, end="2015-04-21", client=client)
    assert result["messages"] == result["attachments"] == 4
    assert result["cross_floor"] == sync.HISTORY_START.timestamp()
    assert result["cross_scan"] == parse_time("2015-04-21").timestamp()
    assert client.fetch_list_all.call_args.args[0] == "2015-04-19 23:55:00"
    with db.open_ro(cfg.db_path) as conn:
        assert len(db.search_messages(conn, "详情")) == 4
        for cid in ("cross", "recent", "list", "unread"):
            assert sync._watermark(conn, "conv:" + cid) == result["cross_scan"]
            assert sync._watermark(conn, "conv_floor:" + cid) == result["cross_floor"]
    sync.run_sync(cfg, end="2015-04-22", client=client)
    assert client.fetch_list_all.call_args.args[0] == "2015-04-20 23:55:00"
    client.verify_profile.assert_called_with(BOUND)


def test_failed_slice_resume(archive):
    cfg, client = archive
    client.fetch_list_all.side_effect = [Page([], True), DwsError("timeout")]
    with pytest.raises(DwsError):
        sync.run_sync(cfg, full=True, end=STOP, client=client)
    with db.open_ro(cfg.db_path) as conn:
        assert sync._watermark(conn, "cross_floor") == parse_time(STOP).timestamp() - sync.WINDOW
        assert db.get_stats(conn)["last_run"]["complete"] == 0
    client.fetch_list_all.side_effect = None
    stats = sync.run_sync(cfg, full=True, end=STOP, client=client)
    assert client.fetch_list_all.call_count == 3
    assert stats["sync_gaps"] == 0


@pytest.mark.parametrize("kwargs", [
    dict(since="2015-03-01", end="2015-04-01"), dict(end="2015-04-01"),
    dict(full=True, end="2015-04-01"), dict(days=1, end="2015-04-22"),
])
def test_disjoint_range_rejected_before_fetch(archive, kwargs):
    cfg, client = archive
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    client.reset_mock()
    with pytest.raises(ValueError, match="不连续.*ddb sync"):
        sync.run_sync(cfg, client=client, **kwargs)
    assert not client.mock_calls


def test_explicit_range_stays_within_both_edges(archive):
    cfg, client = archive
    client.fetch_conversation_list.return_value = ([("demo", "")], True)
    trial = sync.run_sync(cfg, days=7, end=STOP, client=client)
    result = sync.run_sync(cfg, since="2015-03-01", end="2015-04-13", client=client)
    assert result["cross_scan"] == trial["cross_scan"]
    assert result["cross_floor"] == parse_time("2015-03-01").timestamp()
    assert client.fetch_list_all.call_args.args == ("2015-03-01 00:00:00", "2015-04-13 00:00:00")
    client.reset_mock()
    sync.run_sync(cfg, since="2015-03-10", end="2015-04-01", client=client)
    client.fetch_list_all.assert_not_called()
    client.fetch_chat_messages.assert_not_called()
    sync.run_sync(cfg, since=STOP, end="2015-04-21", client=client)
    assert client.fetch_list_all.call_args.args == ("2015-04-20 00:00:00", "2015-04-21 00:00:00")
    for fetch in (client.fetch_chat_messages, client.fetch_recent_conversations):
        assert fetch.call_args.args[-2:] == ("2015-04-20T00:00:00+08:00", "2015-04-21T00:00:00+08:00")


def test_disjoint_conversation_does_not_jump_watermark(archive):
    cfg, client = archive
    client.fetch_conversation_list.return_value = ([("demo", "")], True)
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    sync.run_sync(cfg, end="2015-04-23", cross_only=True, client=client)
    client.reset_mock()
    with pytest.raises(ValueError, match="不连续.*ddb sync"):
        sync.run_sync(cfg, days=1, end="2015-04-23", client=client)
    client.fetch_chat_messages.assert_not_called()
    with db.open_ro(cfg.db_path) as conn:
        assert sync._watermark(conn, "conv:demo") == parse_time(STOP).timestamp()


def test_bisect_then_cursor(archive):
    cfg, client = archive
    client.fetch_list_all.side_effect = [Page([], False), Page([], False, "next", True),
                                        Page([], True), Page([], True)]
    result = sync.run_sync(cfg, since="2015-04-19T23:59:58+08:00", end=STOP, client=client, cross_only=True)
    assert result["cross_scan"] - result["cross_floor"] == 2
    calls = client.fetch_list_all.call_args_list
    assert calls[1].args[0].endswith("59:59")
    assert calls[2].kwargs["cursor"] == "next"
    client.fetch_recent_conversations.assert_not_called()


@pytest.mark.parametrize("cursors", [[""], ["dup", "dup"], ["a", "b", "c"]])
def test_cursor_guards_and_rollback(archive, monkeypatch, cursors):
    cfg, client = archive
    monkeypatch.setattr(sync, "MAX_PAGES", 3)
    m = Message(dict(messageId="m", time=STOP), "demo")
    client.fetch_list_all.side_effect = [Page([m], False, c, True) for c in cursors]
    with pytest.raises(DwsError, match="cursor"):
        sync.run_sync(cfg, since="2015-04-19 23:59:59", end=STOP, client=client)
    with db.open_ro(cfg.db_path) as conn:
        assert db.get_stats(conn)["messages"] == 0
        assert sync._watermark(conn, "cross_scan") is None


def test_gap_isolation_limit_and_resume(archive):
    cfg, client = archive
    client.fetch_conversation_list.return_value = ([(f"demo-{i}", "") for i in range(51)], True)
    client.fetch_chat_messages.side_effect = [DwsError("err")] + [Page([], True)] * 49
    result = sync.run_sync(cfg, days=7, client=client, end=STOP)
    assert client.fetch_chat_messages.call_count == 50
    assert result["sync_gaps"] == 1
    with db.open_ro(cfg.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM conversations WHERE sync_note='err'").fetchone()[0] == 1
    client.fetch_chat_messages.side_effect = None
    client.fetch_chat_messages.reset_mock()
    result = sync.run_sync(cfg, full=True, client=client, end=STOP)
    assert result["sync_gaps"] == 0
    assert len({call.args[0] for call in client.fetch_chat_messages.call_args_list}) == 51


def test_conversation_floor_survives_partial_failure(archive):
    cfg, client = archive
    client.fetch_unread_chats.return_value = ([("demo", "")], True)
    sync.run_sync(cfg, days=7, client=client, end=STOP)
    client.fetch_chat_messages.side_effect = [Page([], True), Page([], False)]
    assert sync.run_sync(cfg, full=True, client=client, end=STOP)["sync_gaps"] == 1
    client.fetch_chat_messages.side_effect = None
    client.fetch_chat_messages.reset_mock()
    sync.run_sync(cfg, full=True, client=client, end=STOP)
    client.fetch_chat_messages.assert_called_once()
    assert client.fetch_chat_messages.call_args.args[2].startswith("2015-01-13")


@pytest.mark.parametrize("track", ["cross", "conversation"])
def test_daily_increment_does_not_clear_history_gap(archive, track):
    cfg, client = archive
    client.fetch_conversation_list.return_value = ([("demo", "")], True)
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    if track == "cross":
        client.fetch_list_all.side_effect = DwsError("timeout")
        with pytest.raises(DwsError):
            sync.run_sync(cfg, full=True, end=STOP, client=client)
        client.fetch_list_all.side_effect = None
    else:
        client.fetch_chat_messages.side_effect = DwsError("timeout")
        sync.run_sync(cfg, full=True, end=STOP, client=client)
        client.fetch_chat_messages.side_effect = None
    assert sync.run_sync(cfg, end="2015-04-21", client=client)["sync_gaps"] == 1
    assert sync.run_sync(cfg, full=True, end="2015-04-21", client=client)["sync_gaps"] == 0


def test_legacy_gap_migrates_only_after_identity_check(archive):
    cfg, client = archive
    with db.open_rw(cfg.db_path) as conn:
        conn.execute("ALTER TABLE sync_gaps DROP COLUMN target_end")
        conn.execute("INSERT INTO sync_gaps VALUES ('cross','timeout',NULL,123)")
    client.verify_profile.side_effect = DwsError("profile_mismatch")
    with pytest.raises(DwsError, match="profile_mismatch"):
        sync.run_sync(cfg, days=7, end=STOP, client=client)
    with db.open_ro(cfg.db_path) as conn:
        assert tuple(conn.execute("SELECT * FROM sync_gaps").fetchone()) == ("cross", "timeout", None, 123)
    client.verify_profile.side_effect = None
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    with db.open_ro(cfg.db_path) as conn:
        assert tuple(conn.execute("SELECT * FROM sync_gaps").fetchone()) == ("cross", "timeout", None, 123, None)


@pytest.mark.parametrize("scope", ["cross", "conv:demo"])
def test_old_range_cannot_clear_increment_gap(archive, scope):
    cfg, client = archive
    client.fetch_unread_chats.return_value = ([("demo", "")], True)
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    fetch = client.fetch_list_all if scope == "cross" else client.fetch_chat_messages
    fetch.side_effect = DwsError("timeout")
    for kwargs in (dict(end="2015-04-22"), dict(since=STOP, end="2015-04-21")):
        if scope == "cross":
            with pytest.raises(DwsError):
                sync.run_sync(cfg, client=client, **kwargs)
        else:
            sync.run_sync(cfg, client=client, **kwargs)
    fetch.side_effect = None
    assert sync.run_sync(cfg, days=3, end=STOP, client=client)["sync_gaps"] == 1
    with db.open_ro(cfg.db_path) as conn:
        gap = conn.execute("SELECT scope,target_start,target_end FROM sync_gaps").fetchone()
        assert tuple(gap) == (scope, parse_time(STOP).timestamp() - sync.OVERLAP,
                              parse_time("2015-04-22").timestamp())
    assert sync.run_sync(cfg, end="2015-04-22", client=client)["sync_gaps"] == 0


def test_recent_gap_replays_failed_window_until_fully_covered(archive):
    cfg, client = archive
    client.fetch_recent_conversations.side_effect = [DwsError("timeout"), ([], False), ([], True), ([], True)]
    assert sync.run_sync(cfg, days=7, end=STOP, client=client)["sync_gaps"] == 1
    assert sync.run_sync(cfg, end="2015-05-01", client=client)["sync_gaps"] == 1
    assert sync.run_sync(cfg, days=2, end=STOP, client=client)["sync_gaps"] == 1
    assert sync.run_sync(cfg, end="2015-05-10", client=client)["sync_gaps"] == 0
    assert all(call.args[0] == "2015-04-13T00:00:00+08:00"
               for call in client.fetch_recent_conversations.call_args_list)


def test_active_and_gapped_conversations_precede_cold_directory(archive):
    cfg, client = archive
    with db.open_rw(cfg.db_path) as conn:
        for cid in ("cold", "cross", "recent", "unread", "gap"):
            db.remember(conn, cid)
        conn.execute("UPDATE conversations SET last_checked=1 WHERE cid!='cold'")
        conn.execute("INSERT INTO sync_gaps(scope,note) VALUES('conv:gap','timeout')")
    client.fetch_list_all.return_value = Page([Message(dict(messageId="m", time=STOP), "cross")], True)
    client.fetch_recent_conversations.return_value = ([{"conversationId": "recent"}], True)
    client.fetch_conversation_list.return_value = ([("cold", ""), ("new", "")], True)
    client.fetch_unread_chats.return_value = ([("unread", "")], True)
    sync.run_sync(cfg, days=7, end=STOP, reconcile_limit=5, client=client)
    assert [call.args[0] for call in client.fetch_chat_messages.call_args_list] == [
        "new", "cross", "gap", "recent", "unread"]


def proc(obj, code=0, err=None):
    return subprocess.CompletedProcess([], code, json.dumps(obj).encode(), json.dumps(err).encode())


def test_dws_auth_argv_and_mismatch(archive, monkeypatch):
    cfg, _ = archive
    run = Mock(return_value=proc(dict(success=True, data=AUTH)))
    monkeypatch.setattr(subprocess, "run", run)
    client = DWSClient(cfg)
    assert client.get_auth_status()["profile"] == BOUND
    assert run.call_args.args[0][1:] == ["auth", "status", "--format", "json"]
    with pytest.raises(DwsError):
        client.verify_profile("demo:wrong")
    assert run.call_args.args[0][-2:] == ["--profile", "demo:wrong"]


def test_windows_batch_guard(archive):
    client = DWSClient(archive[0])
    client.bin = "dws.cmd"
    with pytest.raises(DwsError, match="dws.exe"):
        client.get_auth_status("bad&profile")


@pytest.mark.skipif(os.name != "nt", reason="Windows npm shim")
def test_native_preferred(tmp_path):
    shim = tmp_path / "dws.cmd"
    shim.touch()
    native = tmp_path / "node_modules/dingtalk-workspace-cli/vendor/dws.exe"
    native.parent.mkdir(parents=True)
    native.touch()
    assert DWSClient(Config(tmp_path, dws_bin=str(shim))).bin == str(native)


def test_timeout_capped(archive, monkeypatch):
    run = Mock(return_value=proc({}, 1, {"error": {"reason": "upstream_execution_timeout"}}))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(DwsError, match="upstream_execution_timeout"):
        DWSClient(archive[0]).fetch_unread_chats()
    assert run.call_count == 3


def test_partial_results_and_direct_fallback(archive, monkeypatch):
    reaction = dict(partial=False, truncated=False, hasMore=False, paginationKnown=True,
                    stopReason="range_end", failedCount=1, failures=[{"stage": "reaction"}], messages=[])
    run = Mock(side_effect=[
        proc(dict(data={"succeeded": [{"conversations": [{"conversationId": "c"}]}]}), 7),
        proc(dict(conversations=[dict(openConversationId="c", name="demo")], outcome="partial_failure")),
        proc({}, 1), proc(reaction, 7), proc(reaction | {"failures": [{"stage": "messages"}]}, 7)])
    monkeypatch.setattr(subprocess, "run", run)
    client = DWSClient(archive[0])
    assert client.fetch_recent_conversations("a", "b") == ([{"conversationId": "c"}], False)
    assert client.fetch_conversation_list() == ([("c", "demo")], False)
    assert client.fetch_chat_messages("c", "a", "b", kind="direct", peer_id="peer").complete
    assert "--open-dingtalk-id" in run.call_args.args[0]
    assert not client.fetch_chat_messages("c", "a", "b").complete


@pytest.mark.parametrize("meta", [None, {"pagination": None}])
def test_recent_nullable_paging_is_incomplete(archive, monkeypatch, meta):
    payload = dict(ok=True, outcome="success", data=dict(complete=True, conversations=[]), meta=meta)
    monkeypatch.setattr(subprocess, "run", Mock(return_value=proc(payload)))
    assert DWSClient(archive[0]).fetch_recent_conversations("a", "b") == ([], False)


@pytest.mark.parametrize("payload", [{"error": {"code": "invalid_group"}, "messages": []},
                                     {"error": {}, "messages": [{}]}, {"messages": []}])
def test_direct_group_failure_retries_peer(archive, monkeypatch, payload):
    success = dict(messages=[], partial=False, truncated=False, hasMore=False, failedCount=0, complete=True)
    run = Mock(side_effect=[proc(payload, 1), proc(success)])
    monkeypatch.setattr(subprocess, "run", run)
    assert DWSClient(archive[0]).fetch_chat_messages("c", "a", "b", kind="direct", peer_id="peer").complete
    assert [call.args[0][3:5] for call in run.call_args_list] == [["--group", "c"], ["--open-dingtalk-id", "peer"]]


def test_nonzero_with_nonempty_rows_still_partial(archive, monkeypatch):
    run = Mock(return_value=proc({"conversations": [{"conversationId": "c"}]}, 1))
    monkeypatch.setattr(subprocess, "run", run)
    assert DWSClient(archive[0]).fetch_conversation_list() == ([("c", "")], False)


def test_list_all_requires_exhaustion(archive, monkeypatch):
    payload = dict(success=True, paging=dict(sourceExhausted=True, truncated=False, hasMore=False),
                   result=dict(hasMore=False, conversationMessagesList=[
                       dict(openConversationId="c", singleChat=True, messages=[{"messageId": "m"}])]))
    run = Mock(side_effect=[proc(payload), proc(payload | {"paging": {}}), proc(payload, 7)])
    monkeypatch.setattr(subprocess, "run", run)
    client = DWSClient(archive[0])
    page = client.fetch_list_all("a", "b")
    assert page.complete and page.messages[0].kind == "direct"
    assert not client.fetch_list_all("a", "b").complete
    with pytest.raises(DwsError, match="partial_failure"):
        client.fetch_list_all("a", "b")


def test_cli_roundtrip(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DDB_ROOT", str(tmp_path))
    auth = proc(dict(success=True, data=AUTH))
    payload = dict(success=True, paging=dict(sourceExhausted=True, truncated=False, hasMore=False),
                   result=dict(hasMore=False, conversationMessagesList=[
                       dict(openConversationId="demo", messages=[dict(messageId="m", time=STOP, text="示例")])]))
    run = Mock(side_effect=[auth, auth, proc(payload)])
    monkeypatch.setattr(subprocess, "run", run)

    def command(*args):
        monkeypatch.setattr(sys, "argv", ["ddb", *args])
        assert cli.main() == 0
        return capsys.readouterr()

    command("init")
    report = command("sync", "--days", "7", "--end", STOP, "--cross-only")
    assert "跨会话" in report.err and not report.out
    assert "示例" in command("search", "示例").out
    assert json.loads(command("stats").out)["messages"] == 1
    assert run.call_count == 3
