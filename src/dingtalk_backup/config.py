import hashlib
import json
import os
import shutil
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def resolve_dws():
    if os.name == "nt":
        return shutil.which("dws.cmd") or shutil.which("dws") or "dws"
    return shutil.which("dws") or "dws"


@dataclass(frozen=True)
class Config:
    root: Path = field(default_factory=Path.cwd)
    bound_profile: str = ""
    self_name: str = ""
    self_sender_ids: tuple[str, ...] = ()
    host: str = "127.0.0.1"
    port: int = 8765
    dws_bin: str = field(default_factory=resolve_dws)

    def __post_init__(self):
        if self.host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("host 仅限本机回环地址")
        if not 0 < self.port <= 65535:
            raise ValueError("端口超出范围")
        if not isinstance(self.self_sender_ids, (list, tuple)):
            raise ValueError("self_sender_ids 必须是数组")

    @property
    def data_dir(self):
        return self.root / "data"

    @property
    def db_path(self):
        return self.data_dir / "archive.sqlite"

    def for_archive(self):
        from . import db

        if not self.db_path.is_file():
            raise ValueError("请先运行 ddb init")
        with db.open_ro(self.db_path) as conn:
            if not self.bound_profile or db.get_meta(conn, "bound_profile") != self.bound_profile:
                raise ValueError("配置 profile 与归档绑定身份不一致")
        return self

    @property
    def archive_id(self):
        return hashlib.sha256(str(self.db_path.resolve()).encode("utf-8")).hexdigest()[:12]

    @property
    def lock_path(self):
        return self.db_path.with_suffix(".lock")


def read_settings(root):
    path = root / "config.toml"
    return tomllib.loads(path.read_text("utf-8-sig")) if path.exists() else {}


def load_config(root=None, **overrides):
    root = Path(root or os.getenv("DDB_ROOT") or Path.cwd()).resolve()
    values = read_settings(root)
    for key in ("bound_profile", "self_name", "self_sender_ids", "host", "port", "dws_bin"):
        value = overrides.get(key)
        if value is None:
            value = os.getenv("DDB_" + key.upper())
        if value is not None:
            values[key] = value
    ids = values.get("self_sender_ids", ())
    if isinstance(ids, str):
        ids = [s.strip() for s in ids.split(",") if s.strip()]
    values["self_sender_ids"] = tuple(map(str, ids))
    if "port" in values:
        values["port"] = int(values["port"])
    return Config(root=root, **values)


def write_identity(config):
    # Persist only explicit settings. Never copy a resolved executable path from PATH.
    settings = read_settings(config.root)
    settings.update(bound_profile=config.bound_profile, self_name=config.self_name,
                    self_sender_ids=config.self_sender_ids)
    body = "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in settings.items())
    tomllib.loads(body)
    fd, path = tempfile.mkstemp(dir=config.root, prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if os.name == "posix":
                os.chmod(path, 0o600)
            stream.write(body)
        os.replace(path, config.root / "config.toml")
    finally:
        Path(path).unlink(missing_ok=True)
