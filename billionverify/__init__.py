"""BillionVerify Python SDK - Official SDK for BillionVerify email verification API."""

from .client import AsyncBillionVerify, BillionVerify, verify_webhook_delivery
from .exceptions import (
    AuthenticationError,
    BillionVerifyError,
    InsufficientCreditsError,
    NotFoundError,
    RateLimitError,
    TimeoutError,
    ValidationError,
)
from .types import (
    BulkVerificationResult,
    BulkVerifyResponse,
    CreditsResponse,
    DeliverabilityBuckets,
    DisposableCheck,
    DomainReputation,
    DomainSearchBatchCreated,
    DomainSearchBatchPage,
    DomainSearchBatchProgress,
    DomainSearchBatchStatus,
    DomainSearchCreated,
    DomainSearchStatus,
    FileJobListItem,
    FileJobPage,
    FileTaskStatus,
    FileUploadResponse,
    HealthCheckResponse,
    JobStatus,
    ResponseMetadata,
    VerificationResult,
    VerificationStatus,
    Webhook,
    WebhookEvent,
)

__version__ = "1.4.0"

__all__ = [
    # Clients
    "BillionVerify",
    "AsyncBillionVerify",
    # Types
    "VerificationResult",
    "VerificationStatus",
    "ResponseMetadata",
    "BulkVerificationResult",
    "BulkVerifyResponse",
    "FileUploadResponse",
    "FileTaskStatus",
    "FileJobListItem",
    "FileJobPage",
    "CreditsResponse",
    "HealthCheckResponse",
    "DomainReputation",
    "DeliverabilityBuckets",
    "DisposableCheck",
    "DomainSearchCreated",
    "DomainSearchStatus",
    "DomainSearchBatchCreated",
    "DomainSearchBatchProgress",
    "DomainSearchBatchStatus",
    "DomainSearchBatchPage",
    # Helpers
    "verify_webhook_delivery",
    "JobStatus",
    "Webhook",
    "WebhookEvent",
    # Exceptions
    "BillionVerifyError",
    "AuthenticationError",
    "RateLimitError",
    "ValidationError",
    "InsufficientCreditsError",
    "NotFoundError",
    "TimeoutError",
]
