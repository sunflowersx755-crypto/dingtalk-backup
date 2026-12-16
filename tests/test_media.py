import hashlib
import os
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import re
import subprocess
from threading import Event

import pytest

from dingtalk_backup.config import Config
from dingtalk_backup.db import ingest, init_schema, open_ro, open_rw
from dingtalk_backup.dws_client import DWSClient, DwsError
from dingtalk_backup.media import _downloaded_file, detect_mime, file_hash, media_path, run_media


PNG = b"\x89PNG\r\n\x1a\nfixture bytes"


def archive(tmp_path, resource_type="mediaId", *, context=False):
    cfg = Config(root=tmp_path, bound_profile="test-corp:test-user")
    cfg.data_dir.mkdir()
    with open_rw(cfg.db_path) as conn:
        init_schema(conn, cfg)
        for mid in ("m1", "m2"):
            ref = {"resourceType": resource_type, "resourceId": f"r-{mid}", "fileName": "document.bin"}
            if context:
                ref.update(messageId="quoted-mid", openConversationId="quoted-cid")
            ingest(conn, {"resourceRefs": [ref]}, cid="c", mid=mid, tm="2026-12-01 10:00:00")
    return cfg


def install_transport(monkeypatch, config, download):
    calls = []

    def run(argv, *, cwd, timeout, **kwargs):
        assert cwd == config.root and timeout > 0
        assert argv[-4:] == ["--format", "json", "--profile", config.bound_profile]
        if argv[1:3] == ["auth", "status"]:
            payload = {"success": True, "authenticated": True, "corp_id": "test-corp", "user_id": "test-user"}
            rc = 0
        else:
            args = argv[1:-4]
            output = args[args.index("--output" if "--output" in args else "--output-dir") + 1]
            assert re.fullmatch(r"\./data/media/\.staging/[a-f0-9-]{36}(_fallback)?/", output)
            stage = cwd / output
            assert stage.is_dir() and list(stage.iterdir()) == []
            calls.append(args)
            rc, payload = download(args, stage)
        return subprocess.CompletedProcess(argv, rc, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.mark.parametrize(("head", "mime"), [
    (PNG, "image/png"), (b"\xff\xd8\xff\xdb", "image/jpeg"), (b"GIF89abc", "image/gif"),
    (b"RIFF1234WEBP", "image/webp"), (b"%PDF-1.7", "application/pdf"),
    (b"\xef\xbb\xbf\n<!DOCTYPE html><html>", "text/html"),
    (b"<?xml version='1.0'?><!-- note --><svg xmlns='x'>", "image/svg+xml"),
    (b"unidentified", "application/octet-stream"),
])
def test_magic(head, mime):
    assert detect_mime(head) == mime


def test_staging_content_address_dedup_and_cached_read(tmp_path, monkeypatch):
    cfg = archive(tmp_path)

    def download(args, stage):
        (stage / "untrusted_filename.exe").write_bytes(PNG)
        return 0, {"success": True}

    calls = install_transport(monkeypatch, cfg, download)
    assert run_media(cfg, cid="c")["counts"] == {"downloaded": 2}
    assert len({args[-1] for args in calls}) == 2
    assert run_media(cfg, attachment_id=1)["counts"] == {"downloaded": 1}
    assert len(calls) == 2
    digest = hashlib.sha256(PNG).hexdigest()
    with open_ro(cfg.db_path) as conn:
        media = conn.execute("SELECT sha256, local_path, detected_mime, size_bytes, downloaded_at FROM attachments").fetchall()
    assert len(media) == 2
    for sha, local, mime, size, stamp in media:
        assert (sha, local, mime, size) == (digest, f"{digest[:2]}/{digest}", "image/png", len(PNG))
        assert stamp and (cfg.data_dir / "media" / local).read_bytes() == PNG
    assert not list((cfg.data_dir / "media/.staging").iterdir())
    assert len([p for p in (cfg.data_dir / "media").rglob("*") if p.is_file()]) == 1


def test_file_id_fallback_matches_target_ledger_and_reference_context(tmp_path, monkeypatch):
    cfg = archive(tmp_path, "fileId", context=True)

    def download(args, stage):
        if args[1] == "+messages-resource-download":
            assert args[args.index("--type") + 1] == "fileId"
            assert args[args.index("--message-id") + 1] == "quoted-mid"
            assert args[args.index("--open-conversation-id") + 1] == "quoted-cid"
            return 1, {"error": {"code": "RESOURCE_NOT_FOUND"}}
        assert args[0:5] == ["chat", "+messages-mget", "--msg-ids", "quoted-mid", "--download-resources"]
        (stage / "a").write_bytes(b"wrong")
        (stage / "b").write_bytes(PNG)
        return 7, {"outcome": "partial_failure", "data": {"resourceDownloads": {"items": [
            {"resourceId": "r-other", "error": {"code": "RESOURCE_EXPIRED"}},
            {"resourceType": "fileId", "resourceId": "r-m1", "filePath": "b", "status": "downloaded"},
        ]}}}

    calls = install_transport(monkeypatch, cfg, download)
    result = run_media(cfg, attachment_id=1)["attachments"][0]
    assert result["status"] == "downloaded"
    assert (cfg.data_dir / "media" / result["local_path"]).read_bytes() == PNG
    assert len(calls) == 2 and calls[1][-1] == calls[0][-1].rstrip("/") + "_fallback/"
    assert not list((cfg.data_dir / "media/.staging").iterdir())


@pytest.mark.parametrize("entry", [
    None,
    {"resourceType": "fileId", "resourceId": "sibling"},
    {"resourceType": "mediaId", "resourceId": "r-m1"},
    {"resourceId": "r-m1"},
    {"resourceType": "fileId", "resourceId": "r-m1", "success": False},
    {"resourceType": "fileId", "resourceId": "r-m1", "status": "skipped"},
    {"resourceType": "fileId", "resourceId": "r-m1"},
    {"resourceType": "fileId", "resourceId": "r-m1", "status": "success", "complete": False},
    {"resourceType": "fileId", "resourceId": "r-m1", "status": "success", "partial": True},
    {"resourceType": "fileId", "resourceId": "r-m1", "status": "success", "truncated": True},
    {"failed": [{"resourceType": "fileId", "resourceId": "r-m1", "path": "document.bin"}]},
])
def test_fallback_rejects_unconfirmed_same_name_and_retries(tmp_path, monkeypatch, entry):
    cfg = archive(tmp_path, "fileId")
    confirmed = False

    def download(args, stage):
        if args[1] == "+messages-resource-download":
            return 1, {"error": {"code": "RESOURCE_NOT_FOUND"}}
        name = "document.bin"
        (stage / name).write_bytes(PNG if confirmed else b"sibling bytes")
        if confirmed:
            return 0, {"resourceDownloads": [{"resourceId": "r-m1", "resourceType": "fileId",
                                               "path": name, "status": "success"}]}
        if entry and "failed" in entry:
            return 7, {"resourceDownloads": entry}
        return 7, {"resourceDownloads": [entry | {"path": name}]} if entry else {}

    install_transport(monkeypatch, cfg, download)
    assert run_media(cfg, attachment_id=1)["counts"] == {"failed": 1}
    with open_ro(cfg.db_path) as conn:
        assert tuple(conn.execute("SELECT status,local_path,sha256 FROM attachments WHERE id=1").fetchone()) == (
            "failed", None, None)
    assert not any(p.is_file() for p in (cfg.data_dir / "media").rglob("*"))
    confirmed = True
    assert run_media(cfg, attachment_id=1)["counts"] == {"downloaded": 1}


@pytest.mark.parametrize("fallback,partial", [(True, False), (False, True)])
def test_single_file_requires_explicit_success(tmp_path, fallback, partial):
    (tmp_path / "only").write_bytes(PNG)
    row = {"resource_id": "r", "resource_type": "fileId"}
    receipt = {"partial": partial, "resourceDownloads": [
        {"resourceType": "fileId", "resourceId": "r", "path": "only"}]}
    with pytest.raises(DwsError):
        _downloaded_file(Config(tmp_path), tmp_path, receipt, row, fallback)


def test_mget_partial_exit_status_survives_empty_envelope(tmp_path, monkeypatch):
    cfg = archive(tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 7, b"{}", b""))
    assert DWSClient(cfg).call(["chat", "+messages-mget", "--download-resources"])["partial"] is True


@pytest.mark.parametrize(("code", "status"), [
    ("PERMISSION_DENIED", "no_permission"), ("RESOURCE_EXPIRED", "expired"), ("NETWORK_ERROR", "failed"),
])
def test_failure_status_and_staging_cleanup(tmp_path, monkeypatch, code, status):
    cfg = archive(tmp_path)

    def download(args, stage):
        (stage / "partial").write_bytes(b"truncated")
        return 1, {"error": {"code": code}}

    calls = install_transport(monkeypatch, cfg, download)
    assert run_media(cfg, attachment_id=1)["counts"] == {status: 1}
    with open_ro(cfg.db_path) as conn:
        saved = conn.execute("SELECT status,error_msg,local_path FROM attachments WHERE id=1").fetchone()
    assert saved[0] == status and code in saved[1] and saved[2] is None
    assert len(calls) == 1 and not list((cfg.data_dir / "media/.staging").iterdir())


def test_wrong_config_rejected_before_dws(tmp_path, monkeypatch):
    cfg = archive(tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda *_, **kw: pytest.fail("unexpected DWS call"))
    with pytest.raises(ValueError, match="profile"):
        run_media(replace(cfg, bound_profile="other:account"), cid="c")


def test_concurrent_clicks_share_download(tmp_path, monkeypatch):
    cfg = archive(tmp_path)
    entered, release = Event(), Event()

    def download(args, stage):
        entered.set()
        assert release.wait(5)
        (stage / "file").write_bytes(PNG)
        return 0, {"success": True}

    calls = install_transport(monkeypatch, cfg, download)
    with ThreadPoolExecutor(max_workers=2) as workers:
        a = workers.submit(run_media, cfg, attachment_id=1)
        assert entered.wait(5)
        b = workers.submit(run_media, cfg, attachment_id=1)
        release.set()
        assert a.result()["counts"] == b.result()["counts"] == {"downloaded": 1}
    assert len(calls) == 1


@pytest.mark.parametrize("value", ["../config.toml", "aa/../../x", "/etc/passwd", r"..\out", "X:/out",
                                    "aa/.. /x", "file:stream", "", ".", "//host/share"])
def test_reject_unsafe_path(tmp_path, value):
    with pytest.raises(ValueError):
        media_path(tmp_path, value)


def test_download_survives_ingest_and_schema_check(tmp_path, monkeypatch):
    from dingtalk_backup.db import ensure_schema
    cfg = archive(tmp_path)

    def download(args, stage):
        (stage / "file").write_bytes(PNG)
        return 0, {"success": True}

    install_transport(monkeypatch, cfg, download)
    run_media(cfg, attachment_id=1)
    with open_rw(cfg.db_path) as conn:
        sql = "SELECT * FROM attachments WHERE id=1"
        before = dict(conn.execute(sql).fetchone())
        ingest(conn, {"text": "updated"}, cid="c", mid="m1", tm="2026-12-01 10:00:00")
        ensure_schema(conn)
        assert dict(conn.execute(sql).fetchone()) == before
        assert before["status"] == "downloaded" and before["downloaded_at"]
        path = media_path(cfg.data_dir, before["local_path"])
        assert file_hash(path) == before["sha256"]
        if os.name == "posix":
            assert path.stat().st_mode & 0o777 == 0o600
            assert path.parent.stat().st_mode & 0o777 == 0o700


def test_retryable_download_runs_once(tmp_path, monkeypatch):
    cfg = archive(tmp_path)
    calls = install_transport(monkeypatch, cfg, lambda *_: (1, {"retryable": True}))
    assert run_media(cfg, attachment_id=1)["counts"] == {"failed": 1}
    assert len(calls) == 1


def test_partial_single_file_is_never_archived(tmp_path, monkeypatch):
    cfg = archive(tmp_path)

    def partial(args, stage):
        (stage / "partial").write_bytes(PNG)
        return 0, {"partial": True}

    install_transport(monkeypatch, cfg, partial)
    assert run_media(cfg, attachment_id=1)["counts"] == {"failed": 1}
    assert not any(p.is_file() for p in (cfg.data_dir / "media").rglob("*"))


def test_cli_media_filters_and_counts(tmp_path, monkeypatch, capsys):
    import sys
    from dingtalk_backup import cli
    from dingtalk_backup.config import write_identity

    cfg = archive(tmp_path)
    write_identity(cfg)
    monkeypatch.setenv("DDB_ROOT", str(cfg.root))
    with open_rw(cfg.db_path) as conn:
        conn.execute("UPDATE attachments SET media_kind='sticker' WHERE id=1")

    def download(args, stage):
        (stage / "file").write_bytes(PNG)
        return 0, {"success": True}

    calls = install_transport(monkeypatch, cfg, download)
    for options in (["--cid", "c", "--limit", "1"], ["--attachment-id", "1", "--include-stickers"]):
        monkeypatch.setattr(sys, "argv", ["ddb", "media", *options])
        assert cli.main() == 0
        assert json.loads(capsys.readouterr().out) == {"downloaded": 1}
    assert [args[args.index("--resource-id") + 1] for args in calls] == ["r-m2", "r-m1"]
    with pytest.raises(ValueError):
        run_media(cfg, cid="c", days=1)
