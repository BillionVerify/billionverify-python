"""BillionVerify Python SDK Types."""

from dataclasses import dataclass, field, fields
from typing import Any, Dict, List, Literal, Optional


VerificationStatus = Literal["valid", "invalid", "unknown", "risky", "disposable", "catchall", "role"]
JobStatus = Literal[
    "preparing",
    "pending",
    "parsing",
    "running",
    "processing",
    "merging",
    "paused",
    "completed",
    "completed_with_warning",
    "failed",
    "cancelled",
]
WebhookEvent = Literal[
    "file.completed",
    "file.failed",
    "domain_search.completed",
    "domain_search.batch_completed",
]


@dataclass
class ResponseMetadata:
    """HTTP response metadata useful for audit logs and rate-limit handling."""

    status_code: int
    request_id: Optional[str] = None
    rate_limit_limit: Optional[int] = None
    rate_limit_remaining: Optional[int] = None
    rate_limit_reset: Optional[int] = None
    retry_after: Optional[int] = None


@dataclass
class DomainReputation:
    """MX IP reputation (blacklist) details. Display only: never changes status, score or billing.

    Built with :meth:`from_dict`, which ignores fields this SDK version does not
    know and null values, so the API can add fields without breaking older SDK releases.
    """

    mx_ip: str = ""
    is_listed: bool = False
    blacklists: List[str] = field(default_factory=list)
    checked: bool = False
    # Graded-list hits that do not count as listed (e.g. grey / low reputation).
    advisory: List[str] = field(default_factory=list)
    # Spamhaus DROP match for the MX IP.
    drop_listed: bool = False
    drop_cidr: Optional[str] = None
    drop_sblid: Optional[str] = None
    drop_attribution: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DomainReputation":
        known = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in data.items() if k in known and v is not None}
        return cls(**kwargs)


@dataclass
class DeliverabilityBuckets:
    """Pre-aggregated deliverability buckets of a bulk response or a file job."""

    strict_deliverable: int = 0
    usable_with_catchall: int = 0
    not_deliverable: int = 0
    unknown: int = 0
    anti_verified: int = 0
    transient_failure: int = 0


@dataclass
class VerificationResult:
    """Detailed verification result."""

    email: str
    status: VerificationStatus
    score: float = 0.0
    is_deliverable: bool = False
    is_disposable: bool = False
    is_catchall: bool = False
    is_role: bool = False
    is_free: bool = False
    domain: str = ""
    check_smtp: bool = False
    reason: str = ""
    response_time: int = 0
    credits_used: int = 0
    domain_age: Optional[int] = None
    mx_records: List[str] = field(default_factory=list)
    domain_reputation: Optional[DomainReputation] = None
    domain_suggestion: Optional[str] = None
    has_gravatar: bool = False
    gravatar_url: Optional[str] = None
    smtp_response: Optional[str] = None
    error_message: Optional[str] = None
    response_metadata: Optional[ResponseMetadata] = None
    mx_ip: Optional[str] = None
    mx_asn: Optional[int] = None
    mx_as_org: Optional[str] = None
    smtp_result: Optional[str] = None
    catch_all_evidence: Optional[str] = None
    suggestion: Optional[str] = None
    alias_of: Optional[str] = None
    risk_reasons: List[str] = field(default_factory=list)
    verification_mode: Optional[str] = None
    retryable: bool = False
    smtputf8: bool = False
    retry_after_seconds: Optional[int] = None


@dataclass
class BulkVerificationResult:
    """Result from synchronous bulk verification (one row per address)."""

    email: str
    status: VerificationStatus
    score: float = 0.0
    is_deliverable: bool = False
    is_disposable: bool = False
    is_catchall: bool = False
    is_role: bool = False
    is_free: bool = False
    domain: str = ""
    reason: str = ""
    credits_used: int = 0
    check_smtp: bool = False
    response_time: int = 0
    domain_age: Optional[int] = None
    mx_records: List[str] = field(default_factory=list)
    domain_reputation: Optional[DomainReputation] = None
    domain_suggestion: Optional[str] = None
    smtp_result: Optional[str] = None
    catch_all_evidence: Optional[str] = None
    alias_of: Optional[str] = None
    risk_reasons: List[str] = field(default_factory=list)
    verification_mode: Optional[str] = None
    retryable: bool = False
    smtputf8: bool = False
    retry_after_seconds: Optional[int] = None


@dataclass
class BulkVerifyResponse:
    """Response from synchronous bulk verification."""

    results: List[BulkVerificationResult]
    total_emails: int
    valid_emails: int
    invalid_emails: int
    credits_used: int
    process_time: int
    response_metadata: Optional[ResponseMetadata] = None
    retryable_emails: List[str] = field(default_factory=list)
    deferred_emails: List[str] = field(default_factory=list)
    retry_after_seconds: Optional[int] = None
    deliverability_buckets: Optional[DeliverabilityBuckets] = None


@dataclass
class DisposableCheck:
    """Result of the free disposable-domain lookup."""

    email: str
    domain: str = ""
    is_disposable: bool = False
    checked_at: Optional[str] = None
    response_metadata: Optional[ResponseMetadata] = None


@dataclass
class FileUploadResponse:
    """Response from file upload endpoint."""

    task_id: str
    file_name: str
    file_size: int
    status: str
    message: str
    status_url: str
    created_at: str
    estimated_count: int
    unique_emails: Optional[int] = None
    total_rows: Optional[int] = None
    email_column: Optional[str] = None
    email_column_candidates: List[str] = field(default_factory=list)


@dataclass
class FileTaskStatus:
    """Response from file task status endpoint."""

    task_id: str
    status: JobStatus
    progress: int
    total_emails: int
    processed_emails: int
    valid_emails: int
    invalid_emails: int
    unknown_emails: int
    credits_used: int
    file_name: Optional[str] = None
    risky_emails: int = 0
    disposable_emails: int = 0
    role_emails: int = 0
    catchall_emails: int = 0
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    error_message: Optional[str] = None
    download_url: Optional[str] = None
    direct_download_url: Optional[str] = None
    direct_download_expires_at: Optional[str] = None
    can_pause: bool = False
    can_resume: bool = False
    can_restart: bool = False
    total_chunks: Optional[int] = None
    completed_chunks: Optional[int] = None
    failed_chunks: Optional[int] = None
    unique_emails: Optional[int] = None
    total_rows: Optional[int] = None
    stage: Optional[str] = None
    pending_retry_emails: Optional[int] = None
    email_progress: Optional[int] = None
    chunk_progress: Optional[int] = None
    progress_source: Optional[str] = None
    disposable_charged_emails: Optional[int] = None
    cache_hit_not_charged: Optional[int] = None
    pause_reason: Optional[str] = None
    restart_attempts: Optional[int] = None
    current_attempt: Optional[int] = None
    result_download_available: Optional[bool] = None
    result_download_expires_at: Optional[str] = None
    result_download_unavailable_reason: Optional[str] = None
    capacity_wait: Optional[Dict[str, Any]] = None
    runtime_hints: Optional[Dict[str, Any]] = None
    deliverability_buckets: Optional[DeliverabilityBuckets] = None
    response_metadata: Optional[ResponseMetadata] = None


@dataclass
class FileJobListItem:
    """One job in ``GET /v1/verify/file``: a subset of ``FileTaskStatus``."""

    task_id: str
    status: JobStatus
    file_name: Optional[str] = None
    progress: int = 0
    total_emails: int = 0
    processed_emails: int = 0
    valid_emails: int = 0
    invalid_emails: int = 0
    role_emails: int = 0
    catchall_emails: int = 0
    unknown_emails: int = 0
    risky_emails: int = 0
    disposable_emails: int = 0
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    error_message: Optional[str] = None
    result_download_available: Optional[bool] = None
    download_url: Optional[str] = None


@dataclass
class FileJobPage:
    """One page of file jobs, newest first."""

    items: List[FileJobListItem] = field(default_factory=list)
    has_more: bool = False
    next_cursor: Optional[str] = None
    response_metadata: Optional[ResponseMetadata] = None


@dataclass
class CreditsResponse:
    """Response from credits endpoint."""

    account_id: str
    api_key_id: str
    api_key_name: str
    credits_balance: int
    credits_consumed: int
    credits_added: int
    last_updated: str


@dataclass
class Webhook:
    """Webhook configuration."""

    id: str
    url: str
    events: List[WebhookEvent]
    secret: Optional[str]
    is_active: bool
    created_at: str
    updated_at: str
    last_delivery_status: Optional[str] = None
    last_delivery_at: Optional[str] = None
    last_error: Optional[str] = None


@dataclass
class HealthCheckResponse:
    """Response from health check endpoint."""

    status: str
    version: Optional[str] = None
    time: Optional[int] = None


@dataclass
class DomainSearchCreated:
    """A domain search that was accepted. Poll it with ``get_domain_search``."""

    search_id: str
    status: str
    domain: str = ""
    credits_reserved: int = 0
    status_url: Optional[str] = None
    response_metadata: Optional[ResponseMetadata] = None


@dataclass
class DomainSearchStatus:
    """A domain search's state. ``result`` (emails, crawl_report, warnings) is set once it finished."""

    search_id: str
    status: str
    domain: str = ""
    credits_charged: int = 0
    result: Optional[Dict[str, Any]] = None
    response_metadata: Optional[ResponseMetadata] = None


@dataclass
class DomainSearchBatchCreated:
    """A batch domain search that was accepted."""

    batch_id: str
    status: str
    total_rows: int = 0
    unique_domains: int = 0
    max_emails: Optional[int] = None
    include_role_based: Optional[bool] = None
    max_pages: Optional[int] = None
    status_url: Optional[str] = None
    results_url: Optional[str] = None
    response_metadata: Optional[ResponseMetadata] = None


@dataclass
class DomainSearchBatchProgress:
    """Progress counters of a batch domain search."""

    total_rows: int = 0
    processed: int = 0
    found: int = 0
    emails_returned: int = 0
    unique_domains: int = 0


@dataclass
class DomainSearchBatchStatus:
    """A batch domain search's state; ``credits_charged`` grows as rows settle."""

    batch_id: str
    status: str
    max_emails: Optional[int] = None
    max_pages: Optional[int] = None
    progress: Optional[DomainSearchBatchProgress] = None
    credits_charged: int = 0
    response_metadata: Optional[ResponseMetadata] = None


@dataclass
class DomainSearchBatchPage:
    """One page of batch domain searches."""

    items: List[Dict[str, Any]] = field(default_factory=list)
    has_more: bool = False
    next_cursor: Optional[str] = None
    response_metadata: Optional[ResponseMetadata] = None
