"""Stable error model for droid-chaos."""

from __future__ import annotations


class DroidChaosError(Exception):
    """Structured operational, validation, or ADB setup error (CLI exit 2, or 5 for E_DEVICE_BUSY)."""

    def __init__(
        self,
        code: str,
        message: str,
        location: str = "$",
        *,
        exit_code: int = 2,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.location = str(location)
        self.exit_code = int(exit_code)

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "message": self.message,
            "location": self.location,
        }


def reject(
    code: str,
    message: str,
    location: str = "$",
    *,
    exit_code: int = 2,
) -> None:
    """Raise a structured DroidChaosError."""
    raise DroidChaosError(code, message, location, exit_code=exit_code)
