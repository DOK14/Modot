"""历史准备缓存的位置用于存储统计，磁盘预留量仍由项目文件写回使用。"""
import os
from pathlib import Path
import tempfile

from . import workbench as W

DISK_RESERVE_BYTES = 64 * 1024 * 1024


def cache_path(session_dir):
    root = Path(os.environ.get("HARNESS_PREPARED_ROOT") or (W.P.user_cache_base() / "Modot" / "p"))
    session = str(Path(session_dir).resolve())
    identity = W.digest(os.path.normcase(session).encode())
    return root / identity[:24], identity
