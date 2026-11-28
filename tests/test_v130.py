"""Tests for the 1.3.0 additions. Every case runs against the sync and the async client."""

import asyncio
import hashlib
import hmac
import types

import httpx
import pytest
import respx

import billionverify.client as client_module
from billionverify import (
    AsyncBillionVerify,
    BillionVerify,
    BillionVerifyError,
    NotFoundError,
    RateLimitError,
    TimeoutError,
    ValidationError,
    verify_webhook_delivery,
)

BASE = "https://api.billionverify.com/v1"
STORAGE = "https://storage.example.net"


def envelope(data):
    return {"success": True, "code": "0", "message": "Success", "data": data}


class Harness:
    """Calls one client method on a fresh client, sync or async."""

    def __init__(self, mode, **kwargs):
        self.mode = mode
        self.kwargs = {"api_key": "test-key", **kwargs}

    def call(self, name, *args, **kwargs):
        if self.mode == "sync":
            with BillionVerify(**self.kwargs) as c:
                return getattr(c, name)(*args, **kwargs)

        async def run():
            async with AsyncBillionVerify(**self.kwargs) as c:
                return await getattr(c, name)(*args, **kwargs)

        return asyncio.run(run())


@pytest.fixture(params=["sync", "async"])
def api(request):
    return Harness(request.param)


@pytest.fixture
def clock(monkeypatch):
    """A fake clock: sleeping advances it, so waits finish instantly and deterministically."""
    state = types.SimpleNamespace(now=1000.0, sleeps=[])

    def sleep(seconds):
        state.sleeps.append(seconds)
        state.now += seconds

    async def asleep(seconds):
        sleep(seconds)

    monkeypatch.setattr(client_module, "time", types.SimpleNamespace(time=lambda: state.now, sleep=sleep))
    monkeypatch.setattr(client_module.asyncio, "sleep", asleep)
    return state


def multipart_fields(request):
    """Parse a multipart body into {name: bytes}."""
    content_type = request.headers["content-type"]
    boundary = content_type.split("boundary=")[1].encode()
    fields = {}
    for part in request.content.split(b"--" + boundary):
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        if not part or part.startswith(b"--"):
            continue
        head, _, value = part.partition(b"\r\n\r\n")
        name = head.split(b'name="')[1].split(b'"')[0].decode()
        fields[name] = (head, value)
    return fields


# ----------------------------------------------------------------- verification


@respx.mock
def test_verify_omits_check_smtp_by_default_and_sends_the_header(api):
    route = respx.post(f"{BASE}/verify/single").mock(
        return_value=httpx.Response(200, json=envelope({"email": "a@b.co", "status": "valid"}))
    )
    result = api.call("verify", "a@b.co")
    request = route.calls.last.request
    assert request.headers["BV-API-KEY"] == "test-key"
    assert "EV-API-KEY" not in request.headers
    import json

    body = json.loads(request.content)
    assert body == {"email": "a@b.co", "force_refresh": False, "include_domain_reputation": False}
    assert result.status == "valid"


@respx.mock
def test_verify_sends_check_smtp_when_given(api):
    route = respx.post(f"{BASE}/verify/single").mock(
        return_value=httpx.Response(200, json=envelope({"email": "a@b.co", "status": "unknown"}))
    )
    api.call("verify", "a@b.co", check_smtp=False)
    import json

    assert json.loads(route.calls.last.request.content)["check_smtp"] is False


@respx.mock
def test_verify_parses_the_current_result_fields(api):
    respx.post(f"{BASE}/verify/single").mock(
        return_value=httpx.Response(
            200,
            json=envelope(
                {
                    "email": "a@b.co",
                    "status": "risky",
                    "score": 0.4,
                    "is_deliverable": True,
                    "verification_mode": "smtp",
                    "retryable": False,
                    "risk_reasons": ["spamhaus_dbl_spam"],
                    "smtp_result": "deliverable",
                    "catch_all_evidence": "direct_no",
                    "alias_of": "x@b.co",
                    "mx_ip": "1.2.3.4",
                    "mx_asn": 64500,
                    "smtputf8": True,
                    "retry_after_seconds": 60,
                    "domain_reputation": {
                        "mx_ip": "1.2.3.4",
                        "is_listed": True,
                        "blacklists": ["x"],
                        "advisory": ["y"],
                        "checked": True,
                        "drop_listed": True,
                        "drop_cidr": "1.2.3.0/24",
                        "drop_sblid": "SBL1",
                        "drop_attribution": "(c) Spamhaus",
                    },
                    "brand_new_field": 1,
                }
            ),
        )
    )
    r = api.call("verify", "a@b.co")
    assert r.status == "risky"
    assert r.verification_mode == "smtp"
    assert r.risk_reasons == ["spamhaus_dbl_spam"]
    assert r.smtp_result == "deliverable"
    assert r.alias_of == "x@b.co"
    assert r.mx_asn == 64500
    assert r.smtputf8 is True
    assert r.domain_reputation.advisory == ["y"]
    assert r.domain_reputation.drop_listed is True
    assert r.domain_reputation.drop_cidr == "1.2.3.0/24"
    assert r.has_gravatar is False  # removed from the API, never required


@respx.mock
def test_verify_bulk_sends_only_the_options_given(api):
    import json

    route = respx.post(f"{BASE}/verify/bulk").mock(
        return_value=httpx.Response(
            200,
            json=envelope({"results": [], "total_emails": 0, "valid_emails": 0, "invalid_emails": 0, "credits_used": 0, "process_time": 1}),
        )
    )
    api.call("verify_bulk", ["a@b.co"])
    assert json.loads(route.calls.last.request.content) == {"emails": ["a@b.co"]}
    api.call("verify_bulk", ["a@b.co"], check_smtp=False, force_refresh=True, include_domain_reputation=True)
    assert json.loads(route.calls.last.request.content) == {
        "emails": ["a@b.co"],
        "check_smtp": False,
        "force_refresh": True,
        "include_domain_reputation": True,
    }


@respx.mock
def test_verify_bulk_rows_need_only_email_and_status(api):
    respx.post(f"{BASE}/verify/bulk").mock(
        return_value=httpx.Response(
            200,
            json=envelope(
                {
                    "results": [
                        {"email": "a@b.co", "status": "valid", "score": 0.95, "is_deliverable": True, "credits_used": 1, "verification_mode": "smtp", "retryable": False},
                        {"email": "c@d.co", "status": "unknown", "retryable": True},
                    ],
                    "total_emails": 2,
                    "valid_emails": 1,
                    "invalid_emails": 0,
                    "credits_used": 1,
                    "process_time": 900,
                    "retryable_emails": ["c@d.co"],
                    "deferred_emails": ["e@f.co"],
                    "retry_after_seconds": 30,
                    "deliverability_buckets": {"strict_deliverable": 1, "unknown": 1, "transient_failure": 1},
                }
            ),
        )
    )
    r = api.call("verify_bulk", ["a@b.co", "c@d.co"])
    assert [x.email for x in r.results] == ["a@b.co", "c@d.co"]
    assert r.results[0].domain == "" and r.results[0].reason == ""
    assert r.results[0].verification_mode == "smtp"
    assert r.results[1].retryable is True
    assert r.retryable_emails == ["c@d.co"]
    assert r.deferred_emails == ["e@f.co"]
    assert r.retry_after_seconds == 30
    assert r.deliverability_buckets.strict_deliverable == 1
    assert r.deliverability_buckets.transient_failure == 1


@respx.mock
def test_verify_bulk_rejects_more_than_fifty_locally(api):
    route = respx.post(f"{BASE}/verify/bulk")
    with pytest.raises(ValidationError):
        api.call("verify_bulk", ["a@b.co"] * 51)
    assert not route.called


@respx.mock
def test_check_disposable_post_and_get(api):
    post = respx.post(f"{BASE}/verify/disposable").mock(
        return_value=httpx.Response(200, json=envelope({"email": "x@mailinator.com", "domain": "mailinator.com", "is_disposable": True, "checked_at": "2026-01-01T00:00:00Z"}))
    )
    get = respx.get(f"{BASE}/verify/disposable").mock(
        return_value=httpx.Response(200, json=envelope({"email": "x+t@mailinator.com", "is_disposable": True}))
    )
    a = api.call("check_disposable", "x@mailinator.com")
    assert a.is_disposable and a.domain == "mailinator.com" and a.checked_at
    import json

    assert json.loads(post.calls.last.request.content) == {"email": "x@mailinator.com"}
    b = api.call("check_disposable_via_query", "x+t@mailinator.com")
    assert b.is_disposable
    assert get.calls.last.request.url.params["email"] == "x+t@mailinator.com"


# ------------------------------------------------------------------ file jobs


@respx.mock
def test_file_status_parses_the_current_fields(api):
    respx.get(f"{BASE}/verify/file/job-1").mock(
        return_value=httpx.Response(
            200,
            json=envelope(
                {
                    "task_id": "job-1",
                    "status": "running",
                    "stage": "retry_tail",
                    "pending_retry_emails": 12,
                    "progress": 90,
                    "email_progress": 91,
                    "chunk_progress": 80,
                    "progress_source": "email",
                    "pause_reason": None,
                    "result_download_available": False,
                    "result_download_unavailable_reason": "not_completed",
                    "capacity_wait": {"waiting_emails": 5},
                    "runtime_hints": {"has_live_execution": True, "inflight_batches": 4},
                    "deliverability_buckets": {"strict_deliverable": 7, "anti_verified": 2},
                    "disposable_charged_emails": 1,
                    "cache_hit_not_charged": 3,
                    "current_attempt": 1,
                }
            ),
        )
    )
    s = api.call("get_file_task_status", "job-1")
    assert s.status == "running" and s.stage == "retry_tail" and s.pending_retry_emails == 12
    assert s.email_progress == 91 and s.progress_source == "email"
    assert s.capacity_wait == {"waiting_emails": 5}
    assert s.runtime_hints["inflight_batches"] == 4
    assert s.deliverability_buckets.anti_verified == 2
    assert s.result_download_available is False
    assert s.cache_hit_not_charged == 3
    assert s.response_metadata.status_code == 200


@respx.mock
def test_get_file_job_status_alias_and_long_polling(api):
    route = respx.get(f"{BASE}/verify/file/job-1").mock(
        return_value=httpx.Response(200, json=envelope({"task_id": "job-1", "status": "completed"}))
    )
    assert api.call("get_file_job_status", "job-1", 60).status == "completed"
    assert route.calls.last.request.url.params["timeout"] == "60"
    api.call("get_file_job_status", "job-1", 90)
    assert route.calls.last.request.url.params["timeout"] == "90"
    with pytest.raises(ValidationError):
        api.call("get_file_job_status", "job-1", 91)
    with pytest.raises(ValidationError):
        api.call("get_file_job_status", "job-1", -1)


@respx.mock
def test_ids_are_escaped_in_paths(api):
    route = respx.get(f"{BASE}/verify/file/a%2Fb%20c").mock(
        return_value=httpx.Response(200, json=envelope({"task_id": "x", "status": "running"}))
    )
    api.call("get_file_task_status", "a/b c")
    assert route.called


@pytest.mark.parametrize("final", ["completed", "completed_with_warning", "failed", "cancelled", "paused"])
@respx.mock
def test_wait_for_file_task_returns_on_every_settled_status(api, clock, final):
    respx.get(f"{BASE}/verify/file/job-1").mock(
        side_effect=[
            httpx.Response(200, json=envelope({"task_id": "job-1", "status": "running"})),
            httpx.Response(200, json=envelope({"task_id": "job-1", "status": "merging"})),
            httpx.Response(200, json=envelope({"task_id": "job-1", "status": final})),
        ]
    )
    assert api.call("wait_for_file_task", "job-1", poll_interval=7).status == final
    assert clock.sleeps == [7, 7]


@respx.mock
def test_wait_for_file_job_alias_and_timeout(api, clock):
    respx.get(f"{BASE}/verify/file/job-1").mock(
        return_value=httpx.Response(200, json=envelope({"task_id": "job-1", "status": "running"}))
    )
    with pytest.raises(TimeoutError):
        api.call("wait_for_file_job", "job-1", poll_interval=5, max_wait=12)


@respx.mock
def test_resume_job(api):
    route = respx.post(f"{BASE}/jobs/job-1/resume").mock(
        return_value=httpx.Response(200, json=envelope({"task_id": "job-1", "status": "processing", "progress": 66}))
    )
    s = api.call("resume_job", "job-1")
    assert route.called and s.status == "processing" and s.progress == 66
    respx.post(f"{BASE}/jobs/nope/resume").mock(
        return_value=httpx.Response(404, json={"success": False, "error": {"code": "JOB_NOT_FOUND", "message": "no"}})
    )
    with pytest.raises(NotFoundError):
        api.call("resume_job", "nope")


# ------------------------------------------------------------------- uploads

UPLOAD_OK = {
    "task_id": "t",
    "file_name": "x.csv",
    "file_size": 1,
    "status": "pending",
    "message": "ok",
    "status_url": "/u",
    "created_at": "now",
    "estimated_count": 1,
    "email_column_candidates": ["email", "backup_email"],
}


@respx.mock
def test_upload_sends_only_the_options_given(api, tmp_path):
    route = respx.post(f"{BASE}/verify/file").mock(return_value=httpx.Response(200, json=envelope(UPLOAD_OK)))
    f = tmp_path / "in.csv"
    f.write_text("email\na@b.co\n")
    r = api.call("upload_file", str(f))
    assert set(multipart_fields(route.calls.last.request)) == {"file"}
    assert r.email_column_candidates == ["email", "backup_email"]
    api.call("upload_file", str(f), check_smtp=False, email_column="email", preserve_original=False)
    fields = multipart_fields(route.calls.last.request)
    assert fields["check_smtp"][1] == b"false"
    assert fields["email_column"][1] == b"email"
    assert fields["preserve_original"][1] == b"false"
    assert b'filename="in.csv"' in fields["file"][0]
    assert fields["file"][1] == b"email\na@b.co\n"
    with pytest.raises(ValidationError):
        api.call("upload_file", str(tmp_path / "missing.csv"))


@respx.mock
def test_a_retried_upload_sends_the_whole_file_again(api, tmp_path, clock):
    route = respx.post(f"{BASE}/verify/file").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json=envelope(UPLOAD_OK))]
    )
    f = tmp_path / "in.csv"
    f.write_text("email\na@b.co\n")
    api.call("upload_file", str(f))
    assert route.call_count == 2
    assert multipart_fields(route.calls[1].request)["file"][1] == b"email\na@b.co\n"


# ----------------------------------------------------------------- downloads


@respx.mock
def test_download_does_not_send_the_api_key_to_another_host(api, tmp_path):
    respx.get(f"{BASE}/verify/file/job-1/results").mock(
        return_value=httpx.Response(307, headers={"Location": f"{STORAGE}/r/job-1.csv?sig=abc"})
    )
    storage = respx.get(f"{STORAGE}/r/job-1.csv").mock(return_value=httpx.Response(200, content=b"csv-data"))
    out = tmp_path / "r.csv"
    assert api.call("download_file_results", "job-1", str(out), valid=True) == str(out)
    assert out.read_bytes() == b"csv-data"
    second = storage.calls.last.request
    assert "bv-api-key" not in {k.lower() for k in second.headers.keys()}
    assert second.url.params["sig"] == "abc"


@respx.mock
def test_download_keeps_the_api_key_on_a_same_origin_redirect(api, tmp_path):
    respx.get(f"{BASE}/verify/file/job-1/results").mock(
        return_value=httpx.Response(307, headers={"Location": "/v1/files/x"})
    )
    second = respx.get(f"{BASE}/files/x").mock(return_value=httpx.Response(200, content=b"ok"))
    out = tmp_path / "r.csv"
    api.call("download_file_results", "job-1", str(out))
    assert second.calls.last.request.headers["BV-API-KEY"] == "test-key"


@respx.mock
def test_download_gives_up_after_too_many_redirects(api, tmp_path):
    respx.get(f"{BASE}/verify/file/job-1/results").mock(
        return_value=httpx.Response(307, headers={"Location": f"{BASE}/verify/file/job-1/results"})
    )
    with pytest.raises(BillionVerifyError) as exc:
        api.call("download_file_results", "job-1", str(tmp_path / "r.csv"))
    assert exc.value.code == "TOO_MANY_REDIRECTS"


@respx.mock
def test_storage_errors_do_not_leak_the_signed_url(api, tmp_path):
    respx.get(f"{BASE}/verify/file/job-1/results").mock(
        return_value=httpx.Response(307, headers={"Location": f"{STORAGE}/r/job-1.csv?X-Amz-Signature=SECRETSIG"})
    )
    respx.get(f"{STORAGE}/r/job-1.csv").mock(side_effect=httpx.ConnectError(f"cannot connect to {STORAGE}/r/job-1.csv?X-Amz-Signature=SECRETSIG"))
    with pytest.raises(BillionVerifyError) as exc:
        api.call("download_file_results", "job-1", str(tmp_path / "r.csv"))
    assert exc.value.code == "NETWORK_ERROR"
    assert "SECRETSIG" not in str(exc.value)
    assert "SECRETSIG" not in exc.value.message
    assert exc.value.__cause__ is None


def test_scrub_drops_url_queries_and_fragments():
    scrub = client_module._scrub
    assert scrub("fail https://h.example/a/b?sig=1&x=2#frag done") == "fail https://h.example/a/b done"
    assert scrub("no url here") == "no url here"
    assert scrub("two http://a/x?q=1 and https://b/y#z") == "two http://a/x and https://b/y"


@respx.mock
def test_download_retries_a_server_error_on_the_first_hop(api, tmp_path, clock):
    route = respx.get(f"{BASE}/verify/file/job-1/results").mock(
        side_effect=[httpx.Response(500), httpx.Response(200, content=b"csv")]
    )
    out = tmp_path / "r.csv"
    api.call("download_file_results", "job-1", str(out))
    assert route.call_count == 2 and out.read_bytes() == b"csv"
    assert clock.sleeps == [2]


# ------------------------------------------------------------------ webhooks

SECRET = "5c609e6893ab3b65ce8940549a030bc165762fe171e0b38f880bd570099619bf"
BODY = '{"event":"file.completed","data":{"job_id":"j1"}}'
NOW = 1_700_000_000


def sign(body=BODY, timestamp="1700000000", secret=SECRET):
    raw = body.encode() if isinstance(body, str) else body
    return "sha256=" + hmac.new(secret.encode(), f"{timestamp}.".encode() + raw, hashlib.sha256).hexdigest()


def delivery(**over):
    args = dict(payload=BODY, signature=sign(), timestamp="1700000000", secret=SECRET, now=NOW)
    args.update(over)
    return verify_webhook_delivery(**args)


def test_delivery_accepts_a_correct_signature():
    assert delivery()
    assert delivery(timestamp=1700000000)
    assert delivery(payload=BODY.encode(), signature=sign(BODY.encode()))


def test_delivery_rejects_changes_to_body_secret_or_timestamp():
    assert not delivery(payload=BODY + " ")
    assert not delivery(secret="other")
    assert not delivery(timestamp="1700000001")


def test_delivery_time_window():
    assert delivery(now=NOW + 300)
    assert not delivery(now=NOW + 301)
    assert not delivery(now=NOW - 301)
    assert delivery(now=NOW + 10_000_000, tolerance=0)
    assert not delivery(now=NOW + 101, tolerance=100)


def test_delivery_rejects_a_blank_secret():
    assert not delivery(secret="", signature=sign(secret=""))
    assert not delivery(secret="   ", signature=sign(secret="   "))
    assert not delivery(secret=None)


@pytest.mark.parametrize("stamp", ["-1", "-9223372036854775808", "+1700000000", "1.7e9", "1700000000.5", "0x10", "", "yesterday", "9" * 40, "١٧٠٠٠٠٠٠٠٠"])
def test_delivery_rejects_malformed_timestamps(stamp):
    assert not delivery(timestamp=stamp, signature=sign(timestamp=stamp), tolerance=0)
    assert not delivery(timestamp=stamp, signature=sign(timestamp=stamp))


def test_delivery_rejects_missing_or_malformed_input():
    assert not delivery(signature=None)
    assert not delivery(timestamp=None)
    assert not delivery(payload=None)
    assert not delivery(signature="sha256=")
    assert not delivery(signature="sha256=zz")


def test_delivery_accepts_a_bare_hex_digest():
    assert delivery(signature=sign().replace("sha256=", ""))


def test_class_level_delivery_helpers_and_the_old_form():
    assert BillionVerify.verify_webhook_delivery(BODY, sign(), "1700000000", SECRET, tolerance=0)
    assert AsyncBillionVerify.verify_webhook_delivery(BODY, sign(), "1700000000", SECRET, tolerance=0)
    legacy = "sha256=" + hmac.new(SECRET.encode(), BODY.encode(), hashlib.sha256).hexdigest()
    assert BillionVerify.verify_webhook_signature(BODY, legacy, SECRET)
    assert not BillionVerify.verify_webhook_signature(BODY, "sha256=" + hmac.new(b"", BODY.encode(), hashlib.sha256).hexdigest(), "")


@respx.mock
def test_list_webhooks_reads_the_webhooks_list(api):
    respx.get(f"{BASE}/webhooks").mock(
        return_value=httpx.Response(
            200,
            json=envelope(
                {
                    "webhooks": [
                        {
                            "id": "w1",
                            "url": "https://x.test/h",
                            "events": ["file.completed"],
                            "is_active": True,
                            "last_delivery_status": "success",
                            "last_delivery_at": "2026-04-01T12:00:00Z",
                            "last_error": None,
                            "created_at": "c",
                            "updated_at": "u",
                        }
                    ],
                    "total": 1,
                }
            ),
        )
    )
    hooks = api.call("list_webhooks")
    assert len(hooks) == 1
    assert hooks[0].secret is None and hooks[0].last_delivery_status == "success"


# -------------------------------------------------------------- domain search


@respx.mock
def test_create_domain_search(api):
    import json

    route = respx.post(f"{BASE}/domain/search").mock(
        return_value=httpx.Response(202, json=envelope({"search_id": "s1", "status": "queued", "domain": "example.com", "credits_reserved": 50, "status_url": "/v1/domain/search/s1"}))
    )
    r = api.call("create_domain_search", "example.com", 10, include_role_based=False, max_pages=50)
    assert json.loads(route.calls.last.request.content) == {
        "domain": "example.com",
        "max_emails": 10,
        "include_role_based": False,
        "max_pages": 50,
    }
    assert r.search_id == "s1" and r.credits_reserved == 50 and r.status == "queued"
    api.call("create_domain_search", "example.com", max_emails=1)
    assert json.loads(route.calls.last.request.content) == {"domain": "example.com", "max_emails": 1}


@pytest.mark.parametrize("bad", [0, 201, -1, None, 1.5, "5", True])
@respx.mock
def test_create_domain_search_checks_max_emails_locally(api, bad):
    route = respx.post(f"{BASE}/domain/search")
    with pytest.raises(ValidationError):
        api.call("create_domain_search", "example.com", bad)
    assert not route.called


@respx.mock
def test_get_and_wait_for_domain_search(api, clock):
    respx.get(f"{BASE}/domain/search/s1").mock(
        side_effect=[
            httpx.Response(200, json=envelope({"search_id": "s1", "status": "queued"})),
            httpx.Response(200, json=envelope({"search_id": "s1", "status": "completed_with_warning", "credits_charged": 5, "result": {"emails": [{"email": "a@example.com"}], "warnings": ["crawl_failed"]}})),
        ]
    )
    done = api.call("wait_for_domain_search", "s1")
    assert done.status == "completed_with_warning" and done.credits_charged == 5
    assert done.result["emails"][0]["email"] == "a@example.com"
    assert clock.sleeps == [5.0]


@respx.mock
def test_wait_for_domain_search_times_out(api, clock):
    respx.get(f"{BASE}/domain/search/s1").mock(
        return_value=httpx.Response(200, json=envelope({"search_id": "s1", "status": "running"}))
    )
    with pytest.raises(TimeoutError):
        api.call("wait_for_domain_search", "s1", poll_interval=5, max_wait=12)


@respx.mock
def test_list_file_jobs(api):
    listing = respx.get(f"{BASE}/verify/file").mock(
        return_value=httpx.Response(
            200,
            json=envelope(
                {
                    "items": [{"task_id": "job-1", "status": "completed", "file_name": "emails.csv", "valid_emails": 8, "completed_at": None}],
                    "has_more": True,
                    "next_cursor": "c2",
                }
            ),
        )
    )
    page = api.call("list_file_jobs", limit=5, status="completed", cursor="c1")
    params = listing.calls.last.request.url.params
    assert (params["limit"], params["status"], params["cursor"]) == ("5", "completed", "c1")
    assert page.has_more and page.next_cursor == "c2"
    assert page.items[0].file_name == "emails.csv" and page.items[0].valid_emails == 8 and page.items[0].completed_at is None
    api.call("list_file_jobs")
    assert dict(listing.calls.last.request.url.params) == {}


@respx.mock
def test_file_status_carries_file_name(api):
    respx.get(f"{BASE}/verify/file/job-1").mock(
        return_value=httpx.Response(200, json=envelope({"task_id": "job-1", "status": "running", "file_name": "emails.csv"}))
    )
    assert api.call("get_file_task_status", "job-1").file_name == "emails.csv"


@respx.mock
def test_domain_search_batch_lifecycle(api, tmp_path):
    import json

    f = tmp_path / "domains.csv"
    f.write_text("domain\nexample.com\n")
    create = respx.post(f"{BASE}/domain/search/batch").mock(
        return_value=httpx.Response(202, json=envelope({"batch_id": "b1", "status": "queued", "total_rows": 1, "unique_domains": 1, "max_emails": 5, "include_role_based": False, "max_pages": 20, "status_url": "/s", "results_url": "/r"}))
    )
    created = api.call("create_domain_search_batch", str(f), max_emails=5, include_role_based=False, max_pages=20, column_map={"domain": "Company Website"})
    assert created.batch_id == "b1" and created.unique_domains == 1 and created.results_url == "/r"
    fields = multipart_fields(create.calls.last.request)
    assert fields["max_emails"][1] == b"5"
    assert fields["include_role_based"][1] == b"false"
    assert fields["max_pages"][1] == b"20"
    assert json.loads(fields["column_map"][1]) == {"domain": "Company Website"}
    assert fields["file"][1] == b"domain\nexample.com\n"
    api.call("create_domain_search_batch", str(f), column_map='{"domain":"X"}')
    assert set(multipart_fields(create.calls.last.request)) == {"file", "column_map"}
    with pytest.raises(ValidationError):
        api.call("create_domain_search_batch", str(f), max_emails=500)

    listing = respx.get(f"{BASE}/domain/search/batch").mock(
        return_value=httpx.Response(200, json=envelope({"items": [{"batch_id": "b1"}], "has_more": True, "next_cursor": "c2"}))
    )
    page = api.call("list_domain_search_batches", limit=5, status="completed", cursor="c1")
    params = listing.calls.last.request.url.params
    assert (params["limit"], params["status"], params["cursor"]) == ("5", "completed", "c1")
    assert page.has_more and page.next_cursor == "c2" and page.items == [{"batch_id": "b1"}]
    api.call("list_domain_search_batches")
    assert dict(listing.calls.last.request.url.params) == {}

    respx.get(f"{BASE}/domain/search/batch/b1").mock(
        return_value=httpx.Response(200, json=envelope({"batch_id": "b1", "status": "running", "max_emails": 5, "progress": {"total_rows": 4, "processed": 3, "found": 2, "emails_returned": 6, "unique_domains": 4}, "credits_charged": 30}))
    )
    status = api.call("get_domain_search_batch", "b1")
    assert status.progress.processed == 3 and status.progress.emails_returned == 6 and status.credits_charged == 30

    respx.get(f"{BASE}/domain/search/batch/b1/results").mock(
        return_value=httpx.Response(200, content=b"row_no,domain\n1,example.com\n", headers={"Content-Type": "text/csv"})
    )
    assert api.call("download_domain_search_batch_results", "b1") == "row_no,domain\n1,example.com\n"
    out = tmp_path / "res.csv"
    assert api.call("download_domain_search_batch_results", "b1", str(out)) == str(out)
    assert out.read_bytes() == b"row_no,domain\n1,example.com\n"


@respx.mock
def test_batch_results_not_ready_is_a_409(api):
    respx.get(f"{BASE}/domain/search/batch/b1/results").mock(
        return_value=httpx.Response(409, json={"success": False, "error": {"code": "NOT_READY", "message": "Results are not ready yet"}})
    )
    with pytest.raises(BillionVerifyError) as exc:
        api.call("download_domain_search_batch_results", "b1")
    assert exc.value.status_code == 409 and exc.value.code == "NOT_READY"


# --------------------------------------------------------------------- health


@respx.mock
def test_health_check_reads_time_and_sends_no_key(api):
    route = respx.get("https://api.billionverify.com/health").mock(
        return_value=httpx.Response(200, json={"status": "ok", "time": 1705319400})
    )
    h = api.call("health_check")
    assert h.status == "ok" and h.time == 1705319400
    assert "bv-api-key" not in {k.lower() for k in route.calls.last.request.headers.keys()}


# ---------------------------------------------------------------------- errors


@respx.mock
def test_error_message_falls_back_to_the_top_level_message(api):
    respx.get(f"{BASE}/credits").mock(return_value=httpx.Response(400, json={"success": False, "message": "top level"}))
    with pytest.raises(ValidationError) as exc:
        api.call("get_credits")
    assert exc.value.message == "top level"


@respx.mock
def test_rate_limit_after_the_retries(api, clock):
    route = respx.get(f"{BASE}/credits").mock(
        return_value=httpx.Response(429, json={"error": {"code": "RATE_LIMIT_EXCEEDED", "message": "slow"}}, headers={"Retry-After": "3"})
    )
    harness = Harness(api.mode, retries=3)
    with pytest.raises(RateLimitError) as exc:
        harness.call("get_credits")
    assert exc.value.retry_after == 3
    assert route.call_count == 3
    assert clock.sleeps == [3, 3]


def test_versions_agree():
    import billionverify

    assert billionverify.__version__ == client_module.SDK_VERSION
    with open("pyproject.toml") as fh:
        assert f'version = "{client_module.SDK_VERSION}"' in fh.read()
