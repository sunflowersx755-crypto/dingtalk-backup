"""On-demand attachment downloads, grouped by archive and attachment ID."""

from collections import Counter
from concurrent.futures import Future
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from threading import Lock
from uuid import uuid4

from .db import open_ro, open_rw, upgrade_if_needed
from .dws_client import DWSClient, DwsError

_active = {}
_guard = Lock()


def file_hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def media_path(data_dir, relative):
    # Local paths are archive-relative POSIX paths, never DWS-provided filenames.
    if (not isinstance(relative, str) or any(c in relative for c in "\\:\0")
            or any(part in ("", ".", "..") or part.endswith((" ", ".")) for part in relative.split("/"))):
        raise ValueError("归档媒体路径无效")
    base = data_dir.resolve() / "media"
    path = base / relative
    if base.resolve() != base or path.resolve() != path or not path.is_relative_to(base):
        raise ValueError("归档媒体路径越界")
    return path


def _private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    if os.name == "posix":
        path.chmod(0o700)


def detect_mime(head):
    for signature, mime in (
        (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"), (b"%PDF-", "application/pdf"),
    ):
        if head.startswith(signature):
            return mime
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    markup = head.removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    while markup.startswith((b"<?xml", b"<!--")):
        end = b"?>" if markup.startswith(b"<?xml") else b"-->"
        markup = markup.partition(end)[2].lstrip()
    if re.match(rb"(?:<!doctype\s+svg\b[^>]*>\s*)?<svg(?:\s|/?>)", markup):
        return "image/svg+xml"
    if re.match(rb"<(?:!doctype\s+html|html|head|body|script|iframe)(?:\s|>)", markup):
        return "text/html"
    return "application/octet-stream"


def _objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _downloaded_file(config, stage, response, row, fallback):
    if stage.resolve() != stage:
        raise ValueError("下载暂存目录路径无效")
    entries = list(stage.rglob("*"))
    paths = [p for p in entries if p.is_file()]
    if (any(p.resolve() != p or p.is_symlink() for p in entries)
            or any(p.stat().st_nlink != 1 for p in paths)):
        raise ValueError("下载结果包含暂存目录外的路径")
    strict = fallback or response.get("partial") is True
    envelopes = (response, response.get("result"), response.get("data"))
    if not strict and len(paths) == 1 and not any(
            isinstance(obj, dict) and "resourceDownloads" in obj for obj in envelopes):
        return paths[0]
    # A message may contain several resources. Bind the downloaded file to
    # the requested resource before accepting it from the mget ledger.
    for obj in envelopes:
        if not isinstance(obj, dict) or "resourceDownloads" not in obj:
            continue
        ledger = obj["resourceDownloads"]
        if isinstance(ledger, dict):
            ledger = {k: v for k, v in ledger.items() if k not in ("failed", "failures", "errors")}
        for item in _objects(ledger):
            if (item.get("resourceId") != row["resource_id"]
                    or (item.get("resourceIdType") or item.get("resourceType")) != row["resource_type"]):
                continue
            error = item.get("error") or item.get("errorCode")
            status = str(item.get("status", "" if strict else "success")).lower()
            if (error or item.get("success") is False or item.get("ok") is False
                    or item.get("complete") is False or item.get("partial") is True
                    or item.get("truncated") is True
                    or status not in {"success", "succeeded", "downloaded", "completed", "ok"}):
                code = error.get("code") if isinstance(error, dict) else error
                raise DwsError(str(code or "download_failed"))
            reported = item.get("path") or item.get("filePath") or item.get("localPath") or item.get("outputPath")
            if isinstance(reported, str) and reported:
                for base in (config.root, stage):
                    match = (base / reported).resolve()
                    if match in paths:
                        return match
    raise ValueError("下载回执未能确认该资源对应的完整文件")


def _archive(config, source):
    with source.open("rb") as stream:
        mime = detect_mime(stream.read(4096))
    digest = file_hash(source)
    size = source.stat().st_size
    relative = f"{digest[:2]}/{digest}"
    target = media_path(config.data_dir, relative)
    _private_dir(target.parent)
    if target.exists():
        if target.stat().st_size != size or file_hash(target) != digest:
            raise ValueError("已有归档媒体与内容哈希不一致")
    else:
        if os.name == "posix":
            source.chmod(0o600)
        os.replace(source, target)
    if os.name == "posix":
        target.chmod(0o600)
    return relative, digest, size, mime


def _download(config, client, attachment_id):
    with open_ro(config.db_path) as conn:
        row = conn.execute("""
            SELECT a.*, m.raw_json FROM attachments a JOIN messages m
            ON a.cid=m.cid AND a.mid=m.mid WHERE a.id=?
        """, (attachment_id,)).fetchone()
    if row is None:
        raise ValueError(f"附件不存在 {attachment_id}")
    if row["status"] == "downloaded":
        path = media_path(config.data_dir, row["local_path"])
        if path.is_file() and path.stat().st_size == row["size_bytes"] and file_hash(path) == row["sha256"]:
            return {"id": attachment_id, "status": "downloaded", "local_path": row["local_path"]}
    token = str(uuid4())
    relative = f"./data/media/.staging/{token}"
    staging = media_path(config.data_dir, ".staging")
    if staging != config.root.resolve() / "data/media/.staging":
        raise ValueError("下载暂存目录必须位于项目根目录内")
    _private_dir(staging.parent)
    _private_dir(staging)
    now = datetime.now(timezone.utc).isoformat()
    stage = staging / token
    fallback_stage = staging / (token + "_fallback")
    message_id, conversation_id = row["mid"], row["cid"]
    raw = json.loads(row["raw_json"])
    for ref in _objects([raw.get("resourceRefs"), raw.get("resources")]):
        if (ref.get(row["resource_type"]) == row["resource_id"] or
            (ref.get("resourceId") == row["resource_id"]
             and (ref.get("resourceIdType") or ref.get("resourceType") or ref.get("type")
                  or row["resource_type"]) == row["resource_type"])):
            message_id = str(ref.get("openMessageId") or ref.get("messageId") or message_id)
            conversation_id = str(ref.get("openConversationId") or ref.get("conversationId") or conversation_id)
            if message_id != row["mid"] or conversation_id != row["cid"]:
                break
    stage.mkdir(mode=0o700)
    try:
        try:
            receipt = client.call([
                "chat", "+messages-resource-download", "--type", row["resource_type"],
                "--resource-id", row["resource_id"], "--message-id", message_id,
                "--open-conversation-id", conversation_id, "--output", relative + "/",
            ])
        except DwsError as first:
            if first.code.upper() != "RESOURCE_NOT_FOUND" or row["resource_type"] != "fileId":
                raise
            fallback_stage.mkdir(mode=0o700)
            receipt = client.call(["chat", "+messages-mget", "--msg-ids", message_id,
                                   "--download-resources", "--output-dir", relative + "_fallback/"])
            source = _downloaded_file(config, fallback_stage, receipt, row, True)
        else:
            source = _downloaded_file(config, stage, receipt, row, False)
        local, digest, size, mime = _archive(config, source)
    except (DwsError, OSError, ValueError) as exc:
        code = exc.code.upper() if isinstance(exc, DwsError) else ""
        if code in {"RESOURCE_NOT_FOUND", "RESOURCE_EXPIRED", "FILE_EXPIRED", "MEDIA_EXPIRED", "EXPIRED"}:
            status = "expired"
        elif code in {"NO_PERMISSION", "PERMISSION_DENIED", "ACCESS_DENIED", "FORBIDDEN", "RESOURCE_FORBIDDEN"}:
            status = "no_permission"
        else:
            status = "failed"
        detail = code if re.fullmatch(r"[A-Z0-9_]{1,64}", code) else "下载失败或文件校验未通过"
        with open_rw(config.db_path) as conn:
            # Another process can finish the same download while our request fails.
            changed = conn.execute("""
                UPDATE attachments SET status=?, error_msg=?
                WHERE id=? AND (status!='downloaded' OR (status=? AND downloaded_at IS ?))
            """, (status, detail, attachment_id, row["status"], row["downloaded_at"]))
            if not changed.rowcount:
                other = conn.execute("SELECT status, local_path FROM attachments WHERE id=?", (attachment_id,)).fetchone()
                if other:
                    return {"id": attachment_id, **dict(other)}
        return {"id": attachment_id, "status": status, "error": detail}
    finally:
        shutil.rmtree(stage)
        if fallback_stage.exists():
            shutil.rmtree(fallback_stage)
    with open_rw(config.db_path) as conn:
        conn.execute("""
            UPDATE attachments SET status='downloaded', local_path=?, sha256=?, size_bytes=?,
                detected_mime=?, downloaded_at=?, error_msg=NULL WHERE id=?
        """, (local, digest, size, mime, now, attachment_id))
    return {"id": attachment_id, "status": "downloaded", "local_path": local}


def _shared_download(config, client, attachment_id):
    key = (config.db_path.resolve(), attachment_id)
    with _guard:
        job = _active.get(key)
        leader = job is None
        if leader:
            job = _active[key] = Future()
    if leader:
        try:
            job.set_result(_download(config, client, attachment_id))
        except BaseException as exc:
            job.set_exception(exc)
        finally:
            with _guard:
                del _active[key]
    return job.result()


def run_media(config, attachment_id=None, cid=None, days=None, limit=50, include_stickers=False, client=None):
    if sum(x is not None for x in (attachment_id, cid, days)) > 1:
        raise ValueError("附件、会话和天数筛选条件只能指定一个")
    if limit < 1 or (days is not None and days < 1):
        raise ValueError("limit 和 days 必须为正整数")
    config = config.for_archive()
    client = client or DWSClient(config)
    client.verify_profile(config.bound_profile)
    upgrade_if_needed(config.db_path, config.bound_profile)
    where, args = [], []
    if attachment_id is not None:
        where.append("a.id=?")
        args.append(attachment_id)
    else:
        where.append("a.status IN ('pending','failed')")
    if cid is not None:
        where.append("a.cid=?")
        args.append(cid)
    if days is not None:
        where.append("m.ts_ms>=?")
        args.append(int(datetime.now(timezone.utc).timestamp() * 1000) - days * 86_400_000)
    if not include_stickers:
        where.append("a.media_kind!='sticker'")
    with open_ro(config.db_path) as conn:
        rows = conn.execute("""
            SELECT a.id FROM attachments a JOIN messages m ON m.cid=a.cid AND m.mid=a.mid
            WHERE """ + " AND ".join(where) + " ORDER BY m.ts_ms DESC, a.id LIMIT ?", [*args, limit]).fetchall()
    results = [_shared_download(config, client, row[0]) for row in rows]
    return {"counts": dict(Counter(r["status"] for r in results)), "attachments": results}
