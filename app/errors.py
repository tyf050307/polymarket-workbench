"""统一应用错误与错误码（04 §3）。"""
from __future__ import annotations

from typing import Any


class AppError(Exception):
    code = "APP_ERROR"
    http_status = 400

    def __init__(self, message: str, details: Any = None, code: str | None = None,
                 http_status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details if details is not None else {}
        if code:
            self.code = code
        if http_status:
            self.http_status = http_status


class Unauthorized(AppError):
    code = "UNAUTHORIZED"
    http_status = 401


class NotFound(AppError):
    code = "NOT_FOUND"
    http_status = 404


class Conflict(AppError):
    code = "CONFLICT"
    http_status = 409


class ReadOnlyModeError(AppError):
    code = "READ_ONLY_MODE"
    http_status = 403


class LiveLockedError(AppError):
    code = "LIVE_LOCKED"
    http_status = 403


class ReconMismatchError(AppError):
    code = "RECON_MISMATCH"
    http_status = 409


class OrderIdentityUnverifiedError(AppError):
    code = "ORDER_IDENTITY_UNVERIFIED"
    http_status = 403


class RiskRejected(AppError):
    code = "RISK_REJECTED"
    http_status = 422


class InvalidOrder(AppError):
    code = "INVALID_ORDER"
    http_status = 422


class InsufficientBalance(AppError):
    code = "INSUFFICIENT_BALANCE"
    http_status = 422


class InsufficientFundsForMinSize(AppError):
    code = "INSUFFICIENT_FUNDS_FOR_MIN_SIZE"
    http_status = 422


class InsufficientShares(AppError):
    code = "INSUFFICIENT_SHARES"
    http_status = 422


class ExchangeError(AppError):
    code = "EXCHANGE_ERROR"
    http_status = 502


class PredictionRejected(AppError):
    code = "PREDICTION_INVALID"
    http_status = 422


class BudgetExceeded(AppError):
    code = "BUDGET_EXCEEDED"
    http_status = 429


class RoleDisabled(AppError):
    code = "LLM_ROLE_DISABLED"
    http_status = 422
