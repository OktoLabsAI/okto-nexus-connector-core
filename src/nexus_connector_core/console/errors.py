"""One error for everything that a console can refuse.

It crosses the network, so it is only a code, a sentence for the person and
small details. The host application gives it its own type.
"""

from __future__ import annotations

from typing import Any

VALIDATION_ERROR = "VALIDATION_ERROR"
NOT_FOUND = "NOT_FOUND"
CONFLICT = "CONFLICT"
PERMISSION_DENIED = "PERMISSION_DENIED"
CONTENT_TOO_LARGE = "CONTENT_TOO_LARGE"
#: The other computer does not answer now.
UNREACHABLE = "UNREACHABLE"


class ConsoleError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
