"""Shared error types with stable codes."""


class ReceiptlarkError(Exception):
    exit_code = 1

    def __init__(self, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class DomainError(ReceiptlarkError):
    exit_code = 1


class StorageError(ReceiptlarkError):
    exit_code = 3
