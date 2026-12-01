"""Tests for FastAPI webhook server."""

import httpx
from fastapi.testclient import TestClient

from humblefax_forwarder.client import HumbleFaxClient
from humblefax_forwarder.config import Settings
from humblefax_forwarder.forwarder import FaxForwarder
from humblefax_forwarder.server import create_app
from humblefax_forwarder.store import ForwardedFaxStore


def _build_test_client(tmp_path, *, webhook_secret: str | None = None):
    sent_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent_count
        if request.url.path.endswith("/download"):
            return httpx.Response(200, content=b"%PDF-1.4\nwebhook-pdf")
        if request.url.path == "/quickSendFax":
            sent_count += 1
            return httpx.Response(200, json={"data": {"fax": {"id": 5000 + sent_count}}})
        return httpx.Response(404)

    settings = Settings(
        access_key="key",
        secret_key="secret",
        forward_to_number=18334559540,
        state_db_path=tmp_path / "webhook.db",
        webhook_secret=webhook_secret,
    )
    store = ForwardedFaxStore(settings.state_db_path)
    hf_client = HumbleFaxClient(
        "key", "secret", requests_per_second=1000.0, transport=httpx.MockTransport(handler)
    )
    forwarder = FaxForwarder(hf_client, store, settings)
    app = create_app(settings=settings, forwarder=forwarder)
    return TestClient(app), store, hf_client, lambda: sent_count


def test_webhook_forwards_incoming_and_ignores_sent(tmp_path):
    test_client, store, hf_client, get_sent_count = _build_test_client(tmp_path)
    try:
        with test_client as client:
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["forward_to"] == 18334559540

            # SentFax event should be ignored with 200 OK
            r_sent = client.post(
                "/webhook/humblefax",
                json={"type": "SentFax.SendComplete", "data": {"SentFax": {"id": 123}}},
            )
            assert r_sent.status_code == 200
            assert r_sent.json()["status"] == "ignored"
            assert get_sent_count() == 0

            # IncomingFax event triggers background forwarding
            r_in = client.post(
                "/webhook/humblefax",
                json={
                    "type": "IncomingFax.SendComplete",
                    "data": {
                        "IncomingFax": {
                            "id": 54321,
                            "status": "success",
                            "time": "1705092039",
                            "toNumber": "12013992814",
                            "fromNumber": "12125554455",
                            "numPages": 2,
                        }
                    },
                    "webhookMsgId": "msg-1",
                },
            )
            assert r_in.status_code == 200
            assert r_in.json()["status"] == "accepted"
            assert get_sent_count() == 1

            record = store.get_record("54321")
            assert record is not None
            assert record["status"] == "forwarded"
            assert record["sent_fax_id"] == "5001"

            # Duplicate webhook delivery should not forward again
            r_dup = client.post(
                "/webhook/humblefax",
                json={
                    "type": "IncomingFax.SendComplete",
                    "data": {"incomingFax": {"id": 54321, "toNumber": "12013992814"}},
                },
            )
            assert r_dup.status_code == 200
            assert r_dup.json()["status"] == "duplicate"
            assert get_sent_count() == 1
    finally:
        hf_client.close()
        store.close()


def test_webhook_secret_enforcement(tmp_path):
    test_client, store, hf_client, _ = _build_test_client(tmp_path, webhook_secret="s3cr3t")
    payload = {
        "type": "IncomingFax.SendComplete",
        "data": {"IncomingFax": {"id": 888, "toNumber": "12013992814"}},
    }
    try:
        with test_client as client:
            assert client.post("/webhook/humblefax", json=payload).status_code == 401
            assert client.post("/webhook/humblefax?token=wrong", json=payload).status_code == 401

            ok_query = client.post("/webhook/humblefax?token=s3cr3t", json=payload)
            assert ok_query.status_code == 200

            ok_header = client.post(
                "/webhook/humblefax",
                headers={"X-Webhook-Token": "s3cr3t"},
                json=payload,
            )
            assert ok_header.status_code == 200
    finally:
        hf_client.close()
        store.close()
