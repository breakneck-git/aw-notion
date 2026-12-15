"""The heartbeat is a dead-man signal: its own failure must never break the sync
nor leak the URL, which embeds a secret token."""

import logging

import pytest
import requests
import responses

from aw_notion.heartbeat import send_heartbeat

URL = "http://monitor.example/api/push/s3cr3t-token?status=up"


@responses.activate
def test_sends_one_get_to_the_configured_url():
    responses.get(URL, json={"ok": True})
    send_heartbeat(URL)
    assert [c.request.url for c in responses.calls] == [URL]


@responses.activate
def test_empty_url_means_disabled():
    send_heartbeat("")
    assert len(responses.calls) == 0


@pytest.mark.parametrize(
    "reply",
    [
        {"status": 404},
        {"status": 503},
        {"body": requests.ConnectionError(f"cannot reach {URL}")},
        {"body": requests.Timeout(f"timeout for {URL}")},
    ],
)
@responses.activate
def test_failure_is_a_warning_without_the_token(reply, caplog):
    responses.get(URL, **reply)
    with caplog.at_level(logging.WARNING):
        send_heartbeat(URL)
    assert "heartbeat" in caplog.text
    assert "s3cr3t" not in caplog.text


def test_malformed_url_does_not_raise(caplog):
    send_heartbeat("not-a-url-s3cr3t")
    assert "heartbeat" in caplog.text
    assert "s3cr3t" not in caplog.text
