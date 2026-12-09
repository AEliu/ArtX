"""Structured domain errors and documented CLI exit codes for ArtX."""

from __future__ import annotations

from enum import IntEnum
from typing import Any


class ExitCode(IntEnum):
    """Stable exit codes for human and AI Agent callers."""

    OK = 0
    USAGE = 2
    RESOLVE_ERROR = 3
    FETCH_ERROR = 4
    STITCH_ERROR = 5
    IO_ERROR = 6
    INTERRUPTED = 130


class ArtXError(RuntimeError):
    """Base structured exception for all ArtX domain errors."""

    code: str = "artx_error"
    exit_code: ExitCode = ExitCode.USAGE

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        exit_code: ExitCode | None = None,
        details: dict[str, Any] | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if exit_code is not None:
            self.exit_code = exit_code
        self.details: dict[str, Any] = dict(details) if details else {}
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "exit_code": int(self.exit_code),
        }
        if self.details:
            payload["details"] = self.details
        if self.hint:
            payload["hint"] = self.hint
        return payload


class InvalidInputError(ArtXError):
    code = "invalid_input"
    exit_code = ExitCode.USAGE


class ResolveError(ArtXError):
    code = "resolve_error"
    exit_code = ExitCode.RESOLVE_ERROR


class UnsupportedPageError(ResolveError):
    code = "unsupported_page"


class ProtocolError(ResolveError):
    code = "protocol_error"


class UnsafeUrlError(ResolveError):
    code = "unsafe_url"


class FetchError(ArtXError):
    code = "fetch_error"
    exit_code = ExitCode.FETCH_ERROR


class TileCorruptionError(FetchError):
    code = "tile_corruption"


class PartialFetchError(FetchError):
    code = "partial_fetch"


class StitchError(ArtXError):
    code = "stitch_error"
    exit_code = ExitCode.STITCH_ERROR


class ResourceLimitError(StitchError):
    code = "resource_limit"


class BackendUnavailableError(StitchError):
    code = "backend_unavailable"


class OutputConflictError(ArtXError):
    code = "output_conflict"
    exit_code = ExitCode.IO_ERROR


class CacheLockError(ArtXError):
    code = "cache_lock"
    exit_code = ExitCode.IO_ERROR
