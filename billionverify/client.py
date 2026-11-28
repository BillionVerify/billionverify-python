"""BillionVerify Python SDK Client."""

import asyncio
import hashlib
import hmac
import json as jsonlib
import mimetypes
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Union
from urllib.parse import quote

import httpx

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
    ResponseMetadata,
    VerificationResult,
    Webhook,
    WebhookEvent,
)

DEFAULT_BASE_URL = "https://api.billionverify.com/v1"
DEFAULT_TIMEOUT = 30.0
DEFAULT_RETRIES = 3
# HTTP connection-pool ceiling. This caps how many requests can be in flight
# at once; the caller controls it via the `max_connections` client argument.
DEFAULT_MAX_CONNECTIONS = 100
SDK_VERSION = "1.4.0"

MAX_BATCH_EMAILS = 50
MAX_REDIRECTS = 5
RETRYABLE_STATUSES = (429, 500, 502, 503)
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# A file job in one of these states will not move on by itself.
FILE_JOB_DONE = ("completed", "completed_with_warning", "failed", "cancelled", "paused")
DOMAIN_SEARCH_DONE = ("completed", "completed_with_warning", "failed")
WEBHOOK_TOLERANCE_SECONDS = 300
_RESULT_FILTERS = ("valid", "invalid", "catchall", "role", "unknown", "disposable", "risky")
_URL_QUERY = re.compile(r"(https?://[^\s?#'\"<>)]+)[?#][^\s'\"<>)]*")


def _scrub(text: Any) -> str:
    """Drop the query string and fragment of every URL in ``text``.

    Result files are served from pre-signed URLs whose query holds the signature;
    it must not end up in error messages or logs.
    """
    return _URL_QUERY.sub(r"\1", str(text))


def _parse_str_header(value: Any) -> Optional[str]:
    if isinstance(value, str) and value:
        return value
    return None


def _parse_int_header(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    if not isinstance(value, (str, int)):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _response_metadata(response: httpx.Response) -> ResponseMetadata:
    return ResponseMetadata(
        status_code=response.status_code,
        request_id=_parse_str_header(response.headers.get("X-Request-ID")),
        rate_limit_limit=_parse_int_header(response.headers.get("X-RateLimit-Limit")),
        rate_limit_remaining=_parse_int_header(response.headers.get("X-RateLimit-Remaining")),
        rate_limit_reset=_parse_int_header(response.headers.get("X-RateLimit-Reset")),
        retry_after=_parse_int_header(response.headers.get("Retry-After")),
    )


def _metadata_status(metadata: Optional[ResponseMetadata]) -> int:
    return metadata.status_code if metadata else 0


def _ensure_dict(
    data: Any,
    endpoint: str,
    metadata: Optional[ResponseMetadata],
) -> Dict[str, Any]:
    """Validate that an API response payload is a non-null object.

    Raises BillionVerifyError with EMPTY_RESPONSE / INVALID_RESPONSE so callers
    never see raw KeyError/TypeError from a malformed server reply.
    """
    if data is None:
        raise BillionVerifyError(
            f"empty response from {endpoint}",
            "EMPTY_RESPONSE",
            _metadata_status(metadata),
            response_metadata=metadata,
        )
    if not isinstance(data, dict):
        raise BillionVerifyError(
            f"unexpected response type from {endpoint}: expected object, got {type(data).__name__}",
            "INVALID_RESPONSE",
            _metadata_status(metadata),
            response_metadata=metadata,
        )
    return data


def _ensure_list(
    data: Any,
    endpoint: str,
    metadata: Optional[ResponseMetadata],
) -> List[Any]:
    """Validate that an API response payload is a non-null list."""
    if data is None:
        raise BillionVerifyError(
            f"empty response from {endpoint}",
            "EMPTY_RESPONSE",
            _metadata_status(metadata),
            response_metadata=metadata,
        )
    if not isinstance(data, list):
        raise BillionVerifyError(
            f"unexpected response type from {endpoint}: expected array, got {type(data).__name__}",
            "INVALID_RESPONSE",
            _metadata_status(metadata),
            response_metadata=metadata,
        )
    return data


def _raise_typed_error(response: httpx.Response, metadata: ResponseMetadata) -> None:
    """Map an error response to the right typed exception. Always raises.

    Does not retry — callers decide whether to retry before invoking this.
    """
    message, code, details = _decode_error_envelope(response)
    status = response.status_code
    if status == 401:
        raise AuthenticationError(message, response_metadata=metadata)
    if status == 402:
        raise InsufficientCreditsError(message, response_metadata=metadata)
    if status == 404:
        raise NotFoundError(message, response_metadata=metadata)
    if status == 429:
        raise RateLimitError(message, metadata.retry_after or 0, response_metadata=metadata)
    if status == 400:
        raise ValidationError(message, details, response_metadata=metadata)
    raise BillionVerifyError(message, code, status, details, response_metadata=metadata)


def _decode_error_envelope(response: httpx.Response) -> "tuple[str, str, Optional[str]]":
    """Best-effort decode of an error response into (message, code, details).

    Never raises: malformed or empty error bodies fall back to the status reason.
    """
    try:
        body = response.json()
    except Exception:
        return response.reason_phrase, "UNKNOWN_ERROR", None
    if not isinstance(body, dict):
        return response.reason_phrase, "UNKNOWN_ERROR", None
    error = body.get("error")
    if not isinstance(error, dict):
        message = body.get("message")
        return (message if isinstance(message, str) and message else response.reason_phrase), "UNKNOWN_ERROR", None
    return (
        error.get("message", response.reason_phrase),
        error.get("code", "UNKNOWN_ERROR"),
        error.get("details"),
    )


def _decode_success_body(
    response: httpx.Response,
    endpoint: str,
    metadata: ResponseMetadata,
) -> Any:
    """Decode a 2xx response body into the envelope's ``data`` payload.

    Empty bodies become ``None``. Non-JSON bodies raise INVALID_RESPONSE so the
    caller never sees a raw JSONDecodeError. A non-dict top-level value is
    returned as-is (callers validate shape themselves).
    """
    body = response.content
    if not body:
        return None
    try:
        result = response.json()
    except ValueError as exc:
        raise BillionVerifyError(
            f"invalid JSON in response from {endpoint}: {exc}",
            "INVALID_RESPONSE",
            metadata.status_code,
            details=str(exc),
            response_metadata=metadata,
        ) from exc
    if isinstance(result, dict) and "data" in result:
        return result["data"]
    return result


@contextmanager
def _parsing(endpoint: str, metadata: Optional[ResponseMetadata]) -> Iterator[None]:
    """Translate dataclass/field-access errors into typed INVALID_RESPONSE."""
    try:
        yield
    except BillionVerifyError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise BillionVerifyError(
            f"malformed response from {endpoint}: {exc}",
            "INVALID_RESPONSE",
            _metadata_status(metadata),
            details=str(exc),
            response_metadata=metadata,
        ) from exc


def _clean(values: Dict[str, Any]) -> Dict[str, Any]:
    """Drop the options that were not given, so the server default applies."""
    return {k: v for k, v in values.items() if v is not None}


def _form(values: Dict[str, Any]) -> Dict[str, str]:
    """Multipart form fields: booleans as true/false, everything else as text."""
    out: Dict[str, str] = {}
    for key, value in values.items():
        if value is None:
            continue
        out[key] = str(value).lower() if isinstance(value, bool) else str(value)
    return out


def _path_id(value: Any) -> str:
    text = str(value) if value is not None else ""
    if not text:
        raise ValidationError("id is required")
    return quote(text, safe="")


def _check_max_emails(value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 200:
        raise ValidationError("max_emails must be an integer between 1 and 200")


def _same_origin(a: httpx.URL, b: httpx.URL) -> bool:
    defaults = {"http": 80, "https": 443}
    return (
        a.scheme == b.scheme
        and a.host == b.host
        and (a.port or defaults.get(a.scheme)) == (b.port or defaults.get(b.scheme))
    )


def _open_upload(file_path: Any, field_name: str = "file") -> "tuple[Any, Dict[str, Any]]":
    path = Path(file_path)
    if not path.exists():
        raise ValidationError(f"File not found: {file_path}")
    mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    handle = open(path, "rb")
    return handle, {field_name: (path.name, handle, mime_type)}


def _bool(value: Any) -> bool:
    return bool(value) if value is not None else False


def _parse_reputation(value: Any) -> Optional[DomainReputation]:
    if not isinstance(value, dict):
        return None
    return DomainReputation.from_dict(value)


def _parse_buckets(value: Any) -> Optional[DeliverabilityBuckets]:
    if not isinstance(value, dict):
        return None
    return DeliverabilityBuckets(
        strict_deliverable=value.get("strict_deliverable") or 0,
        usable_with_catchall=value.get("usable_with_catchall") or 0,
        not_deliverable=value.get("not_deliverable") or 0,
        unknown=value.get("unknown") or 0,
        anti_verified=value.get("anti_verified") or 0,
        transient_failure=value.get("transient_failure") or 0,
    )


def _parse_verification_result(data: Dict[str, Any], metadata: Optional[ResponseMetadata]) -> VerificationResult:
    return VerificationResult(
        email=data["email"],
        status=data["status"],
        score=data.get("score") or 0.0,
        is_deliverable=_bool(data.get("is_deliverable")),
        is_disposable=_bool(data.get("is_disposable")),
        is_catchall=_bool(data.get("is_catchall")),
        is_role=_bool(data.get("is_role")),
        is_free=_bool(data.get("is_free")),
        domain=data.get("domain") or "",
        check_smtp=_bool(data.get("check_smtp")),
        reason=data.get("reason") or "",
        response_time=data.get("response_time") or 0,
        credits_used=data.get("credits_used") or 0,
        domain_age=data.get("domain_age"),
        mx_records=list(data.get("mx_records") or []),
        domain_reputation=_parse_reputation(data.get("domain_reputation")),
        domain_suggestion=data.get("domain_suggestion"),
        has_gravatar=_bool(data.get("has_gravatar")),
        gravatar_url=data.get("gravatar_url"),
        smtp_response=data.get("smtp_response"),
        error_message=data.get("error_message"),
        response_metadata=metadata,
        mx_ip=data.get("mx_ip"),
        mx_asn=data.get("mx_asn"),
        mx_as_org=data.get("mx_as_org"),
        smtp_result=data.get("smtp_result"),
        catch_all_evidence=data.get("catch_all_evidence"),
        suggestion=data.get("suggestion"),
        alias_of=data.get("alias_of"),
        risk_reasons=list(data.get("risk_reasons") or []),
        verification_mode=data.get("verification_mode"),
        retryable=_bool(data.get("retryable")),
        smtputf8=_bool(data.get("smtputf8")),
        retry_after_seconds=data.get("retry_after_seconds"),
    )


def _parse_bulk_result(item: Dict[str, Any]) -> BulkVerificationResult:
    return BulkVerificationResult(
        email=item["email"],
        status=item["status"],
        score=item.get("score") or 0.0,
        is_deliverable=_bool(item.get("is_deliverable")),
        is_disposable=_bool(item.get("is_disposable")),
        is_catchall=_bool(item.get("is_catchall")),
        is_role=_bool(item.get("is_role")),
        is_free=_bool(item.get("is_free")),
        domain=item.get("domain") or "",
        reason=item.get("reason") or "",
        credits_used=item.get("credits_used") or 0,
        check_smtp=_bool(item.get("check_smtp")),
        response_time=item.get("response_time") or 0,
        domain_age=item.get("domain_age"),
        mx_records=list(item.get("mx_records") or []),
        domain_reputation=_parse_reputation(item.get("domain_reputation")),
        domain_suggestion=item.get("domain_suggestion"),
        smtp_result=item.get("smtp_result"),
        catch_all_evidence=item.get("catch_all_evidence"),
        alias_of=item.get("alias_of"),
        risk_reasons=list(item.get("risk_reasons") or []),
        verification_mode=item.get("verification_mode"),
        retryable=_bool(item.get("retryable")),
        smtputf8=_bool(item.get("smtputf8")),
        retry_after_seconds=item.get("retry_after_seconds"),
    )


def _parse_bulk_response(data: Dict[str, Any], metadata: Optional[ResponseMetadata]) -> BulkVerifyResponse:
    return BulkVerifyResponse(
        results=[_parse_bulk_result(item) for item in data["results"]],
        total_emails=data["total_emails"],
        valid_emails=data["valid_emails"],
        invalid_emails=data["invalid_emails"],
        credits_used=data["credits_used"],
        process_time=data["process_time"],
        response_metadata=metadata,
        retryable_emails=list(data.get("retryable_emails") or []),
        deferred_emails=list(data.get("deferred_emails") or []),
        retry_after_seconds=data.get("retry_after_seconds"),
        deliverability_buckets=_parse_buckets(data.get("deliverability_buckets")),
    )


def _parse_file_task_status(data: Dict[str, Any], metadata: Optional[ResponseMetadata] = None) -> FileTaskStatus:
    """Parse file task status response into FileTaskStatus."""
    return FileTaskStatus(
        task_id=data["task_id"],
        status=data["status"],
        progress=data.get("progress", 0),
        total_emails=data.get("total_emails", 0),
        processed_emails=data.get("processed_emails", 0),
        valid_emails=data.get("valid_emails", 0),
        invalid_emails=data.get("invalid_emails", 0),
        unknown_emails=data.get("unknown_emails", 0),
        credits_used=data.get("credits_used", 0),
        file_name=data.get("file_name"),
        risky_emails=data.get("risky_emails", 0),
        disposable_emails=data.get("disposable_emails", 0),
        role_emails=data.get("role_emails", 0),
        catchall_emails=data.get("catchall_emails", 0),
        started_at=data.get("started_at"),
        completed_at=data.get("completed_at"),
        error_message=data.get("error_message"),
        download_url=data.get("download_url"),
        direct_download_url=data.get("direct_download_url"),
        direct_download_expires_at=data.get("direct_download_expires_at"),
        can_pause=_bool(data.get("can_pause")),
        can_resume=_bool(data.get("can_resume")),
        can_restart=_bool(data.get("can_restart")),
        total_chunks=data.get("total_chunks"),
        completed_chunks=data.get("completed_chunks"),
        failed_chunks=data.get("failed_chunks"),
        unique_emails=data.get("unique_emails"),
        total_rows=data.get("total_rows"),
        stage=data.get("stage"),
        pending_retry_emails=data.get("pending_retry_emails"),
        email_progress=data.get("email_progress"),
        chunk_progress=data.get("chunk_progress"),
        progress_source=data.get("progress_source"),
        disposable_charged_emails=data.get("disposable_charged_emails"),
        cache_hit_not_charged=data.get("cache_hit_not_charged"),
        pause_reason=data.get("pause_reason"),
        restart_attempts=data.get("restart_attempts"),
        current_attempt=data.get("current_attempt"),
        result_download_available=data.get("result_download_available"),
        result_download_expires_at=data.get("result_download_expires_at"),
        result_download_unavailable_reason=data.get("result_download_unavailable_reason"),
        capacity_wait=data.get("capacity_wait"),
        runtime_hints=data.get("runtime_hints"),
        deliverability_buckets=_parse_buckets(data.get("deliverability_buckets")),
        response_metadata=metadata,
    )


def _parse_file_job_page(data: Dict[str, Any], metadata: Optional[ResponseMetadata]) -> FileJobPage:
    """Parse ``GET /v1/verify/file`` into FileJobPage."""
    items = []
    for item in data.get("items") or []:
        items.append(
            FileJobListItem(
                task_id=item["task_id"],
                status=item["status"],
                file_name=item.get("file_name"),
                progress=item.get("progress") or 0,
                total_emails=item.get("total_emails") or 0,
                processed_emails=item.get("processed_emails") or 0,
                valid_emails=item.get("valid_emails") or 0,
                invalid_emails=item.get("invalid_emails") or 0,
                role_emails=item.get("role_emails") or 0,
                catchall_emails=item.get("catchall_emails") or 0,
                unknown_emails=item.get("unknown_emails") or 0,
                risky_emails=item.get("risky_emails") or 0,
                disposable_emails=item.get("disposable_emails") or 0,
                started_at=item.get("started_at"),
                completed_at=item.get("completed_at"),
                error_message=item.get("error_message"),
                result_download_available=item.get("result_download_available"),
                download_url=item.get("download_url"),
            )
        )
    return FileJobPage(
        items=items,
        has_more=_bool(data.get("has_more")),
        next_cursor=data.get("next_cursor") or None,
        response_metadata=metadata,
    )


def _parse_upload(data: Dict[str, Any]) -> FileUploadResponse:
    return FileUploadResponse(
        task_id=data["task_id"],
        file_name=data["file_name"],
        file_size=data["file_size"],
        status=data["status"],
        message=data["message"],
        status_url=data["status_url"],
        created_at=data["created_at"],
        estimated_count=data["estimated_count"],
        unique_emails=data.get("unique_emails"),
        total_rows=data.get("total_rows"),
        email_column=data.get("email_column"),
        email_column_candidates=list(data.get("email_column_candidates") or []),
    )


def _parse_webhook(item: Dict[str, Any]) -> Webhook:
    return Webhook(
        id=item["id"],
        url=item["url"],
        events=item["events"],
        secret=item.get("secret"),
        is_active=item["is_active"],
        created_at=item["created_at"],
        updated_at=item["updated_at"],
        last_delivery_status=item.get("last_delivery_status"),
        last_delivery_at=item.get("last_delivery_at"),
        last_error=item.get("last_error"),
    )


def _webhook_items(raw: Any, metadata: Optional[ResponseMetadata]) -> List[Any]:
    """The API answers ``{"webhooks": [...], "total": n}``; a bare list is accepted too."""
    if isinstance(raw, dict) and isinstance(raw.get("webhooks"), list):
        return list(raw["webhooks"])
    return _ensure_list(raw, "/webhooks", metadata)


def verify_webhook_delivery(
    payload: Union[str, bytes],
    signature: str,
    timestamp: Union[str, int],
    secret: str,
    tolerance: int = WEBHOOK_TOLERANCE_SECONDS,
    now: Optional[float] = None,
) -> bool:
    """Verify a webhook delivery.

    A delivery carries ``X-Webhook-Signature: sha256=<hex>`` and
    ``X-Webhook-Timestamp``. The signature is an HMAC-SHA256, keyed with the
    webhook secret, over ``"<timestamp>.<raw body>"``.

    Args:
        payload: The raw request body, exactly as received.
        signature: The ``X-Webhook-Signature`` header.
        timestamp: The ``X-Webhook-Timestamp`` header (Unix seconds).
        secret: The secret returned when the webhook was created.
        tolerance: Largest accepted age in seconds, in either direction
            (default 300). ``0`` turns the time check off.
        now: Current Unix time (for tests).

    Returns:
        True when the signature matches and the timestamp is inside the tolerance.
        Never raises: malformed input, a blank secret or an out-of-range
        timestamp all return False.
    """
    if not isinstance(secret, str) or not secret.strip():
        return False
    if not isinstance(signature, str) or payload is None or timestamp is None:
        return False
    stamp = str(timestamp).strip()
    # Digits only, at most 15 of them: rejects signs, decimals, exponents and absurd values.
    if not stamp.isascii() or not stamp.isdigit() or len(stamp) > 15:
        return False
    if tolerance and tolerance > 0:
        current = time.time() if now is None else now
        if abs(current - int(stamp)) > tolerance:
            return False
    body = payload.encode() if isinstance(payload, str) else bytes(payload)
    signed = f"{timestamp}.".encode() + body
    expected = "sha256=" + hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    given = signature.strip()
    if not given.startswith("sha256="):
        given = "sha256=" + given
    return hmac.compare_digest(given.encode(), expected.encode())


def _verify_webhook_signature(payload: str, signature: str, secret: str) -> bool:
    if not isinstance(secret, str) or not secret.strip():
        return False
    expected = f"sha256={hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()}"
    return hmac.compare_digest(signature, expected)


def _parse_disposable(data: Dict[str, Any], metadata: Optional[ResponseMetadata]) -> DisposableCheck:
    return DisposableCheck(
        email=data["email"],
        domain=data.get("domain") or "",
        is_disposable=_bool(data.get("is_disposable")),
        checked_at=data.get("checked_at"),
        response_metadata=metadata,
    )


class BillionVerify:
    """BillionVerify API Client."""

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
    ) -> None:
        """Initialize the BillionVerify client.

        Args:
            api_key: Your BillionVerify API key.
            base_url: API base URL (default: https://api.billionverify.com/v1).
            timeout: Request timeout in seconds (default: 30).
            retries: Total attempts for 429/500/502/503 responses (default: 3).
            max_connections: Max concurrent HTTP connections in the pool
                (default: 100). The caller owns its concurrency ceiling; raise
                this to verify more emails in parallel without requests
                queueing inside the HTTP client.
        """
        if not api_key:
            raise AuthenticationError("API key is required")

        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.max_connections = max_connections
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            limits=httpx.Limits(
                max_connections=max_connections,
                max_keepalive_connections=max_connections,
            ),
            headers={
                "BV-API-KEY": self.api_key,
                "Content-Type": "application/json",
                "User-Agent": f"billionverify-python/{SDK_VERSION}",
            },
        )

    def __enter__(self) -> "BillionVerify":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the HTTP client."""
        self._client.close()

    def _send(
        self,
        method: str,
        path: str,
        json: Optional[Dict[str, Any]],
        params: Optional[Dict[str, Any]],
        files: Optional[Dict[str, Any]],
        request_timeout: float,
        skip_auth: bool,
    ) -> httpx.Response:
        if files:
            # For file uploads, use a standalone request to avoid the client's
            # default Content-Type: application/json which prevents multipart encoding
            for _name, part in files.items():
                part[1].seek(0)  # a retry must send the whole file again
            upload_headers = {"BV-API-KEY": self.api_key, "User-Agent": f"billionverify-python/{SDK_VERSION}"}
            return httpx.request(
                method=method,
                url=f"{self.base_url}{path}",
                files=files,
                data=json,  # Form data for multipart
                headers=upload_headers,
                timeout=request_timeout,
            )
        if skip_auth:
            return httpx.request(
                method=method,
                url=f"{self.base_url}{path}",
                json=json,
                params=params,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": f"billionverify-python/{SDK_VERSION}",
                },
                timeout=request_timeout,
            )
        return self._client.request(
            method=method,
            url=path,
            json=json,
            params=params,
            timeout=request_timeout,
        )

    def _request(
        self,
        method: str,
        path: str,
        json: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        attempt: int = 1,
        files: Optional[Dict[str, Any]] = None,
        custom_timeout: Optional[float] = None,
        skip_auth: bool = False,
    ) -> "tuple[Any, ResponseMetadata]":
        """Make an HTTP request to the API.

        Always returns ``(data, metadata)``. ``data`` is ``None`` for 204 and for
        success responses whose body is empty or whose envelope ``data`` field is
        null; callers that require a payload should validate it with
        :func:`_ensure_dict` or :func:`_ensure_list`.

        Responses with status 429, 500, 502 and 503 are retried while
        ``attempt < self.retries``.
        """
        request_timeout = custom_timeout if custom_timeout else self.timeout
        while True:
            try:
                response = self._send(method, path, json, params, files, request_timeout, skip_auth)
            except httpx.TimeoutException as e:
                raise TimeoutError(f"Request timed out: {_scrub(e)}") from e
            except httpx.RequestError as e:
                raise BillionVerifyError(f"Network error: {_scrub(e)}", "NETWORK_ERROR", 0) from e

            metadata = _response_metadata(response)

            if response.status_code == 204:
                return None, metadata

            if response.is_success:
                return _decode_success_body(response, path, metadata), metadata

            if attempt < self.retries and response.status_code in RETRYABLE_STATUSES:
                backoff = (
                    metadata.retry_after if response.status_code == 429 and metadata.retry_after else (2 ** attempt)
                )
                time.sleep(backoff)
                attempt += 1
                continue

            _raise_typed_error(response, metadata)

    def _send_raw(
        self,
        url: str,
        params: Optional[Dict[str, Any]],
        with_key: bool,
        request_timeout: float,
    ) -> httpx.Response:
        if with_key:
            return self._client.request(
                method="GET",
                url=url,
                params=params,
                timeout=request_timeout,
                follow_redirects=False,
            )
        # Another host (the pre-signed storage URL): no API key, no client headers.
        return httpx.request(
            method="GET",
            url=url,
            headers={"User-Agent": f"billionverify-python/{SDK_VERSION}"},
            timeout=request_timeout,
            follow_redirects=False,
        )

    def _request_raw(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        custom_timeout: Optional[float] = None,
    ) -> httpx.Response:
        """Make a GET request and return the raw response (for file downloads).

        Redirects are followed here, not by httpx, so the API key is only sent to
        the API's own origin. Each request has its own retry loop because the
        parsed-body retry path in ``_request`` cannot return an ``httpx.Response``.
        """
        base = httpx.URL(self.base_url)
        request_timeout = custom_timeout or self.timeout
        url = path
        current_params = params
        with_key = True
        for hop in range(MAX_REDIRECTS + 1):
            response = None
            for attempt in range(1, self.retries + 1):
                try:
                    response = self._send_raw(url, current_params, with_key, request_timeout)
                except httpx.TimeoutException as e:
                    raise TimeoutError(f"Request timed out: {_scrub(e)}") from (e if with_key else None)
                except httpx.RequestError as e:
                    raise BillionVerifyError(
                        f"Network error: {_scrub(e)}", "NETWORK_ERROR", 0
                    ) from (e if with_key else None)

                if response.is_success:
                    return response

                metadata = _response_metadata(response)
                status = response.status_code
                if attempt < self.retries and status in RETRYABLE_STATUSES:
                    backoff = metadata.retry_after if status == 429 and metadata.retry_after else (2 ** attempt)
                    time.sleep(backoff)
                    continue
                break

            assert response is not None
            location = response.headers.get("Location")
            if response.status_code in REDIRECT_STATUSES and location:
                target = response.request.url.join(location)
                with_key = with_key and _same_origin(target, base)
                url = str(target)
                current_params = None
                continue
            _raise_typed_error(response, _response_metadata(response))
        raise BillionVerifyError("Too many redirects", "TOO_MANY_REDIRECTS", 0)

    def health_check(self) -> HealthCheckResponse:
        """Check API health status (no authentication required).

        Returns:
            HealthCheckResponse with status information.
        """
        # Health check is at the root, not under /v1. Strip only the trailing
        # /v1 so custom base URLs that happen to contain "/v1" elsewhere
        # (e.g. https://host/v1.proxy/v1) aren't mangled.
        base_without_version = self.base_url.rsplit("/v1", 1)[0] if self.base_url.endswith("/v1") else self.base_url
        try:
            response = httpx.get(
                f"{base_without_version}/health",
                timeout=self.timeout,
            )
        except httpx.RequestError as e:
            raise BillionVerifyError(f"Network error: {_scrub(e)}", "NETWORK_ERROR", 0) from e

        metadata = _response_metadata(response)
        if not response.is_success:
            raise BillionVerifyError(
                "Health check failed", "HEALTH_CHECK_FAILED", response.status_code, response_metadata=metadata
            )
        data = _ensure_dict(_decode_success_body(response, "/health", metadata), "/health", metadata)
        with _parsing("/health", metadata):
            return HealthCheckResponse(
                status=data["status"],
                version=data.get("version"),
                time=data.get("time"),
            )

    def verify(
        self,
        email: str,
        check_smtp: Optional[bool] = None,
        force_refresh: bool = False,
        include_domain_reputation: bool = False,
    ) -> VerificationResult:
        """Verify a single email address.

        Args:
            email: The email address to verify.
            check_smtp: Force SMTP verification on or off. Left as None it is not
                sent and the server default applies (SMTP on in production).
            force_refresh: Bypass cached results and force live verification (default: False).
            include_domain_reputation: Include domain reputation details (default: False).

        Returns:
            VerificationResult with verification results.
        """
        payload = _clean(
            {
                "email": email,
                "check_smtp": check_smtp,
                "force_refresh": force_refresh,
                "include_domain_reputation": include_domain_reputation,
            }
        )

        raw, metadata = self._request("POST", "/verify/single", json=payload)
        data = _ensure_dict(raw, "/verify/single", metadata)

        with _parsing("/verify/single", metadata):
            return _parse_verification_result(data, metadata)

    def verify_bulk(
        self,
        emails: List[str],
        check_smtp: Optional[bool] = None,
        force_refresh: Optional[bool] = None,
        include_domain_reputation: Optional[bool] = None,
    ) -> BulkVerifyResponse:
        """Verify up to 50 email addresses in one synchronous request.

        Args:
            emails: List of email addresses to verify (max 50).
            check_smtp: Force SMTP verification on or off (None: server default).
            force_refresh: Bypass cached results for every address.
            include_domain_reputation: Also fetch the MX IP reputation for cached results.

        Returns:
            BulkVerifyResponse with verification results.
        """
        if len(emails) > MAX_BATCH_EMAILS:
            raise ValidationError("Maximum 50 emails per bulk request")

        payload = _clean(
            {
                "emails": emails,
                "check_smtp": check_smtp,
                "force_refresh": force_refresh,
                "include_domain_reputation": include_domain_reputation,
            }
        )

        raw, metadata = self._request("POST", "/verify/bulk", json=payload)
        data = _ensure_dict(raw, "/verify/bulk", metadata)

        with _parsing("/verify/bulk", metadata):
            return _parse_bulk_response(data, metadata)

    def check_disposable(self, email: str) -> DisposableCheck:
        """Free lookup against the disposable-domain table (POST). Uses no credits."""
        raw, metadata = self._request("POST", "/verify/disposable", json={"email": email})
        data = _ensure_dict(raw, "/verify/disposable", metadata)
        with _parsing("/verify/disposable", metadata):
            return _parse_disposable(data, metadata)

    def check_disposable_via_query(self, email: str) -> DisposableCheck:
        """Same as ``check_disposable`` with the address in the query string (GET)."""
        raw, metadata = self._request("GET", "/verify/disposable", params={"email": email})
        data = _ensure_dict(raw, "/verify/disposable", metadata)
        with _parsing("/verify/disposable", metadata):
            return _parse_disposable(data, metadata)

    def upload_file(
        self,
        file_path: str,
        check_smtp: Optional[bool] = None,
        email_column: Optional[str] = None,
        preserve_original: Optional[bool] = None,
    ) -> FileUploadResponse:
        """Upload a file for email verification.

        Args:
            file_path: Path to the CSV, Excel, or TXT file to upload.
            check_smtp: Force SMTP verification on or off (None: server default).
            email_column: Name of the column containing emails (detected if omitted).
            preserve_original: Keep original columns in the results (None: server
                default, which is True).

        Returns:
            FileUploadResponse with task information.
        """
        handle, files = _open_upload(file_path)
        try:
            form_data = _form(
                {"check_smtp": check_smtp, "email_column": email_column or None, "preserve_original": preserve_original}
            )
            raw, metadata = self._request("POST", "/verify/file", json=form_data, files=files)
        finally:
            handle.close()

        data = _ensure_dict(raw, "/verify/file", metadata)
        with _parsing("/verify/file", metadata):
            return _parse_upload(data)

    def get_file_task_status(
        self,
        task_id: str,
        timeout: int = 0,
    ) -> FileTaskStatus:
        """Get the status of a file verification task.

        Args:
            task_id: The file task ID.
            timeout: Long-polling timeout in seconds (0-90). If > 0, the request waits up to
                     this many seconds and returns as soon as the task is completed,
                     completed_with_warning, failed, cancelled or paused, with the same
                     full status as without a timeout.

        Returns:
            FileTaskStatus with current task status.
        """
        params: Dict[str, Any] = {}
        if timeout > 0:
            if timeout > 90:
                raise ValidationError("Timeout must be between 0 and 90 seconds")
            params["timeout"] = timeout
        elif timeout < 0:
            raise ValidationError("Timeout must be between 0 and 90 seconds")

        # Adjust request timeout for long-polling
        custom_timeout = self.timeout + timeout if timeout > 0 else None

        endpoint = f"/verify/file/{_path_id(task_id)}"
        raw, metadata = self._request(
            "GET", endpoint, params=params if params else None, custom_timeout=custom_timeout
        )
        data = _ensure_dict(raw, endpoint, metadata)
        with _parsing(endpoint, metadata):
            return _parse_file_task_status(data, metadata)

    def list_file_jobs(
        self,
        limit: Optional[int] = None,
        status: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> FileJobPage:
        """One page of file jobs, newest first (limit up to 100, default 20).

        Pass ``next_cursor`` as ``cursor`` while ``has_more`` is true.
        """
        params = _clean({"limit": limit, "status": status, "cursor": cursor})
        raw, metadata = self._request("GET", "/verify/file", params=params if params else None)
        data = _ensure_dict(raw, "/verify/file", metadata)
        with _parsing("/verify/file", metadata):
            return _parse_file_job_page(data, metadata)

    def get_file_job_status(self, job_id: str, timeout: int = 0) -> FileTaskStatus:
        """Alias of ``get_file_task_status`` (the API calls it a job)."""
        return self.get_file_task_status(job_id, timeout)

    def download_file_results(
        self,
        task_id: str,
        output_path: str,
        valid: Optional[bool] = None,
        invalid: Optional[bool] = None,
        catchall: Optional[bool] = None,
        role: Optional[bool] = None,
        unknown: Optional[bool] = None,
        disposable: Optional[bool] = None,
        risky: Optional[bool] = None,
    ) -> str:
        """Download the results of a completed file verification task as CSV.

        The result file is served from a pre-signed storage URL. The redirect is
        followed here, and the API key is not sent to the storage host.

        Args:
            task_id: The file task ID.
            output_path: Path to save the CSV file.
            valid: Include valid emails in results.
            invalid: Include invalid emails in results.
            catchall: Include catch-all emails in results.
            role: Include role-based emails in results.
            unknown: Include unknown emails in results.
            disposable: Include disposable emails in results.
            risky: Include risky emails in results.

        Returns:
            The path to the saved CSV file.
        """
        flags = {
            "valid": valid,
            "invalid": invalid,
            "catchall": catchall,
            "role": role,
            "unknown": unknown,
            "disposable": disposable,
            "risky": risky,
        }
        params: Dict[str, Any] = {name: str(value).lower() for name, value in flags.items() if value is not None}

        response = self._request_raw(
            "GET", f"/verify/file/{_path_id(task_id)}/results", params=params if params else None
        )

        out = Path(output_path)
        out.write_bytes(response.content)
        return str(out)

    def wait_for_file_task(
        self,
        task_id: str,
        poll_interval: float = 5.0,
        max_wait: float = 600.0,
    ) -> FileTaskStatus:
        """Poll until the task stops moving on its own.

        Returns when the status is completed, completed_with_warning, failed,
        cancelled or paused (a paused task continues only after ``resume_job``).

        Args:
            task_id: The file task ID.
            poll_interval: Time between polls in seconds (default: 5).
            max_wait: Maximum wait time in seconds (default: 600).

        Returns:
            FileTaskStatus when the task has ended or paused.

        Raises:
            TimeoutError: If task doesn't finish within max_wait.
        """
        start_time = time.time()

        while time.time() - start_time < max_wait:
            status = self.get_file_task_status(task_id)

            if status.status in FILE_JOB_DONE:
                return status

            time.sleep(poll_interval)

        raise TimeoutError(f"File task {task_id} did not complete within {max_wait}s")

    def wait_for_file_job(
        self,
        job_id: str,
        poll_interval: float = 5.0,
        max_wait: float = 600.0,
    ) -> FileTaskStatus:
        """Alias of ``wait_for_file_task``."""
        return self.wait_for_file_task(job_id, poll_interval, max_wait)

    def resume_job(self, job_id: str) -> FileTaskStatus:
        """Resume a paused file job. Returns the job status."""
        endpoint = f"/jobs/{_path_id(job_id)}/resume"
        raw, metadata = self._request("POST", endpoint)
        data = _ensure_dict(raw, endpoint, metadata)
        with _parsing(endpoint, metadata):
            return _parse_file_task_status(data, metadata)

    def get_credits(self) -> CreditsResponse:
        """Get current credit balance.

        Returns:
            CreditsResponse with credit information.
        """
        raw, metadata = self._request("GET", "/credits")
        data = _ensure_dict(raw, "/credits", metadata)
        with _parsing("/credits", metadata):
            return CreditsResponse(
                account_id=data["account_id"],
                api_key_id=data["api_key_id"],
                api_key_name=data["api_key_name"],
                credits_balance=data["credits_balance"],
                credits_consumed=data["credits_consumed"],
                credits_added=data["credits_added"],
                last_updated=data["last_updated"],
            )

    def create_webhook(
        self,
        url: str,
        events: List[WebhookEvent],
    ) -> Webhook:
        """Create a new webhook.

        Args:
            url: The webhook URL (https).
            events: List of events to subscribe to.

        Returns:
            Webhook configuration (includes secret on creation).
        """
        payload: Dict[str, Any] = {"url": url, "events": events}

        raw, metadata = self._request("POST", "/webhooks", json=payload)
        data = _ensure_dict(raw, "/webhooks", metadata)
        with _parsing("/webhooks", metadata):
            return _parse_webhook(data)

    def list_webhooks(self) -> List[Webhook]:
        """List all webhooks.

        Returns:
            List of Webhook configurations.
        """
        raw, metadata = self._request("GET", "/webhooks")
        items = _webhook_items(raw, metadata)
        with _parsing("/webhooks", metadata):
            return [_parse_webhook(item) for item in items]

    def delete_webhook(self, webhook_id: str) -> None:
        """Delete a webhook.

        Args:
            webhook_id: The webhook ID to delete.
        """
        self._request("DELETE", f"/webhooks/{_path_id(webhook_id)}")

    def create_domain_search(
        self,
        domain: str,
        max_emails: int,
        include_role_based: Optional[bool] = None,
        max_pages: Optional[int] = None,
    ) -> DomainSearchCreated:
        """Start a domain search: the emails published on a company's site, each verified.

        It runs asynchronously (poll ``get_domain_search`` or use
        ``wait_for_domain_search``). It costs 5 credits per returned email, and
        ``max_emails`` caps the bill.

        Args:
            domain: The domain to search, e.g. ``example.com``.
            max_emails: Most emails to return and bill, 1-200.
            include_role_based: Keep ``info@`` / ``sales@`` style addresses (server default: True).
            max_pages: Crawl the sitemap up to this many pages instead of the default two passes.
        """
        _check_max_emails(max_emails)
        payload = _clean(
            {
                "domain": domain,
                "max_emails": max_emails,
                "include_role_based": include_role_based,
                "max_pages": max_pages,
            }
        )
        raw, metadata = self._request("POST", "/domain/search", json=payload)
        data = _ensure_dict(raw, "/domain/search", metadata)
        with _parsing("/domain/search", metadata):
            return DomainSearchCreated(
                search_id=data["search_id"],
                status=data["status"],
                domain=data.get("domain") or "",
                credits_reserved=data.get("credits_reserved") or 0,
                status_url=data.get("status_url"),
                response_metadata=metadata,
            )

    def get_domain_search(self, search_id: str) -> DomainSearchStatus:
        """Status of a domain search and, once finished, its result."""
        endpoint = f"/domain/search/{_path_id(search_id)}"
        raw, metadata = self._request("GET", endpoint)
        data = _ensure_dict(raw, endpoint, metadata)
        with _parsing(endpoint, metadata):
            return DomainSearchStatus(
                search_id=data["search_id"],
                status=data["status"],
                domain=data.get("domain") or "",
                credits_charged=data.get("credits_charged") or 0,
                result=data.get("result"),
                response_metadata=metadata,
            )

    def wait_for_domain_search(
        self,
        search_id: str,
        poll_interval: float = 5.0,
        max_wait: float = 600.0,
    ) -> DomainSearchStatus:
        """Poll until the search is completed, completed_with_warning or failed."""
        start_time = time.time()

        while True:
            search = self.get_domain_search(search_id)
            if search.status in DOMAIN_SEARCH_DONE:
                return search
            if time.time() - start_time >= max_wait:
                raise TimeoutError(f"Domain search {search_id} did not finish within {max_wait}s")
            time.sleep(poll_interval)

    def create_domain_search_batch(
        self,
        file_path: str,
        max_emails: Optional[int] = None,
        include_role_based: Optional[bool] = None,
        max_pages: Optional[int] = None,
        column_map: Optional[Union[Dict[str, str], str]] = None,
    ) -> DomainSearchBatchCreated:
        """Upload a CSV of domains. The results CSV has one row per returned email.

        Args:
            file_path: Path to the CSV (up to 200,000 rows and 64 MiB).
            max_emails: Emails per domain, 1-200 (server default: 200).
            include_role_based: Keep role addresses (server default: True).
            max_pages: Sitemap crawl per domain, truncated at this many pages.
            column_map: Which column holds the domain, e.g. ``{"domain": "Company Website"}``
                (a dict, or a JSON string).
        """
        if max_emails is not None:
            _check_max_emails(max_emails)
        if isinstance(column_map, dict):
            column_map = jsonlib.dumps(column_map)
        handle, files = _open_upload(file_path)
        try:
            form_data = _form(
                {
                    "max_emails": max_emails,
                    "include_role_based": include_role_based,
                    "max_pages": max_pages,
                    "column_map": column_map,
                }
            )
            raw, metadata = self._request("POST", "/domain/search/batch", json=form_data, files=files)
        finally:
            handle.close()
        data = _ensure_dict(raw, "/domain/search/batch", metadata)
        with _parsing("/domain/search/batch", metadata):
            return DomainSearchBatchCreated(
                batch_id=data["batch_id"],
                status=data["status"],
                total_rows=data.get("total_rows") or 0,
                unique_domains=data.get("unique_domains") or 0,
                max_emails=data.get("max_emails"),
                include_role_based=data.get("include_role_based"),
                max_pages=data.get("max_pages"),
                status_url=data.get("status_url"),
                results_url=data.get("results_url"),
                response_metadata=metadata,
            )

    def list_domain_search_batches(
        self,
        limit: Optional[int] = None,
        status: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> DomainSearchBatchPage:
        """One page of batch domain searches (limit up to 100, default 20)."""
        params = _clean({"limit": limit, "status": status, "cursor": cursor})
        raw, metadata = self._request("GET", "/domain/search/batch", params=params if params else None)
        data = _ensure_dict(raw, "/domain/search/batch", metadata)
        with _parsing("/domain/search/batch", metadata):
            return DomainSearchBatchPage(
                items=list(data.get("items") or []),
                has_more=_bool(data.get("has_more")),
                next_cursor=data.get("next_cursor") or None,
                response_metadata=metadata,
            )

    def get_domain_search_batch(self, batch_id: str) -> DomainSearchBatchStatus:
        """Status and progress of a batch domain search."""
        endpoint = f"/domain/search/batch/{_path_id(batch_id)}"
        raw, metadata = self._request("GET", endpoint)
        data = _ensure_dict(raw, endpoint, metadata)
        with _parsing(endpoint, metadata):
            progress = data.get("progress")
            return DomainSearchBatchStatus(
                batch_id=data["batch_id"],
                status=data["status"],
                max_emails=data.get("max_emails"),
                max_pages=data.get("max_pages"),
                progress=DomainSearchBatchProgress(
                    total_rows=progress.get("total_rows") or 0,
                    processed=progress.get("processed") or 0,
                    found=progress.get("found") or 0,
                    emails_returned=progress.get("emails_returned") or 0,
                    unique_domains=progress.get("unique_domains") or 0,
                )
                if isinstance(progress, dict)
                else None,
                credits_charged=data.get("credits_charged") or 0,
                response_metadata=metadata,
            )

    def download_domain_search_batch_results(self, batch_id: str, output_path: Optional[str] = None) -> str:
        """The results CSV of a finished batch.

        Raises ``BillionVerifyError`` with ``status_code == 409`` until the batch has ended.

        Args:
            batch_id: The batch ID.
            output_path: If given, the CSV is saved there and the path is returned;
                otherwise the CSV text is returned.
        """
        response = self._request_raw("GET", f"/domain/search/batch/{_path_id(batch_id)}/results")
        if output_path:
            out = Path(output_path)
            out.write_bytes(response.content)
            return str(out)
        return response.content.decode("utf-8", errors="replace")

    @staticmethod
    def verify_webhook_signature(
        payload: str,
        signature: str,
        secret: str,
    ) -> bool:
        """Verify a webhook signature over the body alone.

        The server signs ``"<timestamp>.<raw body>"``, so this three-argument form
        does not match a real delivery. Use ``verify_webhook_delivery`` instead.

        Args:
            payload: The raw request body.
            signature: The signature from the request header.
            secret: Your webhook secret.

        Returns:
            True if the signature is valid.
        """
        return _verify_webhook_signature(payload, signature, secret)

    @staticmethod
    def verify_webhook_delivery(
        payload: Union[str, bytes],
        signature: str,
        timestamp: Union[str, int],
        secret: str,
        tolerance: int = WEBHOOK_TOLERANCE_SECONDS,
    ) -> bool:
        """Verify a webhook delivery: the HMAC over ``"<timestamp>.<raw body>"`` and its age.

        See the module-level ``verify_webhook_delivery`` for the arguments.
        """
        return verify_webhook_delivery(payload, signature, timestamp, secret, tolerance)

    @staticmethod
    def _parse_file_task_status(data: Dict[str, Any]) -> FileTaskStatus:
        """Parse file task status response into FileTaskStatus."""
        return _parse_file_task_status(data)


class AsyncBillionVerify:
    """Async BillionVerify API Client."""

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
    ) -> None:
        """Initialize the async BillionVerify client.

        Args:
            api_key: Your BillionVerify API key.
            base_url: API base URL (default: https://api.billionverify.com/v1).
            timeout: Request timeout in seconds (default: 30).
            retries: Total attempts for 429/500/502/503 responses (default: 3).
            max_connections: Max concurrent HTTP connections in the pool
                (default: 100). The caller owns its concurrency ceiling; raise
                this to verify more emails in parallel without requests
                queueing inside the HTTP client.
        """
        if not api_key:
            raise AuthenticationError("API key is required")

        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.max_connections = max_connections
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            limits=httpx.Limits(
                max_connections=max_connections,
                max_keepalive_connections=max_connections,
            ),
            headers={
                "BV-API-KEY": self.api_key,
                "Content-Type": "application/json",
                "User-Agent": f"billionverify-python/{SDK_VERSION}",
            },
        )

    async def __aenter__(self) -> "AsyncBillionVerify":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the HTTP client."""
        await self._client.aclose()

    async def _send(
        self,
        method: str,
        path: str,
        json: Optional[Dict[str, Any]],
        params: Optional[Dict[str, Any]],
        files: Optional[Dict[str, Any]],
        request_timeout: float,
        skip_auth: bool,
    ) -> httpx.Response:
        if files:
            # For file uploads, use a standalone client to avoid the default
            # Content-Type: application/json which prevents multipart encoding
            for _name, part in files.items():
                part[1].seek(0)  # a retry must send the whole file again
            upload_headers = {"BV-API-KEY": self.api_key, "User-Agent": f"billionverify-python/{SDK_VERSION}"}
            async with httpx.AsyncClient() as upload_client:
                return await upload_client.request(
                    method=method,
                    url=f"{self.base_url}{path}",
                    files=files,
                    data=json,
                    headers=upload_headers,
                    timeout=request_timeout,
                )
        if skip_auth:
            async with httpx.AsyncClient() as client:
                return await client.request(
                    method=method,
                    url=f"{self.base_url}{path}",
                    json=json,
                    params=params,
                    headers={
                        "Content-Type": "application/json",
                        "User-Agent": f"billionverify-python/{SDK_VERSION}",
                    },
                    timeout=request_timeout,
                )
        return await self._client.request(
            method=method,
            url=path,
            json=json,
            params=params,
            timeout=request_timeout,
        )

    async def _request(
        self,
        method: str,
        path: str,
        json: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        attempt: int = 1,
        files: Optional[Dict[str, Any]] = None,
        custom_timeout: Optional[float] = None,
        skip_auth: bool = False,
    ) -> "tuple[Any, ResponseMetadata]":
        """Make an HTTP request to the API.

        Always returns ``(data, metadata)``. ``data`` is ``None`` for 204 and for
        success responses whose body is empty or whose envelope ``data`` field is
        null; callers that require a payload should validate it with
        :func:`_ensure_dict` or :func:`_ensure_list`.

        Responses with status 429, 500, 502 and 503 are retried while
        ``attempt < self.retries``.
        """
        request_timeout = custom_timeout if custom_timeout else self.timeout
        while True:
            try:
                response = await self._send(method, path, json, params, files, request_timeout, skip_auth)
            except httpx.TimeoutException as e:
                raise TimeoutError(f"Request timed out: {_scrub(e)}") from e
            except httpx.RequestError as e:
                raise BillionVerifyError(f"Network error: {_scrub(e)}", "NETWORK_ERROR", 0) from e

            metadata = _response_metadata(response)

            if response.status_code == 204:
                return None, metadata

            if response.is_success:
                return _decode_success_body(response, path, metadata), metadata

            if attempt < self.retries and response.status_code in RETRYABLE_STATUSES:
                backoff = (
                    metadata.retry_after if response.status_code == 429 and metadata.retry_after else (2 ** attempt)
                )
                await asyncio.sleep(backoff)
                attempt += 1
                continue

            _raise_typed_error(response, metadata)

    async def _send_raw(
        self,
        url: str,
        params: Optional[Dict[str, Any]],
        with_key: bool,
        request_timeout: float,
    ) -> httpx.Response:
        if with_key:
            return await self._client.request(
                method="GET",
                url=url,
                params=params,
                timeout=request_timeout,
                follow_redirects=False,
            )
        # Another host (the pre-signed storage URL): no API key, no client headers.
        async with httpx.AsyncClient() as client:
            return await client.request(
                method="GET",
                url=url,
                headers={"User-Agent": f"billionverify-python/{SDK_VERSION}"},
                timeout=request_timeout,
                follow_redirects=False,
            )

    async def _request_raw(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        custom_timeout: Optional[float] = None,
    ) -> httpx.Response:
        """Make a GET request and return the raw response (for file downloads).

        Redirects are followed here, not by httpx, so the API key is only sent to
        the API's own origin. Each request has its own retry loop because the
        parsed-body retry path in ``_request`` cannot return an ``httpx.Response``.
        """
        base = httpx.URL(self.base_url)
        request_timeout = custom_timeout or self.timeout
        url = path
        current_params = params
        with_key = True
        for hop in range(MAX_REDIRECTS + 1):
            response = None
            for attempt in range(1, self.retries + 1):
                try:
                    response = await self._send_raw(url, current_params, with_key, request_timeout)
                except httpx.TimeoutException as e:
                    raise TimeoutError(f"Request timed out: {_scrub(e)}") from (e if with_key else None)
                except httpx.RequestError as e:
                    raise BillionVerifyError(
                        f"Network error: {_scrub(e)}", "NETWORK_ERROR", 0
                    ) from (e if with_key else None)

                if response.is_success:
                    return response

                metadata = _response_metadata(response)
                status = response.status_code
                if attempt < self.retries and status in RETRYABLE_STATUSES:
                    backoff = metadata.retry_after if status == 429 and metadata.retry_after else (2 ** attempt)
                    await asyncio.sleep(backoff)
                    continue
                break

            assert response is not None
            location = response.headers.get("Location")
            if response.status_code in REDIRECT_STATUSES and location:
                target = response.request.url.join(location)
                with_key = with_key and _same_origin(target, base)
                url = str(target)
                current_params = None
                continue
            _raise_typed_error(response, _response_metadata(response))
        raise BillionVerifyError("Too many redirects", "TOO_MANY_REDIRECTS", 0)

    async def health_check(self) -> HealthCheckResponse:
        """Check API health status (no authentication required).

        Returns:
            HealthCheckResponse with status information.
        """
        # Health check is at the root, not under /v1. Strip only the trailing
        # /v1 so custom base URLs that happen to contain "/v1" elsewhere
        # (e.g. https://host/v1.proxy/v1) aren't mangled.
        base_without_version = self.base_url.rsplit("/v1", 1)[0] if self.base_url.endswith("/v1") else self.base_url
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{base_without_version}/health",
                    timeout=self.timeout,
                )
        except httpx.RequestError as e:
            raise BillionVerifyError(f"Network error: {_scrub(e)}", "NETWORK_ERROR", 0) from e

        metadata = _response_metadata(response)
        if not response.is_success:
            raise BillionVerifyError(
                "Health check failed", "HEALTH_CHECK_FAILED", response.status_code, response_metadata=metadata
            )
        data = _ensure_dict(_decode_success_body(response, "/health", metadata), "/health", metadata)
        with _parsing("/health", metadata):
            return HealthCheckResponse(
                status=data["status"],
                version=data.get("version"),
                time=data.get("time"),
            )

    async def verify(
        self,
        email: str,
        check_smtp: Optional[bool] = None,
        force_refresh: bool = False,
        include_domain_reputation: bool = False,
    ) -> VerificationResult:
        """Verify a single email address.

        Args:
            email: The email address to verify.
            check_smtp: Force SMTP verification on or off. Left as None it is not
                sent and the server default applies (SMTP on in production).
            force_refresh: Bypass cached results and force live verification (default: False).
            include_domain_reputation: Include domain reputation details (default: False).

        Returns:
            VerificationResult with verification results.
        """
        payload = _clean(
            {
                "email": email,
                "check_smtp": check_smtp,
                "force_refresh": force_refresh,
                "include_domain_reputation": include_domain_reputation,
            }
        )

        raw, metadata = await self._request("POST", "/verify/single", json=payload)
        data = _ensure_dict(raw, "/verify/single", metadata)

        with _parsing("/verify/single", metadata):
            return _parse_verification_result(data, metadata)

    async def verify_bulk(
        self,
        emails: List[str],
        check_smtp: Optional[bool] = None,
        force_refresh: Optional[bool] = None,
        include_domain_reputation: Optional[bool] = None,
    ) -> BulkVerifyResponse:
        """Verify up to 50 email addresses in one synchronous request.

        Args:
            emails: List of email addresses to verify (max 50).
            check_smtp: Force SMTP verification on or off (None: server default).
            force_refresh: Bypass cached results for every address.
            include_domain_reputation: Also fetch the MX IP reputation for cached results.

        Returns:
            BulkVerifyResponse with verification results.
        """
        if len(emails) > MAX_BATCH_EMAILS:
            raise ValidationError("Maximum 50 emails per bulk request")

        payload = _clean(
            {
                "emails": emails,
                "check_smtp": check_smtp,
                "force_refresh": force_refresh,
                "include_domain_reputation": include_domain_reputation,
            }
        )

        raw, metadata = await self._request("POST", "/verify/bulk", json=payload)
        data = _ensure_dict(raw, "/verify/bulk", metadata)

        with _parsing("/verify/bulk", metadata):
            return _parse_bulk_response(data, metadata)

    async def check_disposable(self, email: str) -> DisposableCheck:
        """Free lookup against the disposable-domain table (POST). Uses no credits."""
        raw, metadata = await self._request("POST", "/verify/disposable", json={"email": email})
        data = _ensure_dict(raw, "/verify/disposable", metadata)
        with _parsing("/verify/disposable", metadata):
            return _parse_disposable(data, metadata)

    async def check_disposable_via_query(self, email: str) -> DisposableCheck:
        """Same as ``check_disposable`` with the address in the query string (GET)."""
        raw, metadata = await self._request("GET", "/verify/disposable", params={"email": email})
        data = _ensure_dict(raw, "/verify/disposable", metadata)
        with _parsing("/verify/disposable", metadata):
            return _parse_disposable(data, metadata)

    async def upload_file(
        self,
        file_path: str,
        check_smtp: Optional[bool] = None,
        email_column: Optional[str] = None,
        preserve_original: Optional[bool] = None,
    ) -> FileUploadResponse:
        """Upload a file for email verification.

        Args:
            file_path: Path to the CSV, Excel, or TXT file to upload.
            check_smtp: Force SMTP verification on or off (None: server default).
            email_column: Name of the column containing emails (detected if omitted).
            preserve_original: Keep original columns in the results (None: server
                default, which is True).

        Returns:
            FileUploadResponse with task information.
        """
        handle, files = _open_upload(file_path)
        try:
            form_data = _form(
                {"check_smtp": check_smtp, "email_column": email_column or None, "preserve_original": preserve_original}
            )
            raw, metadata = await self._request("POST", "/verify/file", json=form_data, files=files)
        finally:
            handle.close()

        data = _ensure_dict(raw, "/verify/file", metadata)
        with _parsing("/verify/file", metadata):
            return _parse_upload(data)

    async def get_file_task_status(
        self,
        task_id: str,
        timeout: int = 0,
    ) -> FileTaskStatus:
        """Get the status of a file verification task.

        Args:
            task_id: The file task ID.
            timeout: Long-polling timeout in seconds (0-90). If > 0, the request waits up to
                     this many seconds and returns as soon as the task is completed,
                     completed_with_warning, failed, cancelled or paused, with the same
                     full status as without a timeout.

        Returns:
            FileTaskStatus with current task status.
        """
        params: Dict[str, Any] = {}
        if timeout > 0:
            if timeout > 90:
                raise ValidationError("Timeout must be between 0 and 90 seconds")
            params["timeout"] = timeout
        elif timeout < 0:
            raise ValidationError("Timeout must be between 0 and 90 seconds")

        # Adjust request timeout for long-polling
        custom_timeout = self.timeout + timeout if timeout > 0 else None

        endpoint = f"/verify/file/{_path_id(task_id)}"
        raw, metadata = await self._request(
            "GET", endpoint, params=params if params else None, custom_timeout=custom_timeout
        )
        data = _ensure_dict(raw, endpoint, metadata)
        with _parsing(endpoint, metadata):
            return _parse_file_task_status(data, metadata)

    async def list_file_jobs(
        self,
        limit: Optional[int] = None,
        status: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> FileJobPage:
        """One page of file jobs, newest first (limit up to 100, default 20).

        Pass ``next_cursor`` as ``cursor`` while ``has_more`` is true.
        """
        params = _clean({"limit": limit, "status": status, "cursor": cursor})
        raw, metadata = await self._request("GET", "/verify/file", params=params if params else None)
        data = _ensure_dict(raw, "/verify/file", metadata)
        with _parsing("/verify/file", metadata):
            return _parse_file_job_page(data, metadata)

    async def get_file_job_status(self, job_id: str, timeout: int = 0) -> FileTaskStatus:
        """Alias of ``get_file_task_status`` (the API calls it a job)."""
        return await self.get_file_task_status(job_id, timeout)

    async def download_file_results(
        self,
        task_id: str,
        output_path: str,
        valid: Optional[bool] = None,
        invalid: Optional[bool] = None,
        catchall: Optional[bool] = None,
        role: Optional[bool] = None,
        unknown: Optional[bool] = None,
        disposable: Optional[bool] = None,
        risky: Optional[bool] = None,
    ) -> str:
        """Download the results of a completed file verification task as CSV.

        The result file is served from a pre-signed storage URL. The redirect is
        followed here, and the API key is not sent to the storage host.

        Args:
            task_id: The file task ID.
            output_path: Path to save the CSV file.
            valid: Include valid emails in results.
            invalid: Include invalid emails in results.
            catchall: Include catch-all emails in results.
            role: Include role-based emails in results.
            unknown: Include unknown emails in results.
            disposable: Include disposable emails in results.
            risky: Include risky emails in results.

        Returns:
            The path to the saved CSV file.
        """
        flags = {
            "valid": valid,
            "invalid": invalid,
            "catchall": catchall,
            "role": role,
            "unknown": unknown,
            "disposable": disposable,
            "risky": risky,
        }
        params: Dict[str, Any] = {name: str(value).lower() for name, value in flags.items() if value is not None}

        response = await self._request_raw(
            "GET", f"/verify/file/{_path_id(task_id)}/results", params=params if params else None
        )

        out = Path(output_path)
        out.write_bytes(response.content)
        return str(out)

    async def wait_for_file_task(
        self,
        task_id: str,
        poll_interval: float = 5.0,
        max_wait: float = 600.0,
    ) -> FileTaskStatus:
        """Poll until the task stops moving on its own.

        Returns when the status is completed, completed_with_warning, failed,
        cancelled or paused (a paused task continues only after ``resume_job``).

        Args:
            task_id: The file task ID.
            poll_interval: Time between polls in seconds (default: 5).
            max_wait: Maximum wait time in seconds (default: 600).

        Returns:
            FileTaskStatus when the task has ended or paused.

        Raises:
            TimeoutError: If task doesn't finish within max_wait.
        """
        start_time = time.time()

        while time.time() - start_time < max_wait:
            status = await self.get_file_task_status(task_id)

            if status.status in FILE_JOB_DONE:
                return status

            await asyncio.sleep(poll_interval)

        raise TimeoutError(f"File task {task_id} did not complete within {max_wait}s")

    async def wait_for_file_job(
        self,
        job_id: str,
        poll_interval: float = 5.0,
        max_wait: float = 600.0,
    ) -> FileTaskStatus:
        """Alias of ``wait_for_file_task``."""
        return await self.wait_for_file_task(job_id, poll_interval, max_wait)

    async def resume_job(self, job_id: str) -> FileTaskStatus:
        """Resume a paused file job. Returns the job status."""
        endpoint = f"/jobs/{_path_id(job_id)}/resume"
        raw, metadata = await self._request("POST", endpoint)
        data = _ensure_dict(raw, endpoint, metadata)
        with _parsing(endpoint, metadata):
            return _parse_file_task_status(data, metadata)

    async def get_credits(self) -> CreditsResponse:
        """Get current credit balance.

        Returns:
            CreditsResponse with credit information.
        """
        raw, metadata = await self._request("GET", "/credits")
        data = _ensure_dict(raw, "/credits", metadata)
        with _parsing("/credits", metadata):
            return CreditsResponse(
                account_id=data["account_id"],
                api_key_id=data["api_key_id"],
                api_key_name=data["api_key_name"],
                credits_balance=data["credits_balance"],
                credits_consumed=data["credits_consumed"],
                credits_added=data["credits_added"],
                last_updated=data["last_updated"],
            )

    async def create_webhook(
        self,
        url: str,
        events: List[WebhookEvent],
    ) -> Webhook:
        """Create a new webhook.

        Args:
            url: The webhook URL (https).
            events: List of events to subscribe to.

        Returns:
            Webhook configuration (includes secret on creation).
        """
        payload: Dict[str, Any] = {"url": url, "events": events}

        raw, metadata = await self._request("POST", "/webhooks", json=payload)
        data = _ensure_dict(raw, "/webhooks", metadata)
        with _parsing("/webhooks", metadata):
            return _parse_webhook(data)

    async def list_webhooks(self) -> List[Webhook]:
        """List all webhooks.

        Returns:
            List of Webhook configurations.
        """
        raw, metadata = await self._request("GET", "/webhooks")
        items = _webhook_items(raw, metadata)
        with _parsing("/webhooks", metadata):
            return [_parse_webhook(item) for item in items]

    async def delete_webhook(self, webhook_id: str) -> None:
        """Delete a webhook.

        Args:
            webhook_id: The webhook ID to delete.
        """
        await self._request("DELETE", f"/webhooks/{_path_id(webhook_id)}")

    async def create_domain_search(
        self,
        domain: str,
        max_emails: int,
        include_role_based: Optional[bool] = None,
        max_pages: Optional[int] = None,
    ) -> DomainSearchCreated:
        """Start a domain search: the emails published on a company's site, each verified.

        It runs asynchronously (poll ``get_domain_search`` or use
        ``wait_for_domain_search``). It costs 5 credits per returned email, and
        ``max_emails`` caps the bill.

        Args:
            domain: The domain to search, e.g. ``example.com``.
            max_emails: Most emails to return and bill, 1-200.
            include_role_based: Keep ``info@`` / ``sales@`` style addresses (server default: True).
            max_pages: Crawl the sitemap up to this many pages instead of the default two passes.
        """
        _check_max_emails(max_emails)
        payload = _clean(
            {
                "domain": domain,
                "max_emails": max_emails,
                "include_role_based": include_role_based,
                "max_pages": max_pages,
            }
        )
        raw, metadata = await self._request("POST", "/domain/search", json=payload)
        data = _ensure_dict(raw, "/domain/search", metadata)
        with _parsing("/domain/search", metadata):
            return DomainSearchCreated(
                search_id=data["search_id"],
                status=data["status"],
                domain=data.get("domain") or "",
                credits_reserved=data.get("credits_reserved") or 0,
                status_url=data.get("status_url"),
                response_metadata=metadata,
            )

    async def get_domain_search(self, search_id: str) -> DomainSearchStatus:
        """Status of a domain search and, once finished, its result."""
        endpoint = f"/domain/search/{_path_id(search_id)}"
        raw, metadata = await self._request("GET", endpoint)
        data = _ensure_dict(raw, endpoint, metadata)
        with _parsing(endpoint, metadata):
            return DomainSearchStatus(
                search_id=data["search_id"],
                status=data["status"],
                domain=data.get("domain") or "",
                credits_charged=data.get("credits_charged") or 0,
                result=data.get("result"),
                response_metadata=metadata,
            )

    async def wait_for_domain_search(
        self,
        search_id: str,
        poll_interval: float = 5.0,
        max_wait: float = 600.0,
    ) -> DomainSearchStatus:
        """Poll until the search is completed, completed_with_warning or failed."""
        start_time = time.time()

        while True:
            search = await self.get_domain_search(search_id)
            if search.status in DOMAIN_SEARCH_DONE:
                return search
            if time.time() - start_time >= max_wait:
                raise TimeoutError(f"Domain search {search_id} did not finish within {max_wait}s")
            await asyncio.sleep(poll_interval)

    async def create_domain_search_batch(
        self,
        file_path: str,
        max_emails: Optional[int] = None,
        include_role_based: Optional[bool] = None,
        max_pages: Optional[int] = None,
        column_map: Optional[Union[Dict[str, str], str]] = None,
    ) -> DomainSearchBatchCreated:
        """Upload a CSV of domains. The results CSV has one row per returned email.

        Args:
            file_path: Path to the CSV (up to 200,000 rows and 64 MiB).
            max_emails: Emails per domain, 1-200 (server default: 200).
            include_role_based: Keep role addresses (server default: True).
            max_pages: Sitemap crawl per domain, truncated at this many pages.
            column_map: Which column holds the domain, e.g. ``{"domain": "Company Website"}``
                (a dict, or a JSON string).
        """
        if max_emails is not None:
            _check_max_emails(max_emails)
        if isinstance(column_map, dict):
            column_map = jsonlib.dumps(column_map)
        handle, files = _open_upload(file_path)
        try:
            form_data = _form(
                {
                    "max_emails": max_emails,
                    "include_role_based": include_role_based,
                    "max_pages": max_pages,
                    "column_map": column_map,
                }
            )
            raw, metadata = await self._request("POST", "/domain/search/batch", json=form_data, files=files)
        finally:
            handle.close()
        data = _ensure_dict(raw, "/domain/search/batch", metadata)
        with _parsing("/domain/search/batch", metadata):
            return DomainSearchBatchCreated(
                batch_id=data["batch_id"],
                status=data["status"],
                total_rows=data.get("total_rows") or 0,
                unique_domains=data.get("unique_domains") or 0,
                max_emails=data.get("max_emails"),
                include_role_based=data.get("include_role_based"),
                max_pages=data.get("max_pages"),
                status_url=data.get("status_url"),
                results_url=data.get("results_url"),
                response_metadata=metadata,
            )

    async def list_domain_search_batches(
        self,
        limit: Optional[int] = None,
        status: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> DomainSearchBatchPage:
        """One page of batch domain searches (limit up to 100, default 20)."""
        params = _clean({"limit": limit, "status": status, "cursor": cursor})
        raw, metadata = await self._request("GET", "/domain/search/batch", params=params if params else None)
        data = _ensure_dict(raw, "/domain/search/batch", metadata)
        with _parsing("/domain/search/batch", metadata):
            return DomainSearchBatchPage(
                items=list(data.get("items") or []),
                has_more=_bool(data.get("has_more")),
                next_cursor=data.get("next_cursor") or None,
                response_metadata=metadata,
            )

    async def get_domain_search_batch(self, batch_id: str) -> DomainSearchBatchStatus:
        """Status and progress of a batch domain search."""
        endpoint = f"/domain/search/batch/{_path_id(batch_id)}"
        raw, metadata = await self._request("GET", endpoint)
        data = _ensure_dict(raw, endpoint, metadata)
        with _parsing(endpoint, metadata):
            progress = data.get("progress")
            return DomainSearchBatchStatus(
                batch_id=data["batch_id"],
                status=data["status"],
                max_emails=data.get("max_emails"),
                max_pages=data.get("max_pages"),
                progress=DomainSearchBatchProgress(
                    total_rows=progress.get("total_rows") or 0,
                    processed=progress.get("processed") or 0,
                    found=progress.get("found") or 0,
                    emails_returned=progress.get("emails_returned") or 0,
                    unique_domains=progress.get("unique_domains") or 0,
                )
                if isinstance(progress, dict)
                else None,
                credits_charged=data.get("credits_charged") or 0,
                response_metadata=metadata,
            )

    async def download_domain_search_batch_results(self, batch_id: str, output_path: Optional[str] = None) -> str:
        """The results CSV of a finished batch.

        Raises ``BillionVerifyError`` with ``status_code == 409`` until the batch has ended.

        Args:
            batch_id: The batch ID.
            output_path: If given, the CSV is saved there and the path is returned;
                otherwise the CSV text is returned.
        """
        response = await self._request_raw("GET", f"/domain/search/batch/{_path_id(batch_id)}/results")
        if output_path:
            out = Path(output_path)
            out.write_bytes(response.content)
            return str(out)
        return response.content.decode("utf-8", errors="replace")

    @staticmethod
    def verify_webhook_signature(
        payload: str,
        signature: str,
        secret: str,
    ) -> bool:
        """Verify a webhook signature over the body alone.

        The server signs ``"<timestamp>.<raw body>"``, so this three-argument form
        does not match a real delivery. Use ``verify_webhook_delivery`` instead.

        Args:
            payload: The raw request body.
            signature: The signature from the request header.
            secret: Your webhook secret.

        Returns:
            True if the signature is valid.
        """
        return _verify_webhook_signature(payload, signature, secret)

    @staticmethod
    def verify_webhook_delivery(
        payload: Union[str, bytes],
        signature: str,
        timestamp: Union[str, int],
        secret: str,
        tolerance: int = WEBHOOK_TOLERANCE_SECONDS,
    ) -> bool:
        """Verify a webhook delivery: the HMAC over ``"<timestamp>.<raw body>"`` and its age.

        See the module-level ``verify_webhook_delivery`` for the arguments.
        """
        return verify_webhook_delivery(payload, signature, timestamp, secret, tolerance)

    @staticmethod
    def _parse_file_task_status(data: Dict[str, Any]) -> FileTaskStatus:
        """Parse file task status response into FileTaskStatus."""
        return _parse_file_task_status(data)
