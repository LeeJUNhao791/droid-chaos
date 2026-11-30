"""Stable error model for droid-chaos."""

from __future__ import annotations


class DroidChaosError(Exception):
    """Structured operational, validation, or ADB setup error (CLI exit 2)."""

    def __init__(self, code: str, message: str, location: str = "$") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.location = str(location)

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "message": self.message,
            "location": self.location,
        }


def reject(code: str, message: str, location: str = "$") -> None:
    """Raise a structured DroidChaosError."""
    raise DroidChaosError(code, message, location)
