from typing import Any


class AppException(Exception):
    """Base exception for application-level errors."""

    def __init__(
        self,
        message: str = "Something went wrong",
        code: str = "APPLICATION_ERROR",
        status_code: int = 400,
        details: Any = None,
    ):
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details

        super().__init__(message)


class BadRequestException(AppException):
    def __init__(self, message="Bad request", details=None):
        super().__init__(
            message=message,
            code="BAD_REQUEST",
            status_code=400,
            details=details,
        )


class ForbiddenException(AppException):
    def __init__(self, message="You don't have permission"):
        super().__init__(
            message=message,
            code="FORBIDDEN",
            status_code=403,
        )


class NotFoundException(AppException):
    def __init__(self, message="Resource not found"):
        super().__init__(
            message=message,
            code="NOT_FOUND",
            status_code=404,
        )


class ConflictException(AppException):
    def __init__(self, message="Resource already exists"):
        super().__init__(
            message=message,
            code="CONFLICT",
            status_code=409,
        )


class RateLimitException(AppException):
    def __init__(self, message="Too many requests"):
        super().__init__(
            message=message,
            code="RATE_LIMIT_EXCEEDED",
            status_code=429,
        )


class ExternalServiceException(AppException):
    def __init__(self, message="External service unavailable"):
        super().__init__(
            message=message,
            code="EXTERNAL_SERVICE_ERROR",
            status_code=502,
        )


class UnauthorizedException(AppException):
    """401 - missing, invalid or expired credentials."""

    def __init__(
        self, message: str = "Authentication required", details: dict | None = None
    ) -> None:
        super().__init__(
            message=message,
            code="UNAUTHORIZED",
            status_code=401,
            details=details,
        )


class TokenEncryptionError(Exception):
    """Never includes token or ciphertext data."""


class LoginSetupUnavailable(Exception):
    """The requested login setup cannot be used."""

    def __init__(
        self,
        public_message: str,
        status_code: int,
    ) -> None:
        super().__init__(public_message)
        self.public_message = public_message
        self.status_code = status_code


class SubscriptionRequiredException(AppException):
    def __init__(
        self,
        message: str = "An active subscription is required to perform this action",
        details: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="SUBSCRIPTION_INACTIVE",
            status_code=403,
            details=details,
        )


class FeatureNotAllowedException(AppException):
    def __init__(
        self,
        message: str = "This feature is not enabled for your current plan",
        details: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="FEATURE_NOT_ENABLED",
            status_code=403,
            details=details,
        )


class QuotaExceededException(AppException):
    def __init__(
        self,
        message: str = "Quota exceeded for this feature",
        details: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="QUOTA_EXCEEDED",
            status_code=403,
            details=details,
        )


class InvalidStateTransitionException(AppException):
    def __init__(
        self,
        message: str = "Invalid billing state transition",
        details: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="INVALID_STATE_TRANSITION",
            status_code=409,
            details=details,
        )


class PaymentProviderException(AppException):
    def __init__(
        self,
        message: str = "Payment provider operation failed",
        details: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="PAYMENT_PROVIDER_ERROR",
            status_code=502,
            details=details,
        )


class WebhookSignatureException(AppException):
    def __init__(
        self,
        message: str = "Invalid webhook signature",
        details: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="INVALID_WEBHOOK_SIGNATURE",
            status_code=403,
            details=details,
        )
