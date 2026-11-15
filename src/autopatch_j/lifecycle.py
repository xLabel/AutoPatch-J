"""等待已开始的短 I/O 完成，防止取消后后台继续改写。"""

import asyncio
from collections.abc import Awaitable


async def finish_io[ValueT](
    operation: Awaitable[ValueT],
    *,
    propagate_cancellation: bool = False,
) -> ValueT:
    """收齐后台结果后再离开；读取可选择继续传播取消。"""
    task = asyncio.ensure_future(operation)
    cancelled = False
    while True:
        try:
            value = await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
        else:
            if cancelled and propagate_cancellation:
                raise asyncio.CancelledError
            return value
