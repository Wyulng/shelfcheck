"""Typed failures used by the local Shelfcheck plugin."""

from __future__ import annotations

from typing import Any


class ShelfcheckPluginError(Exception):
    """Base class for plugin failures that callers should report verbatim."""

    code = "plugin_error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "error": self.message, "details": self.details}


class TableReadError(ShelfcheckPluginError):
    """The SKU table cannot be read or mapped; later workflow steps must not start."""

    code = "table_read_error"


class WorkflowError(ShelfcheckPluginError):
    """The requested workflow transition is not valid in the current row state."""

    code = "workflow_error"


class ConfirmationError(ShelfcheckPluginError):
    """The local confirmation page cannot be prepared or its result is invalid."""

    code = "confirmation_error"


class ExportError(ShelfcheckPluginError):
    """The export cannot be written without overwriting an older file."""

    code = "export_error"
