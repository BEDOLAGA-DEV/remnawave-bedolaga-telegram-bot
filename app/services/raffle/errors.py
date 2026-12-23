"""Ошибки модуля розыгрышей. ``code`` уходит в API как ``detail.code``."""

from __future__ import annotations


class RaffleError(Exception):
    """Базовая ошибка: ``status`` — HTTP-код, ``code`` — машинный код для кабинета."""

    status: int = 400

    def __init__(self, code: str, *, status: int | None = None, **details):
        super().__init__(code)
        self.code = code
        if status is not None:
            self.status = status
        self.details = details


class RaffleNotFound(RaffleError):
    status = 404


class RaffleConflict(RaffleError):
    status = 409


class RaffleValidation(RaffleError):
    status = 422
