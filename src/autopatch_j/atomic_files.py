"""单文件原子写入及预期内容检查。"""

import contextlib
import os
import pathlib
import tempfile

from autopatch_j import error_messages


class ConcurrentWriteError(ValueError):
    """写入前发现文件内容已由其他操作改变。"""


def atomic_write(
    path: pathlib.Path,
    content: bytes,
    *,
    expected: bytes | None,
    mode: int | None = None,
) -> None:
    """同目录临时写入后复核当前 bytes，再原子替换；失败不覆盖已知外部修改。"""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, delete=False
        ) as stream:
            temporary = pathlib.Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            temporary.chmod(mode)
        if expected is not None and path.read_bytes() != expected:
            raise ConcurrentWriteError(
                error_messages.source_changed_during_apply(path.name)
            )
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            # 清理失败不能掩盖原始写入或预检失败。
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
