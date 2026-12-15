import pytest
from httpx import ASGITransport, AsyncClient

from dingtalk_backup import db
from dingtalk_backup.config import Config
from dingtalk_backup.web.app import create_app


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def reader(tmp_path):
    cfg = Config(tmp_path)
    cfg.db_path.parent.mkdir()
    with db.open_rw(cfg.db_path) as conn:
        db.init_schema(conn, cfg)
        for i in range(6):
            db.ingest(conn, dict(messageId=str(i), time=f"2025-01-0{1 + i // 3}", senderId="demo",
                                 text=f"<script>测试{i}</script>", resources=[{"fileId": "hidden"}],
                                 senderName="测试者"), title="示例", cid="c")
    async with AsyncClient(transport=ASGITransport(app=create_app(cfg)), base_url="http://127.0.0.1:8765") as client:
        yield client


@pytest.mark.parametrize("host", ["outside.invalid", "127.0.0.1.bad", "localhost@bad", "127.0.0.1:99999", "0.0.0.0"])
async def test_host_rejection(reader, host):
    response = await reader.get("/api/messages", headers={"host": host})
    assert response.status_code == 421
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("verb", ["POST", "DELETE", "PATCH", "PUT", "OPTIONS", "TRACE"])
async def test_read_only_methods(reader, verb):
    response = await reader.request(verb, "/api/status")
    assert response.status_code == 405
    assert response.headers["allow"] == "GET, HEAD"


async def test_headers_and_static(reader):
    for path in ("/", "/static/styles.css", "/static/app.js", "/api/health"):
        response = await reader.get(path, headers={"host": "[::1]:8080"})
        assert response.status_code == 200
        assert "default-src 'none'" in response.headers["content-security-policy"]
        assert "unsafe-" not in response.headers["content-security-policy"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "same-origin"
        assert response.headers["cache-control"] == "no-store"
        assert (await reader.head(path, headers={"host": "localhost"})).status_code == 200
    assert (await reader.get("/docs")).status_code == 404
    assert (await reader.get("/static/%2e%2e/app.py")).status_code == 404
    js = (await reader.get("/static/app.js")).text
    assert "textContent" in js and "innerHTML" not in js and "insertAdjacentHTML" not in js


async def test_reader_projections(reader):
    assert (await reader.get("/api/health")).json()["ok"]
    assert (await reader.get("/api/status")).json()["messages"] == 6
    assert len((await reader.get("/api/contacts")).json()["items"]) == 1
    assert (await reader.get("/api/conversations?q=示例")).json()["items"][0]["cid"] == "c"
    assert (await reader.get("/api/conversations?q=none")).json()["items"] == []
    assert (await reader.get("/api/conversation/days?cid=c")).json()["days"] == ["2025-01-01", "2025-01-02"]
    response = await reader.get("/api/search?q=测试&limit=2")
    assert "raw_json" not in response.text and "hidden" not in response.text
    items = response.json()["items"]
    assert len(items) == 2
    assert items[0]["clean_text"] == "<script>测试5</script>"
    assert items[0]["highlights"][0]["matches"] == [[8, 10]]


async def test_stable_pagination(reader):
    async def ids(**params):
        result = await reader.get("/api/messages", params={"cid": "c", "limit": 2, **params})
        return [m["id"] for m in result.json()["items"]]

    assert await ids() == [5, 6]
    assert await ids(before=5) == [3, 4]
    assert await ids(after=3) == [4, 5]
    assert await ids(around=3) == [2, 3]
    assert await ids(day="2025-01-02") == [4, 5]
    assert (await reader.get("/api/messages?cid=c&around=99")).status_code == 404
    assert (await reader.get("/api/messages?cid=c&after=1&before=3")).status_code == 400
    assert (await reader.get("/api/messages?cid=c&limit=0")).status_code == 422
