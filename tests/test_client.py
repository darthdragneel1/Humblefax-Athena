"""Tests for HumbleFaxClient using httpx.MockTransport."""

import base64
import json

import httpx
import pytest

from humblefax_forwarder.client import MAX_ATTACHMENT_BYTES, HumbleFaxAPIError, HumbleFaxClient


def test_basic_auth_and_download_and_quick_send():
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.path == "/incomingFax/54321/download":
            assert request.url.params.get("fileFormat") == "pdf"
            return httpx.Response(200, content=b"%PDF-1.4\nfake-pdf-bytes")

        if request.url.path == "/quickSendFax":
            body = request.read()
            assert b"jsonData" in body
            assert b"18334559540" in body
            assert b"incoming_fax_54321.pdf" in body
            assert b"%PDF-1.4\nfake-pdf-bytes" in body
            return httpx.Response(
                200,
                json={
                    "data": {
                        "result": "Fax sent to queue",
                        "fax": {"id": 999888, "status": "in progress"},
                    }
                },
            )

        if request.url.path == "/incomingFaxes":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "numResults": 1,
                        "incomingFaxIds": ["54321"],
                        "incomingFaxes": [{"id": 54321, "status": "success"}],
                    }
                },
            )

        if request.url.path == "/webhook" and request.method == "POST":
            payload = json.loads(request.read().decode("utf-8"))
            assert payload["url"] == "https://example.com/webhook/humblefax"
            assert payload["subscriptions"] == ["IncomingFax.SendComplete"]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "webhook": {
                            "id": 77,
                            "url": payload["url"],
                            "subscriptions": payload["subscriptions"],
                        }
                    }
                },
            )

        if request.url.path == "/webhooks" and request.method == "GET":
            return httpx.Response(200, json={"data": {"numResults": 0, "webhooks": []}})

        if request.url.path == "/webhook/77" and request.method == "DELETE":
            return httpx.Response(200, json={"data": {"result": "Webhook URL successfully deleted."}})

        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(handler)
    with HumbleFaxClient(
        "myAccessKey",
        "mySecretKey",
        requests_per_second=1000.0,
        transport=transport,
    ) as client:
        pdf = client.download_incoming_fax("54321")
        assert pdf.startswith(b"%PDF-1.4")

        sent = client.quick_send_fax(
            recipients=[18334559540],
            attachment_bytes=pdf,
            filename="incoming_fax_54321.pdf",
            include_coversheet=False,
        )
        assert sent["id"] == 999888

        listed = client.list_incoming_faxes(time_from=100, time_to=200)
        assert len(listed) == 1

        wh = client.create_webhook("https://example.com/webhook/humblefax")
        assert wh["id"] == 77
        assert client.list_webhooks() == []
        deleted = client.delete_webhook(77)
        assert "deleted" in deleted["result"].lower()

    expected_auth = "Basic " + base64.b64encode(b"myAccessKey:mySecretKey").decode("ascii")
    assert all(req.headers.get("authorization") == expected_auth for req in seen_requests)


def test_retries_on_rate_limit_and_raises_on_4xx(monkeypatch):
    monkeypatch.setattr("humblefax_forwarder.client.time.sleep", lambda _: None)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path == "/incomingFax/1":
            if calls == 1:
                return httpx.Response(429, text="rate limited")
            return httpx.Response(200, json={"data": {"incomingFax": {"id": 1, "status": "success"}}})
        return httpx.Response(400, text="bad request")

    with HumbleFaxClient(
        "k",
        "s",
        requests_per_second=1000.0,
        transport=httpx.MockTransport(handler),
    ) as client:
        fax = client.get_incoming_fax(1)
        assert fax["id"] == 1
        assert calls == 2

        with pytest.raises(HumbleFaxAPIError) as exc_info:
            client.get_incoming_fax(999)
        assert exc_info.value.status_code == 400


def test_oversized_download_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (MAX_ATTACHMENT_BYTES + 1))

    with HumbleFaxClient(
        "k",
        "s",
        requests_per_second=1000.0,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(HumbleFaxAPIError, match="exceeds"):
            client.download_incoming_fax(123)
