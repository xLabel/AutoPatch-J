"""扫描证据身份及精确源码半开区域的校验与序列化。"""

from __future__ import annotations

import pathlib
import re

import pydantic
from pydantic import dataclasses

from autopatch_j.source import locations


@dataclasses.dataclass(
    config=pydantic.ConfigDict(extra="forbid"), frozen=True, slots=True
)
class FindingIdentity:
    """可持久化的 finding 身份。"""

    fingerprint: pydantic.StrictStr
    check_id: pydantic.StrictStr
    path: pydantic.StrictStr
    region: locations.SourceRegion

    def __post_init__(self) -> None:
        if (
            re.fullmatch(r"apj-v1:[0-9a-f]{64}:[1-9]\d*", self.fingerprint)
            is None
        ):
            raise ValueError("finding fingerprint 格式无效。")
        if not self.check_id.strip():
            raise ValueError("finding check_id 不能为空。")
        path = self.path.strip()
        parts = pathlib.PurePosixPath(path).parts
        if (
            not path
            or path != self.path
            or self.check_id != self.check_id.strip()
            or "\\" in path
            or "\x00" in path
            or pathlib.PurePosixPath(path).is_absolute()
            or pathlib.PurePosixPath(path).as_posix() != path
            or path == "."
            or ".." in parts
        ):
            raise ValueError(
                "finding path 必须是安全的 repo-relative POSIX 文件路径。"
            )
