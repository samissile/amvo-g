"""Structured application errors."""

from dataclasses import dataclass
from typing import Any


@dataclass
class AppError(Exception):
    code: str
    message: str
    status_code: int = 400
    retryable: bool = False
    details: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        super().__init__(self.message)
