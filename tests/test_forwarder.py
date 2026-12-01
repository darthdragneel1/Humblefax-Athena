"""Tests for FaxForwarder orchestrator."""

import json

import httpx

from humblefax_forwarder.client import HumbleFaxClient
from humblefax_forwarder.config import Settings
from humblefax_forwarder.forwarder import FaxForwarder
from humblefax_forwarder.store import ForwardedFaxStore


def _make_settings(tmp_path, **overrides) -> Settings:
    defaults = dict(
        access_key="key",
        secret_key="secret",
        forward_to_number=18334559540,
        state_db_path=tmp_path / "fwd.db",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_forward_fax_success_and_deduplication(tmp_path):
    calls: list[str] = []
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/incomingFax/54321":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "incomingFax": {
                            "id": 54321,
                            "status": "success",
                            "time": "1705092039",
                            "toNumber": "12013992814",
                            "fromNumber": "12125554455",
                            "numPages": 3,
                        }
                    }
                },
            )
        if request.url.path == "/incomingFax/54321/download":
            return httpx.Response(200, content=b"%PDF-1.4\nhello")
        if request.url.path == "/quickSendFax":
            raw_body = request.read().decode("latin1")
            # Extract jsonData field from multipart payload
            marker = 'name="jsonData"\r\n\r\n'
            start = raw_body.index(marker) + len(marker)
            end = raw_body.index("\r\n--", start)
            sent_payloads.append(json.loads(raw_body[start:end]))
            return httpx.Response(200, json={"data": {"fax": {"id": 777777, "status": "in progress"}}})
        return httpx.Response(404)

    settings = _make_settings(tmp_path)
    store = ForwardedFaxStore(settings.state_db_path)
    client = HumbleFaxClient(
        "key", "secret", requests_per_second=1000.0, transport=httpx.MockTransport(handler)
    )
    try:
        forwarder = FaxForwarder(client, store, settings)
        result1 = forwarder.forward_fax("54321")
        assert result1.outcome == "forwarded"
        assert result1.sent_fax_id == "777777"
        assert sent_payloads[0]["recipients"] == [18334559540]
        assert sent_payloads[0]["fromNumber"] == 12125554455
        assert sent_payloads[0]["fromName"] == "12125554455"
        assert sent_payloads[0]["includeCoversheet"] is False
        assert sent_payloads[0]["uuid"] == "fwd-54321"

        # Second attempt with same ID must be deduplicated without downloading or sending
        result2 = forwarder.forward_fax("54321", metadata={"id": 54321, "toNumber": "12013992814"})
        assert result2.outcome == "duplicate"
        assert calls.count("POST /quickSendFax") == 1
    finally:
        client.close()
        store.close()


def test_loop_prevention_skips_target_number(tmp_path):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500)

    settings = _make_settings(tmp_path)
    store = ForwardedFaxStore(settings.state_db_path)
    client = HumbleFaxClient(
        "key", "secret", requests_per_second=1000.0, transport=httpx.MockTransport(handler)
    )
    try:
        forwarder = FaxForwarder(client, store, settings)
        result = forwarder.forward_fax(
            "99",
            metadata={"id": 99, "status": "success", "toNumber": "18334559540"},
        )
        assert result.outcome == "skipped"
        assert "loop prevention" in result.detail.lower()
        assert calls == []
    finally:
        client.close()
        store.close()


def test_partial_fax_skipped_when_disabled(tmp_path):
    settings = _make_settings(tmp_path, forward_partial_faxes=False)
    store = ForwardedFaxStore(settings.state_db_path)
    client = HumbleFaxClient(
        "key",
        "secret",
        requests_per_second=1000.0,
        transport=httpx.MockTransport(lambda _: httpx.Response(500)),
    )
    try:
        forwarder = FaxForwarder(client, store, settings)
        result = forwarder.forward_fax(
            "101",
            metadata={"id": 101, "status": "partial fax received", "toNumber": "12013992814"},
        )
        assert result.outcome == "skipped"
        assert "partial" in result.detail.lower()
    finally:
        client.close()
        store.close()


def _extract_quick_send_json(request: httpx.Request) -> dict:
    raw_body = request.read().decode("latin1")
    marker = 'name="jsonData"\r\n\r\n'
    start = raw_body.index(marker) + len(marker)
    end = raw_body.index("\r\n--", start)
    return json.loads(raw_body[start:end])


def test_fallback_to_default_from_number_on_400_and_cache(tmp_path):
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/download"):
            return httpx.Response(200, content=b"%PDF-1.4\nhello")
        if request.url.path == "/quickSendFax":
            payload = _extract_quick_send_json(request)
            sent_payloads.append(payload)
            if payload.get("fromNumber") != 13133705660:
                return httpx.Response(400, json={"error": "fromNumber not assigned to account"})
            return httpx.Response(200, json={"data": {"fax": {"id": 888000 + len(sent_payloads)}}})
        return httpx.Response(404)

    settings = _make_settings(tmp_path)
    store = ForwardedFaxStore(settings.state_db_path)
    client = HumbleFaxClient(
        "key", "secret", requests_per_second=1000.0, transport=httpx.MockTransport(handler)
    )
    try:
        forwarder = FaxForwarder(client, store, settings)

        # First fax tries original fromNumber (12125554455), gets 400, falls back to 13133705660
        res1 = forwarder.forward_fax(
            "201",
            metadata={
                "id": 201,
                "status": "success",
                "toNumber": "12013992814",
                "fromNumber": "12125554455",
                "fromNameIdentity": "Clinic Fax",
            },
        )
        assert res1.outcome == "forwarded"
        assert len(sent_payloads) == 2
        assert sent_payloads[0]["fromNumber"] == 12125554455
        assert sent_payloads[1]["fromNumber"] == 13133705660
        assert sent_payloads[1]["fromName"] == "Clinic Fax (12125554455)"

        # Second fax skips trying external number and sends directly from 13133705660
        res2 = forwarder.forward_fax(
            "202",
            metadata={
                "id": 202,
                "status": "success",
                "toNumber": "12013992814",
                "fromNumber": "16465550199",
            },
        )
        assert res2.outcome == "forwarded"
        assert len(sent_payloads) == 3
        assert sent_payloads[2]["fromNumber"] == 13133705660
        assert sent_payloads[2]["fromName"] == "16465550199"
    finally:
        client.close()
        store.close()


def test_try_original_from_number_disabled_uses_fallback(tmp_path):
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/download"):
            return httpx.Response(200, content=b"%PDF-1.4\nhello")
        if request.url.path == "/quickSendFax":
            payload = _extract_quick_send_json(request)
            sent_payloads.append(payload)
            return httpx.Response(200, json={"data": {"fax": {"id": 9001}}})
        return httpx.Response(404)

    settings = _make_settings(tmp_path, try_original_from_number=False)
    store = ForwardedFaxStore(settings.state_db_path)
    client = HumbleFaxClient(
        "key", "secret", requests_per_second=1000.0, transport=httpx.MockTransport(handler)
    )
    try:
        forwarder = FaxForwarder(client, store, settings)
        res = forwarder.forward_fax(
            "301",
            metadata={
                "id": 301,
                "status": "success",
                "toNumber": "12013992814",
                "fromNumber": "12125554455",
            },
        )
        assert res.outcome == "forwarded"
        assert len(sent_payloads) == 1
        assert sent_payloads[0]["fromNumber"] == 13133705660
        assert sent_payloads[0]["fromName"] == "12125554455"
    finally:
        client.close()
        store.close()
