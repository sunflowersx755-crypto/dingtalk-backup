"""HTTP contract against an isolated archive. No live accounts, network or historical files."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from dingtalk_backup import db, media
from dingtalk_backup.config import Config
from dingtalk_backup.dws_client import DwsError
from dingtalk_backup.lock import SyncLock
from dingtalk_backup.web.app import create_app

BASE = "http://127.0.0.1:8765"
CID = "chat/+/=="
MID = "mid/+=/"
NOISY = "group/+=="
PNG = b"\x89PNG\r\n\x1a\nsample"


@pytest.fixture
def config(tmp_path):
    cfg = Config(root=tmp_path, bound_profile="corp:user", self_sender_ids=("me",))
    cfg.data_dir.mkdir()
    with db.open_rw(cfg.db_path) as conn:
        db.init_schema(conn, cfg)
        for i in range(175):
            raw = {"senderId": "me" if i % 2 else "peer", "sender": "用户甲" if i % 2 else "用户乙",
                   "text": f"消息 {i}", "singleChat": True}
            if i == 84:
                raw.update(text="😀退货 SKU_12", quotedMessage={"sender": "甲", "messageId": "m0",
                           "time": "09:00", "text": "引用报价"}, forwarded=[{"text": "转发库存"}],
                           reactions={"details": [{"emoji": "OK", "replyUsers": ["甲"]}]},
                           resources=[{"resourceIdType": "mediaId", "resourceId": "resource",
                                       "resourceType": "image", "fileName": "运单.png"}])
            if i == 85:
                raw["text"] = "退 - 货 SKU_120"
            db.ingest(conn, raw, cid=CID, mid=MID if i == 84 else f"m{i}", title="Work 同事",
                      tm="2026-12-02 09:00:00" if i == 174 else "2026-12-01 09:00:00")
        db.ingest(conn, {"text": "退货", "singleChat": False}, cid=NOISY, mid=MID, title="群",
                  tm="2026-12-03 00:00:00")
        db.refresh_conversations(conn, [CID, NOISY])
        conn.execute("UPDATE conversations SET is_noisy=1,sync_note='缺页' WHERE cid=?", (NOISY,))
    return cfg


@pytest.fixture
def client(config):
    with TestClient(create_app(config), base_url=BASE) as http:
        yield http


def auth(client):
    token = re.search(r'<meta name="ddb-token" content="([^"]+)">', client.get("/").text)[1]
    return {"Origin": BASE, "X-DDB-Token": token}


def get(client, path, **params):
    response = client.get("/api/" + path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def messages(client, **params):
    return get(client, "messages", cid=CID, **params)


def test_frontend_and_boundaries(client, config):
    home = client.get("/")
    assert home.status_code == 200
    assert home.headers["cache-control"] == "no-store"
    assert home.headers["x-frame-options"] == "DENY"
    assert home.headers["referrer-policy"] == "same-origin"
    assert home.headers["x-content-type-options"] == "nosniff"
    assert set(home.headers["content-security-policy"].split("; ")) == {
        "default-src 'self'", "img-src 'self' data:", "style-src 'self' 'unsafe-inline'",
        "script-src 'self'", "object-src 'none'", "base-uri 'none'",
    }
    assert "__DDB_TOKEN__" not in home.text
    js = client.get("/static/app.js")
    assert js.status_code == 200 and "textContent" in js.text
    assert 'createElementNS("http://www.w3.org/2000/svg"' in js.text
    assets = re.findall(r'(?:src|href)="([^"]+)"', home.text)
    assert assets == ["/static/theme.js", "/static/styles.css", "/static/app.js"]
    assert not re.search(r"<script\b(?![^>]*\bsrc=)", home.text, re.I)
    for asset in assets:
        response = client.get(asset)
        assert response.status_code == 200
        if asset.endswith(".js"):
            for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write(", "createContextualFragment"):
                assert sink not in response.text
        else:
            assert "text/css" in response.headers["content-type"]
            assert not re.search(r"@import|url\(\s*['\"]?(?:https?:)?//", response.text, re.I)
    with TestClient(create_app(config), base_url=BASE) as other:
        assert auth(client) != auth(other)
    assert client.post("/api/sync/trigger", headers=auth(client)).status_code == 405
    assert client.get("/api/health", headers={"Host": "[::1]:8765"}).json() == {
        "ok": True, "status": "ok", "service": "dingtalk_backup", "pid": os.getpid(), "archive_id": config.archive_id,
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
@pytest.mark.parametrize("filename", ["app.js", "theme.js"])
def test_reader_javascript_syntax(filename):
    script = Path(__file__).resolve().parents[1] / "src/dingtalk_backup/web/static" / filename
    parsed = subprocess.run(["node", "--check", str(script)], capture_output=True, text=True)
    assert parsed.returncode == 0, parsed.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_reader_linked_handles_urls_mentions_and_emails():
    script = Path(__file__).resolve().parents[1] / "src/dingtalk_backup/web/static/app.js"
    source = script.read_text(encoding="utf-8").split("function linked(", 1)[1].split("function copyButton(", 1)[0]
    check = """
const assert = require("node:assert/strict");
const document = {
  createDocumentFragment: () => ({nodes: [], append(node) { this.nodes.push(node); }}),
  createTextNode: text => text,
};
const el = (tag, text, className) => ({tag, text, className});
""" + "function linked(" + source + """
for (const [start, href, tail] of [
  ["\uFF08", "https://example.com/a", "\uFF09\u3002"],
  ["(", "https://example.com/a(b)", ")."],
  ["", "https://example.com/a", "]}\u300B\u201D\u2019!?"],
]) {
  const nodes = linked(start + href + tail).nodes;
  const link = nodes[1];
  assert.equal(link.href, href);
  assert.equal(link.text, href);
  assert.equal(nodes[0], start);
  assert.equal(nodes.slice(2).join(""), tail);
}
for (const email of ["sales-team@example.com", "foo+bar@example.org", "support@example.net", "@example.com"]) {
  assert.deepEqual(linked(email).nodes, [email]);
}
for (const [prefix, raw, text, className] of [
  ["方案2", "@测试", "@测试", "mention"],
  ["请", "@示例(示例)", "@示例", "mention"],
  ["", "@所有人", "@所有人", "mention everyone"],
]) {
  assert.deepEqual(linked(prefix + raw).nodes, [prefix, {tag: "span", text, className, title: raw}, ""]);
}
"""
    checked = subprocess.run(["node", "-"], input=check, encoding="utf-8", capture_output=True)
    assert checked.returncode == 0, checked.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_reader_tall_message_positioning():
    script = Path(__file__).resolve().parents[1] / "src/dingtalk_backup/web/static/app.js"
    source = script.read_text(encoding="utf-8").split("function centeredTop(", 1)[1].split("function focusMessage(", 1)[0]
    check = "function centeredTop(" + source + r"""
const assert = require("node:assert/strict");
const stream = {scrollTop: 120, clientHeight: 500, getBoundingClientRect: () => ({top: 20})};
const message = height => ({getBoundingClientRect: () => ({top: 220, height})});
assert.equal(centeredTop(message(550)), 276);
assert.equal(centeredTop(message(100)), 120);
"""
    checked = subprocess.run(["node", "-"], input=check, encoding="utf-8", capture_output=True)
    assert checked.returncode == 0, checked.stderr


def test_nested_message_text_cleanup(client, config):
    url = "https://example.test/item?id=15"
    noisy = f"[图片消息](mediaId=@lQLP123)\n资源 mediaId：@lQLP123\n{url}\n注意：如需下载使用dws chat message download-media命令下载"
    text = f"[图片]\n{url}"
    with db.open_rw(config.db_path) as conn:
        db.ingest(conn, {"text": "请复核", "quotedMessage": {"sender": "甲", "mid": "m0", "text": noisy},
                         "forwardMessages": {"messages": [{"sender": "乙", "content": [{"text": noisy}]}]}},
                  cid=CID, mid="rich-media", title="Work 同事", tm="2026-12-02 12:00:00")
    item, = messages(client, around_mid="rich-media", limit=1)["items"]
    assert item["quote"] == {"sender": "甲", "tm": "", "mid": "m0", "text": text}
    assert item["forwards"] == [{"sender": "乙", "tm": "", "text": text}]


@pytest.mark.parametrize("host", ["evil.example.com","localhost:0","127.0.0.1:99999","0.0.0.0","127.0.0.1.evil","localhost:-1",
                                  "127.0.0.1:abc","::1","user@localhost","localhost,127.0.0.1"])
def test_host_rejected(client, host):
    assert client.get("/api/health", headers={"Host":host}).status_code == 421


@pytest.mark.parametrize("mutation", ["no-token", "wrong-token", "no-origin", "external", "port", "path", "scheme"])
def test_all_writes_require_same_origin_token(client, mutation, monkeypatch):
    def unexpected_dws_client(*args, **kwargs):
        raise AssertionError("鉴权拦截前不应创建 DWSClient")

    monkeypatch.setattr(media, "DWSClient", unexpected_dws_client)
    headers = auth(client)
    if mutation == "no-token":
        del headers["X-DDB-Token"]
    elif mutation == "wrong-token":
        headers["X-DDB-Token"] += "wrong"
    elif mutation == "no-origin":
        del headers["Origin"]
    else:
        headers["Origin"] = {"external":"https://evil.example", "port":"http://127.0.0.1:8766",
                             "path":BASE+"/", "scheme":BASE.replace("http:", "https:")}[mutation]
    for path, verb in [("conversation","PATCH"),("attachments/1/fetch","POST")]:
        assert client.request(verb,"/api/"+path,headers=headers,json={"cid":CID}).status_code == 403


def test_forbidden_methods_and_static_boundaries(client):
    for method in ("DELETE", "PUT", "TRACE", "POST", "OPTIONS", "PATCH"):
        response = client.request(method, "/api/status", headers=auth(client))
        assert response.status_code == 405 and response.headers["allow"] == "GET, HEAD"
    for path in ("/", "/static/styles.css", "/api/health"):
        assert client.head(path, headers={"Host": "localhost"}).status_code == 200
    assert client.get("/docs").status_code == 404
    assert client.get("/static/%2e%2e/app.py").status_code == 404
    assert client.get("/", headers={"host": "evil.test"}).headers["cache-control"] == "no-store"


def test_conversations_days_patch_and_ids(client):
    assert [c["cid"] for c in get(client,"conversations",kind="direct",q="wOrK")] == [CID]
    assert [c["cid"] for c in get(client,"conversations",include_noisy=0)] == [CID]
    headers = auth(client)
    def patch(**fields):
        return client.patch("/api/conversation",headers=headers,json={"cid":CID,**fields})
    assert patch(alias="ABC",is_pinned=1,is_noisy=True).json()["display_title"] == "ABC"
    assert [c["cid"] for c in get(client,"conversations",pinned_only=1,q="abc")] == [CID]
    assert get(client,"conversations")[0]["cid"] == CID
    assert patch(alias="").json()["display_title"] == "Work 同事"
    assert patch(is_noisy=None).json()["is_noisy"] == 1
    assert patch(cid="missing").status_code == 404
    assert get(client,"conversation/days",cid=CID)["days"] == [
        {"day":"2026-12-02","count":1},{"day":"2026-12-01","count":174}]
    for path in ("messages","conversation/days"):
        assert client.get("/api/"+path,params={"cid":"missing"}).status_code == 404
    for day, mid in [("2026-12-01","m0"),("2026-12-02","m174"),("2030-01-01","m174")]:
        page = messages(client,around_day=day)
        assert page["anchor_mid"] == mid
        assert any(m["id"] == page["anchor_id"] for m in page["items"])


def test_same_millisecond_full_traversal_and_anchor(client):
    expected = list(range(1,176))
    for start in ({}, {"around_mid":MID}):
        page = messages(client,**start)
        rows = page["items"]
        assert len(rows) == 80
        older, newer = page["has_older"], page["has_newer"]
        if start:
            assert rows[40]["mid"] == MID and rows[40]["id"] == page["anchor_id"]
        while older:
            page = messages(client,before_ts_ms=rows[0]["ts_ms"],before_id=rows[0]["id"])
            assert page["items"]
            rows = page["items"] + rows
            older = page["has_older"]
        while newer:
            page = messages(client,after_ts_ms=rows[-1]["ts_ms"],after_id=rows[-1]["id"])
            assert page["items"]
            rows.extend(page["items"])
            newer = page["has_newer"]
        assert [m["id"] for m in rows] == expected
    page = messages(client,around_mid=MID,only_self=1,limit=1)
    anchor, = page["items"]
    assert page["filter_bypassed"] and anchor["mid"] == MID
    assert anchor["quote"] == {"sender":"甲","tm":"09:00","mid":"m0","text":"引用报价"}
    assert anchor["forwards"] == [{"sender":"","tm":"","text":"转发库存"}]
    assert anchor["reactions"] == [{"emoji":"OK","count":1,"users":["甲"]}]
    assert anchor["attachments"][0]["file_name"] == "运单.png"
    assert messages(client,has_media=1)["items"] == [anchor]
    assert all(m["is_self"] for m in messages(client,only_self=1)["items"])


@pytest.mark.parametrize("params", [{"before_ts_ms":1},{"after_id":1},{"around_mid":MID,"around_day":"2026-01-01"},
                                    {"before_ts_ms":1,"before_id":1,"after_id":2,"after_ts_ms":2},
                                    {"around_day":"2026-02-30"},{"limit":0},{"limit":201}])
def test_invalid_page(client, params):
    assert client.get("/api/messages",params={"cid":CID,**params}).status_code == 422


def test_search_and_contacts(client, config):
    hits = get(client,"search",q="退货")["items"]
    assert [m["mid"] for m in hits] == ["m85",MID]
    h = hits[-1]["highlight"]
    assert h["location"] == "body"
    assert [hits[-1]["clean_text"][a:b] for a,b in h["matches"]] == ["退货"]
    assert get(client,"search",q="退货",exact=1)["items"] == hits[-1:]
    assert len(get(client,"search",q="退货",exclude_noisy=0)["items"]) == 3
    assert get(client,"search",q="sku_12",only_self=1,sender_id="me")["items"][0]["mid"] == "m85"
    assert get(client,"search",q="sku_12",start_day="2026-12-02")["items"] == []
    assert get(client,"search",q="退货",exact=1,exclude_noisy=0,limit=1)["has_more"]
    assert get(client,"search",q="退货",exact=1,exclude_noisy=0,offset=1)["items"] == hits[-1:]
    for q, loc in [("报价","quote"),("库存","forward"),("运单","file")]:
        result, = get(client,"search",q=q,exact=1,cid=CID,has_media=1)["items"]
        assert result["highlight"]["location"] == loc
    assert get(client,"search",q='""" --- AND OR') == {"items":[],"total_returned":0,"has_more":False}
    assert get(client,"contacts",q="用户甲") == [{"sender_id":"me","display_name":"用户甲","is_self":1}]
    with db.open_rw(config.db_path) as conn:
        conn.execute("DELETE FROM contacts")
    assert get(client,"contacts",q="用户甲") == [{"sender_id":"me","display_name":"用户甲","is_self":1}]


def test_exact_search_requires_contiguous_phrase(client, config):
    with db.open_rw(config.db_path) as conn:
        for mid, raw in [
            ("phrase", {"text": "Prefix ALPHA beta suffix"}),
            ("separated", {"text": "alpha xxx beta"}),
            ("split_fields", {"text": "alpha", "quotedMessage": {"text": "beta"}}),
        ]:
            db.ingest(conn, raw, cid=CID, mid=mid, title="Work 同事", tm="2026-12-02 10:00:00")
    hits = get(client, "search", q=" alpha beta ", exact=1)["items"]
    assert [hit["mid"] for hit in hits] == ["phrase"]


@pytest.mark.parametrize(("payload","inline"), [(PNG,True),(b"<svg/>",False),(b"<html>test",False),
                                               (b"%PDF-1.4",False),(b"unknown",False)])
def test_file_rechecks_magic_and_forced_download(client, config, payload, inline):
    digest = hashlib.sha256(payload).hexdigest()
    path = config.data_dir / "media" / digest[:2] / digest
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    with db.open_rw(config.db_path) as conn:
        conn.execute("""UPDATE attachments SET status='downloaded',local_path=?,detected_mime='image/png',
                     file_name='伪装.png'""", (f"{digest[:2]}/{digest}",))
    for download in (0,1):
        r = client.get("/api/attachments/1/file",params={"download":download})
        assert r.content == payload
        assert r.headers["x-content-type-options"] == "nosniff"
        if inline and not download:
            assert r.headers["content-type"] == "image/png" and r.headers["content-disposition"] == "inline"
            assert r.headers["content-security-policy"] == "default-src 'none'; img-src 'self'"
        else:
            assert r.headers["content-type"] == "application/octet-stream"
            assert r.headers["content-disposition"].startswith("attachment; filename*=UTF-8''%")
            assert r.headers["content-security-policy"] == "sandbox"
    (config.data_dir / "outside").write_bytes(b"harmless temporary file")
    with db.open_rw(config.db_path) as conn:
        conn.execute("UPDATE attachments SET local_path='../outside'")
    assert client.get("/api/attachments/1/file").status_code == 404


def test_lazy_fetch_and_auth_errors(client, config, monkeypatch):
    assert client.get("/api/attachments/1/file").status_code == 404
    headers = auth(client)
    assert client.post("/api/attachments/999/fetch",headers=headers).status_code == 404
    class FakeClient:
        def __init__(self, cfg):
            assert cfg.bound_profile == "corp:user"
        def verify_profile(self, profile):
            assert profile == "corp:user"
        def call(self, args):
            assert args[:2] == ["chat","+messages-resource-download"]
            assert args[args.index("--message-id")+1] == MID
            (config.root / args[-1] / "fake").write_bytes(PNG)
            return {}
    monkeypatch.setattr(media,"DWSClient",FakeClient)
    r = client.post("/api/attachments/1/fetch",headers=headers)
    assert r.json()["status"] == "downloaded" and r.json()["can_inline"]
    assert client.get("/api/attachments/1/file").content == PNG
    def reject(*args):
        raise DwsError("profile_unauthenticated")
    monkeypatch.setattr(FakeClient,"verify_profile",reject)
    r = client.post("/api/attachments/1/fetch",headers=headers)
    assert r.status_code == 502 and "profile_unauthenticated" in r.json()["detail"]
    with db.open_rw(config.db_path) as conn:
        conn.execute("UPDATE meta SET value='' WHERE key='bound_profile'")
    r = client.post("/api/attachments/1/fetch",headers=headers)
    assert r.status_code == 400 and "绑定" in r.json()["detail"]


def test_status_dimensions(client, config):
    with db.open_rw(config.db_path) as conn:
        conn.execute("UPDATE conversations SET last_checked=4321000000 WHERE cid=?",(CID,))
        conn.execute("INSERT INTO sync_watermarks VALUES('cross_scan',123), ('conv_scan',234), ('cross_floor',100)")
        for i in range(24):
            run = conn.execute("INSERT INTO sync_runs DEFAULT VALUES").lastrowid
            conn.execute("INSERT INTO sync_gaps VALUES(?,'gap',?,1,2)",(str(i),run))
    status = get(client,"status")
    assert set(status) == {"archive","watermarks","reconciliation","media","gaps_and_runs"}
    assert status["archive"]["message_count"] == 176 and status["archive"]["my_message_count"] == 87
    assert status["archive"]["direct_count"] == status["archive"]["group_count"] == 1
    assert status["reconciliation"]["notes"][0]["cid"] == NOISY
    assert status["reconciliation"]["checked"] == 1 and status["reconciliation"]["total"] == 2
    assert status["watermarks"]["cross_scan"]["ts_ms"] == 123000
    assert status["watermarks"]["recent_scan"] is None
    assert status["watermarks"]["cross_floor"]["ts_ms"] == 100000
    assert status["watermarks"]["conv_scan"]["ts_ms"] == 234000
    assert status["reconciliation"]["oldest_checked_ts_ms"] == 4321
    assert status["media"]["counts"]["pending"] == 1 and status["media"]["downloaded_bytes"] == 0
    g = status["gaps_and_runs"]
    assert g["unresolved_count"] == 24 and len(g["gaps"]) == 20 and len(g["runs"]) == 10

def test_search_substring_and_sanitized_response(client):
    result = get(client, "search", q="KU_1", exact=True, end_day="2026-12-01")
    assert [hit["mid"] for hit in result["items"]] == ["m85", MID]
    assert result["items"][0]["highlight"]["matches"] == [[7, 11]]
    assert get(client, "search", q="😀", exact=True)["items"][0]["mid"] == MID
    assert get(client, "search", q="退货", end_day="2026-11-30")["items"] == []
    assert get(client, "search", q="用户乙", limit=1)["items"][0]["highlight"]["location"] == "sender"
    item = messages(client, around_mid=MID, limit=1)["items"][0]
    assert "raw_json" not in item and "resource_id" not in item["attachments"][0]


def test_reader_rejects_mismatch_before_migration_and_patch(legacy):
    wrong = Config(legacy.root, bound_profile="demo:other")
    with TestClient(create_app(wrong), base_url=BASE) as http:
        assert http.get("/api/conversations").status_code == 403
        assert http.patch("/api/conversation", headers=auth(http),
                          json={"cid": "c", "alias": "blocked"}).status_code == 403
    with db.open_ro(legacy.db_path) as conn:
        assert db.needs_upgrade(conn)
        assert "alias" not in db._existing(conn, "conversations")
        assert conn.execute("SELECT count(message_id) FROM attachments").fetchone()[0] == 2


def test_patch_rechecks_binding_after_reader_ready(client, config):
    get(client, "conversations")
    with db.open_rw(config.db_path) as conn:
        conn.execute("UPDATE meta SET value='another:user' WHERE key='bound_profile'")
    assert client.patch("/api/conversation", headers=auth(client),
                        json={"cid": CID, "alias": "blocked"}).status_code == 403
    with db.open_ro(config.db_path) as conn:
        assert conn.execute("SELECT alias FROM conversations WHERE cid=?", (CID,)).fetchone()[0] is None


def test_reader_reports_busy_and_retries_after_sync(legacy):
    with TestClient(create_app(legacy), base_url=BASE) as http:
        with SyncLock(legacy.lock_path):
            response = http.get("/api/conversations")
            assert response.status_code == 503
            assert response.json()["detail"] == "同步任务正在运行，请稍后刷新"
            assert http.patch("/api/conversation", headers=auth(http),
                              json={"cid": "c", "alias": "blocked"}).status_code == 503
            with db.open_ro(legacy.db_path) as conn:
                assert db.needs_upgrade(conn)
                assert conn.execute("SELECT count(message_id) FROM attachments").fetchone()[0] == 2
        assert get(http, "conversations")[0]["alias"] is None


def test_reader_upgrades_legacy_archive_once(legacy, monkeypatch):
    with TestClient(create_app(legacy), base_url=BASE) as http:
        assert get(http, "health")["ok"]
        message, = get(http, "messages", cid="c", has_media=True)["items"]
        assert message["id"] == 12 and len(message["attachments"]) == 2
        monkeypatch.setattr(db, "open_rw", lambda *_: pytest.fail("unexpected write"))
        assert get(http, "status")["media"]["counts"]["pending"] == 2
        assert get(http, "conversations")[0]["last_preview"] == "最新"
        assert get(http, "search", q="测试")["items"][0]["id"] == 12
