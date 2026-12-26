from __future__ import annotations

from unittest.mock import patch

import pytest

from lib.retry import with_retry


class StructuredFailure(RuntimeError):
    def __init__(self, marker: object, status: int):
        super().__init__("structured provider failure")
        self.marker = marker
        self.status = status


def test_exhausted_retry_preserves_original_exception_identity():
    failure = StructuredFailure(object(), 503)
    calls = 0

    def fail():
        nonlocal calls
        calls += 1
        raise failure

    with patch("lib.retry.time.sleep"), patch("lib.retry.random.uniform", return_value=0.0):
        with pytest.raises(StructuredFailure) as caught:
            with_retry(fail, max_retries=1, base_delay=0.1)

    assert caught.value is failure
    assert calls == 2


@pytest.mark.parametrize("message", ["invoice 500", "quota reached", "request 429"])
def test_unstructured_message_text_is_not_retry_authority(message):
    calls = 0

    def fail():
        nonlocal calls
        calls += 1
        raise RuntimeError(message)

    with pytest.raises(RuntimeError, match=message):
        with_retry(fail, max_retries=3, base_delay=0.0)
    assert calls == 1


def test_deadline_prevents_an_additional_attempt_or_sleep():
    failure = StructuredFailure(object(), 503)
    with patch("lib.retry.time.sleep") as sleep, patch(
        "lib.retry.time.monotonic", side_effect=[0.0, 2.0]
    ):
        with pytest.raises(StructuredFailure) as caught:
            with_retry(lambda: (_ for _ in ()).throw(failure),
                       max_retries=5, deadline=1.0)
    assert caught.value is failure
    sleep.assert_not_called()


def test_retry_after_exceeding_max_delay_fails_without_sleep_or_retry():
    class HeadersFailure(StructuredFailure):
        headers = {"Retry-After": "40"}

    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise HeadersFailure(object(), 429)
        return "ok"

    with patch("lib.retry.time.sleep") as sleep:
        with pytest.raises(HeadersFailure, match="retry_after_exceeds_max_delay"):
            with_retry(operation, max_retries=1, base_delay=1.0, max_delay=30.0)
    assert calls == 1
    sleep.assert_not_called()


def test_retry_after_is_a_minimum_not_a_cap():
    class HeadersFailure(StructuredFailure):
        headers = {"Retry-After": "5"}

    calls = []
    def operation():
        calls.append(1)
        if len(calls) == 1:
            raise HeadersFailure(object(), 429)
        return "ok"

    with patch("lib.retry.time.sleep") as sleep, patch("lib.retry.random.uniform", return_value=0.0):
        assert with_retry(operation, max_retries=1, base_delay=1.0, max_delay=30.0) == "ok"
    sleep.assert_called_once_with(5.0)


def test_http_error_retains_named_retry_after_refusal():
    from urllib.error import HTTPError

    failure = HTTPError("https://example.invalid", 429, "synthetic", {"Retry-After": "40"}, None)
    with patch("lib.retry.time.sleep") as sleep:
        with pytest.raises(HTTPError, match="retry_after_exceeds_max_delay") as caught:
            with_retry(lambda: (_ for _ in ()).throw(failure), max_retries=1, max_delay=30)
    assert caught.value is failure
    assert failure.retry_refusal.startswith("retry_after_exceeds_max_delay")
    sleep.assert_not_called()


def test_retry_after_past_deadline_does_not_sleep_or_retry():
    from itertools import chain, repeat
    class HeadersFailure(StructuredFailure):
        headers = {"Retry-After": "60"}

    failure = HeadersFailure(object(), 429)
    calls = []
    with patch("lib.retry.time.sleep") as sleep, patch("lib.retry.time.monotonic", side_effect=chain([0.0, 1.0], repeat(1.0))):
        with pytest.raises(HeadersFailure, match="retry_after_exceeds_deadline") as caught:
            with_retry(lambda: (calls.append(1), (_ for _ in ()).throw(failure)),
                       max_retries=3, deadline=2.0)
    assert caught.value is failure and calls == [1]
    sleep.assert_not_called()


def test_retry_after_exceeding_default_budget_refuses_without_sleep():
    class HeadersFailure(StructuredFailure):
        headers = {"Retry-After": "25"}

    failure = HeadersFailure(object(), 429)
    calls = []
    with patch("lib.retry.time.sleep") as sleep, patch("lib.retry.time.monotonic", side_effect=[0.0, 110.0]):
        with pytest.raises(HeadersFailure, match="retry_after_exceeds_deadline") as caught:
            with_retry(lambda: (calls.append(1), (_ for _ in ()).throw(failure)),
                       max_retries=3, max_delay=30.0)
    assert caught.value is failure and calls == [1]
    sleep.assert_not_called()


def test_deadline_bounds_timeout_and_rejects_an_expired_request():
    from lib.retry import request_timeout

    with patch("lib.retry.time.monotonic", return_value=1.0):
        assert request_timeout(30, 4.0) == 3.0
        assert request_timeout(2, 4.0) == 2
        assert request_timeout(2, None) == 2
        with pytest.raises(TimeoutError, match="deadline"):
            request_timeout(30, 1.0)


def test_non_idempotent_operation_does_not_retry():
    failure = StructuredFailure(object(), 503)
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        raise failure

    with pytest.raises(StructuredFailure) as caught:
        with_retry(operation, max_retries=3, idempotent=False)
    assert caught.value is failure
    assert calls == 1


@pytest.mark.parametrize("base_delay", [float("inf"), float("nan"), -1.0])
def test_retry_rejects_unbounded_delay(base_delay):
    with pytest.raises(ValueError, match="delay"):
        with_retry(lambda: None, base_delay=base_delay)


def test_outlook_retry_log_contains_named_failure(capsys):
    calls = 0
    def operation():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("outlookctl_mail: missing message ID")
        return "ok"
    assert with_retry(operation, max_retries=1, base_delay=0, label="outlookctl_mail",
                      context="pipeline.outlookctl_mail", retryable_exceptions=(RuntimeError,)) == "ok"
    assert "outlookctl_mail: missing message ID" in capsys.readouterr().err


def test_retry_refuses_when_remaining_budget_cannot_support_another_attempt(capsys):
    failure = RuntimeError("outlookctl_mail: timeout")
    calls = 0
    def operation():
        nonlocal calls
        calls += 1
        raise failure
    with patch("lib.retry.time.monotonic", side_effect=[0.0, 54.0]):
        with pytest.raises(RuntimeError) as caught:
            with_retry(operation, max_retries=3, base_delay=1, deadline=60,
                       label="outlookctl_mail", min_retry_remaining=10,
                       retryable_exceptions=(RuntimeError,))
    assert caught.value is failure and calls == 1
    assert "retry budget insufficient" in capsys.readouterr().err


def test_retry_rejects_unbounded_minimum_remaining_budget():
    with pytest.raises(ValueError, match="min_retry_remaining"):
        with_retry(lambda: None, min_retry_remaining=-1)
