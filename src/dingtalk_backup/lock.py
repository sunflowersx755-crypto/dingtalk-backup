import os
from pathlib import Path


class SyncLockError(RuntimeError):
    pass


class SyncLock:
    """Keep a stable inode. Closing the handle releases the OS lock."""

    def __init__(self, path):
        self.path = Path(path)

    def __enter__(self):
        if os.name == "posix":
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.path.parent, 0o700)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            raise SyncLockError("无法取得归档锁，请检查是否已有同步任务") from exc
        return self

    def __exit__(self, *_):
        self.handle.close()
