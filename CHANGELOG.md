# Changelog

## Unreleased

### Added

- `list_file_jobs(limit, status, cursor)` on both clients for `GET /v1/verify/file`: one page of file jobs, newest first, as `FileJobPage` with `FileJobListItem` items, `has_more` and `next_cursor`.
- `file_name` on `FileTaskStatus`.
- `WebhookEvent` includes `domain_search.completed` and `domain_search.batch_completed`.

### Changed

- `get_file_task_status` / `get_file_job_status` accept a `timeout` of 0-90 seconds (was 0-300). The server returns as soon as the task is completed, completed_with_warning, failed, cancelled or paused, with the same full status as without `timeout`.

## 1.3.0

Covers every operation of the current BillionVerify API, on both the sync and the async client.

### Added

- `check_disposable`, `check_disposable_via_query` (the free disposable-domain lookup).
- `resume_job` for paused file jobs; `get_file_job_status` and `wait_for_file_job` as aliases of the existing `*_file_task_*` methods.
- Domain search: `create_domain_search`, `get_domain_search`, `wait_for_domain_search`, `create_domain_search_batch`, `list_domain_search_batches`, `get_domain_search_batch`, `download_domain_search_batch_results`.
- `verify_bulk` takes `force_refresh` and `include_domain_reputation`.
- `verify_webhook_delivery` (also a static method on both clients): checks the HMAC over `"<timestamp>.<raw body>"`, which is how the server signs, and the age of the delivery (default 300 seconds).
- New result fields: `deliverability_buckets`, `retryable_emails`, `deferred_emails`, `retry_after_seconds` on bulk responses; `verification_mode`, `retryable`, `risk_reasons`, `smtp_result`, `catch_all_evidence`, `alias_of`, `mx_ip`, `mx_asn`, `mx_as_org`, `smtputf8` and more on results; `stage`, `pending_retry_emails`, `capacity_wait`, `runtime_hints`, `deliverability_buckets`, `result_download_*` and more on file task status; `last_delivery_*` on webhooks; `time` on the health response; `email_column_candidates` on uploads.

### Changed

- `wait_for_file_task` also returns on `completed_with_warning`, `cancelled` and `paused`; it used to poll until it timed out on those.
- `list_webhooks` reads the `webhooks` list the API returns (a bare list is still accepted); it failed against the real API before.
- Bulk and single results no longer require fields the API may leave out; only `email` and `status` are required. `DomainReputation` keeps `from_dict` from 1.2.2 (unknown fields ignored) and adds `drop_attribution`.
- `check_smtp` (verify, verify_bulk, upload_file) defaults to `None`: it is not sent unless you set it, so the server default applies. `upload_file` no longer sends `preserve_original=false` by default; the server default is true.
- `download_file_results` follows the pre-signed redirect itself and does not send `BV-API-KEY` to the storage host (httpx used to forward it). Error messages no longer carry the query string of a URL.
- A retried file upload sends the whole file again (the file position was not reset before).
- The old three-argument `verify_webhook_signature` is kept, documented as not matching real deliveries, and returns `False` for a blank secret.
