"""用标准库为每个异步测试场景建立单一事件循环。"""

import asyncio
from collections.abc import Callable
from collections.abc import Coroutine
import functools


def async_case[**Params, ValueT](
    function: Callable[Params, Coroutine[None, None, ValueT]],
) -> Callable[Params, ValueT]:
    """pytest 仍调用普通函数，场景内部直接 await 生产接口。"""

    @functools.wraps(function)
    def run(*args: Params.args, **kwargs: Params.kwargs) -> ValueT:
        return asyncio.run(function(*args, **kwargs))

    return run


async def value[ValueT](item: ValueT) -> ValueT:
    """将测试已取得的连接交给异步装配工厂。"""
    return item
