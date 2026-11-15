"""工具参数类型及可纠正输入到 SDK ModelRetry 的转换。"""

from collections.abc import Callable
import functools
from typing import Annotated

import pydantic
import pydantic_ai

from autopatch_j.repair import models
from autopatch_j.scanners import evidence
from autopatch_j.source import index as symbol_index
from autopatch_j.source import paths as repository_paths
from autopatch_j.source import reader as source_reader
from autopatch_j.source.java import references as java_references

Text = Annotated[str, pydantic.Field(strict=True)]
Line = Annotated[int, pydantic.Field(strict=True, ge=1)]
Offset = Annotated[int, pydantic.Field(strict=True, ge=0)]


def correction[**Params, Return](
    function: Callable[Params, Return],
) -> Callable[Params, Return]:
    """将可纠正业务输入交给 SDK 同轮重试，不在 CLI 重启整个 Agent。"""

    @functools.wraps(function)
    def execute(*args: Params.args, **kwargs: Params.kwargs) -> Return:
        try:
            return function(*args, **kwargs)
        except (
            models.RepairError,
            evidence.ScanInputError,
            repository_paths.UnsafeRepoPathError,
            source_reader.SourceReadError,
            symbol_index.IndexNotReadyError,
            java_references.ReferenceQueryError,
        ) as exc:
            raise pydantic_ai.ModelRetry(str(exc)) from exc

    return execute
