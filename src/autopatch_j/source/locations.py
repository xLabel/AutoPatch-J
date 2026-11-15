"""源码行列和字节半开区间。"""

import pydantic
from pydantic import dataclasses


@dataclasses.dataclass(
    config=pydantic.ConfigDict(extra="forbid"), frozen=True, slots=True
)
class SourceRegion:
    """源码中的半开区间；行列从 1 开始，字节偏移从 0 开始。"""

    start_line: pydantic.StrictInt
    start_column: pydantic.StrictInt
    end_line: pydantic.StrictInt
    end_column: pydantic.StrictInt
    start_offset: pydantic.StrictInt
    end_offset: pydantic.StrictInt

    def __post_init__(self) -> None:
        if (
            min(
                self.start_line,
                self.start_column,
                self.end_line,
                self.end_column,
            )
            < 1
        ):
            raise ValueError("source region 的行列必须是正整数。")
        if self.start_offset < 0 or self.end_offset < self.start_offset:
            raise ValueError("source region 的字节偏移无效。")
        if (self.end_line, self.end_column) < (
            self.start_line,
            self.start_column,
        ):
            raise ValueError("source region 的结束位置不能早于开始位置。")

    @property
    def inclusive_end_line(self) -> int:
        """适合源码展示的含尾行号，半开终点位于行首时减一。"""
        if self.end_line > self.start_line and self.end_column == 1:
            return self.end_line - 1
        return self.end_line

    def intersects(self, other: SourceRegion) -> bool:
        """按字节半开区间及零长度点语义判断区域相交。"""
        if self.start_offset == self.end_offset:
            return other.start_offset <= self.start_offset < other.end_offset
        if other.start_offset == other.end_offset:
            return self.start_offset <= other.start_offset < self.end_offset
        return (
            self.start_offset < other.end_offset
            and other.start_offset < self.end_offset
        )
