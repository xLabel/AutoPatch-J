"""将运行故障转为终端提示，保留有限诊断和已发生的业务事实。"""

import errno
import socket
import sqlite3
import ssl
import sys

import filelock
import openai
from pydantic_ai import exceptions as sdk_errors

from autopatch_j import error_messages
from autopatch_j import errors
from autopatch_j.cli import render
from autopatch_j.llm import diagnostics
from autopatch_j.llm import policy
from autopatch_j.repair import models as repair_models
from autopatch_j.source import index as symbol_index


def print_error(
    renderer: render.CliRenderer, message: str, *, plain: bool = False
) -> None:
    """富文本展示不可用时使用基本错误输出；基本输出失败继续传播。"""
    try:
        if plain:
            renderer.print_plain(message)
        else:
            renderer.print_error(message)
    except Exception:  # pylint: disable=broad-exception-caught
        print(message, file=sys.stderr)


def classify_reason(exc: Exception) -> str | None:
    """只识别异常类型及公开状态字段，不猜测异常正文中的数字。"""
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            return error_messages.DATABASE_BUSY
        if code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
            return error_messages.DATABASE_INVALID
        return error_messages.DATABASE_FAILED
    if isinstance(exc, PermissionError):
        return (
            error_messages.permission_denied(str(exc.filename))
            if exc.filename
            else error_messages.PERMISSION_DENIED
        )
    if isinstance(exc, FileNotFoundError):
        return (
            error_messages.missing_file(str(exc.filename))
            if exc.filename
            else error_messages.FILE_MISSING
        )
    if isinstance(exc, ssl.SSLCertVerificationError):
        return error_messages.CERTIFICATE_FAILED
    if isinstance(exc, socket.gaierror):
        return error_messages.DNS_FAILED
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC:
            return error_messages.NO_SPACE
        if exc.errno == errno.EROFS:
            return error_messages.READ_ONLY
        return error_messages.SYSTEM_OPERATION_FAILED
    return None


def present(
    renderer: render.CliRenderer,
    exc: Exception,
    operation: str,
    *,
    debug_mode: bool,
    runtime_unavailable_reason: str | None = None,
) -> None:
    """按 debug 策略展示有界错误；普通模式不附加供应商 RAW 内容。"""
    for note in getattr(exc, "__notes__", ()):
        print_error(renderer, note, plain=True)
    reason = classify_reason(exc)
    if runtime_unavailable_reason and operation in {"/init", "项目服务启动"}:
        message = runtime_unavailable_reason
    elif isinstance(exc, (repair_models.RepairError, errors.OperationError)):
        message = str(exc)
    elif isinstance(exc, symbol_index.IndexNotReadyError):
        message = str(exc)
    elif isinstance(exc, filelock.Timeout):
        message = (
            error_messages.SCANNER_LOCK_TIMEOUT
            if operation == "/init"
            else error_messages.LOCK_TIMEOUT
        )
    elif isinstance(exc, UnicodeError):
        message = error_messages.failed(operation, "文本无法无损解码")
    elif isinstance(exc, (openai.APITimeoutError, TimeoutError)):
        message = (
            error_messages.stopped(operation, error_messages.MODEL_TIMEOUT)
            if operation == "Agent"
            else error_messages.failed(
                operation, error_messages.OPERATION_TIMEOUT
            )
        )
    elif isinstance(exc, openai.APIConnectionError):
        message = error_messages.stopped(
            operation, error_messages.MODEL_CONNECTION_FAILED
        )
    elif isinstance(exc, (openai.APIStatusError, sdk_errors.ModelHTTPError)):
        status = exc.status_code
        reason = {
            401: error_messages.MODEL_AUTH_FAILED,
            403: error_messages.MODEL_ACCESS_DENIED,
            404: error_messages.MODEL_NOT_FOUND,
            429: error_messages.MODEL_RATE_LIMITED,
        }.get(status, error_messages.model_status(status))
        message = error_messages.stopped(operation, reason)
    elif isinstance(exc, policy.ModelFailure):
        message = error_messages.stopped(
            operation,
            (
                error_messages.MODEL_UNFINISHED
                if exc.finish_reason != "length"
                else error_messages.MODEL_TRUNCATED
            ),
        )
    elif isinstance(exc, openai.APIResponseValidationError):
        message = error_messages.stopped(
            operation, error_messages.MODEL_INVALID_RESPONSE
        )
    elif isinstance(exc, sdk_errors.UnexpectedModelBehavior):
        message = error_messages.stopped(
            operation, error_messages.MODEL_UNFINISHED
        )
    elif reason is not None:
        message = (
            error_messages.stopped(operation, reason)
            if operation == "Agent"
            else error_messages.failed(operation, reason)
        )
    else:
        message = error_messages.internal_error(operation)
    if operation == "路径补全":
        message = error_messages.completion_failed(
            reason or str(exc)
            if isinstance(exc, errors.OperationError)
            else reason or "索引无法读取"
        )
    print_error(renderer, message)
    if debug_mode:
        print_error(
            renderer, diagnostics.format_raw_llm_exception(exc), plain=True
        )
