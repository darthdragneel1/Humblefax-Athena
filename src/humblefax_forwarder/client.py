"""HumbleFax REST API v1 client with rate limiting and retries."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MAX_ATTACHMENT_BYTES = 52_428_800  # 50 MB limit documented by HumbleFax


class HumbleFaxAPIError(Exception):
    """Raised when the HumbleFax API returns an unexpected or error response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        response_body: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class _RateLimiter:
    """Thread-safe pacer to stay below HumbleFax's 5 req/sec IP block limit."""

    def __init__(self, requests_per_second: float = 4.0) -> None:
        if requests_per_second <= 0:
            raise ValueError("requests_per_second must be positive")
        self._min_interval = 1.0 / requests_per_second
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                if now >= self._next_allowed:
                    self._next_allowed = now + self._min_interval
                    return
                wait_seconds = self._next_allowed - now
            time.sleep(wait_seconds)


class HumbleFaxClient:
    """HTTP client for https://api.humblefax.com using HTTP Basic Authentication."""

    def __init__(
        self,
        access_key: str,
        secret_key: str,
        *,
        base_url: str = "https://api.humblefax.com",
        requests_per_second: float = 4.0,
        timeout: httpx.Timeout | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._rate_limiter = _RateLimiter(requests_per_second=requests_per_second)
        default_timeout = timeout or httpx.Timeout(
            connect=15.0,
            read=120.0,  # Attachment validation can take up to 60s during peak hours
            write=60.0,
            pool=15.0,
        )
        self._client = httpx.Client(
            base_url=self._base_url,
            auth=(access_key, secret_key),
            timeout=default_timeout,
            follow_redirects=True,
            transport=transport,
        )

    def __enter__(self) -> HumbleFaxClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        retries: int = 3,
        **kwargs: Any,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            self._rate_limiter.acquire()
            try:
                response = self._client.request(method, path, **kwargs)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < retries:
                    delay = min(2**attempt, 10)
                    logger.warning(
                        "Transport error calling %s %s (attempt %d/%d): %s; retrying in %ss",
                        method,
                        path,
                        attempt + 1,
                        retries + 1,
                        exc,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                raise HumbleFaxAPIError(f"Transport error calling {method} {path}: {exc}") from exc

            if response.status_code == 429 or response.status_code >= 500:
                if attempt < retries:
                    delay = min(2**attempt, 10)
                    logger.warning(
                        "HumbleFax %s %s returned HTTP %d (attempt %d/%d); retrying in %ss",
                        method,
                        path,
                        response.status_code,
                        attempt + 1,
                        retries + 1,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                raise HumbleFaxAPIError(
                    f"HumbleFax API error {response.status_code} on {method} {path}: {response.text}",
                    status_code=response.status_code,
                    response_body=response.text,
                )

            if not (200 <= response.status_code < 300):
                raise HumbleFaxAPIError(
                    f"HumbleFax API error {response.status_code} on {method} {path}: {response.text}",
                    status_code=response.status_code,
                    response_body=response.text,
                )

            return response

        raise HumbleFaxAPIError(f"Request {method} {path} failed: {last_exc}")

    @staticmethod
    def _parse_json_data(response: httpx.Response, context: str) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise HumbleFaxAPIError(
                f"Invalid JSON returned from {context}",
                status_code=response.status_code,
                response_body=response.text,
            ) from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise HumbleFaxAPIError(
                f"Unexpected response envelope from {context}: {payload!r}",
                status_code=response.status_code,
                response_body=response.text,
            )
        return payload["data"]

    def get_incoming_fax(self, incoming_fax_id: str | int) -> dict[str, Any]:
        """Fetch metadata for a single incoming fax via GET /incomingFax/{id}."""
        response = self._request("GET", f"/incomingFax/{incoming_fax_id}")
        data = self._parse_json_data(response, f"GET /incomingFax/{incoming_fax_id}")
        fax = data.get("incomingFax") or data.get("IncomingFax")
        if not isinstance(fax, dict):
            raise HumbleFaxAPIError(
                f"Missing incomingFax object in response for {incoming_fax_id}",
                status_code=response.status_code,
                response_body=response.text,
            )
        return fax

    def download_incoming_fax(
        self,
        incoming_fax_id: str | int,
        *,
        file_format: str = "pdf",
    ) -> bytes:
        """Download incoming fax document bytes via GET /incomingFax/{id}/download."""
        if file_format not in ("pdf", "tiff"):
            raise ValueError(f"Unsupported file_format {file_format!r}; must be 'pdf' or 'tiff'")
        response = self._request(
            "GET",
            f"/incomingFax/{incoming_fax_id}/download",
            params={"fileFormat": file_format},
        )
        content = response.content
        if not content:
            raise HumbleFaxAPIError(
                f"Empty document returned for incomingFax {incoming_fax_id}",
                status_code=response.status_code,
            )
        if len(content) > MAX_ATTACHMENT_BYTES:
            raise HumbleFaxAPIError(
                f"Downloaded fax {incoming_fax_id} exceeds {MAX_ATTACHMENT_BYTES} bytes ({len(content)} bytes)"
            )
        return content

    def list_incoming_faxes(
        self,
        *,
        time_from: int | None = None,
        time_to: int | None = None,
        from_number: int | None = None,
        to_number: int | None = None,
    ) -> list[dict[str, Any]]:
        """List incoming faxes via GET /incomingFaxes."""
        params: dict[str, Any] = {}
        if time_from is not None:
            params["timeFrom"] = int(time_from)
        if time_to is not None:
            params["timeTo"] = int(time_to)
        if from_number is not None:
            params["fromNumber"] = int(from_number)
        if to_number is not None:
            params["toNumber"] = int(to_number)

        response = self._request("GET", "/incomingFaxes", params=params)
        data = self._parse_json_data(response, "GET /incomingFaxes")
        faxes = data.get("incomingFaxes", [])
        if not isinstance(faxes, list):
            raise HumbleFaxAPIError(
                f"Unexpected incomingFaxes list in response: {data!r}",
                status_code=response.status_code,
                response_body=response.text,
            )
        return faxes

    def quick_send_fax(
        self,
        recipients: list[int],
        attachment_bytes: bytes,
        filename: str,
        *,
        include_coversheet: bool = False,
        from_number: int | None = None,
        resolution: str = "Fine",
        page_size: str = "Letter",
        uuid: str | None = None,
        to_name: str | None = None,
        from_name: str | None = None,
        subject: str | None = None,
        message: str | None = None,
        company_info: str | None = None,
    ) -> dict[str, Any]:
        """Send a fax in a single API call via POST /quickSendFax."""
        if not recipients:
            raise ValueError("recipients must contain at least one fax number")
        if len(recipients) > 3:
            raise ValueError("QuickSendFax allows at most 3 recipients per call")
        if not attachment_bytes and not include_coversheet:
            raise ValueError("At least one attachment is required when include_coversheet=False")
        if len(attachment_bytes) > MAX_ATTACHMENT_BYTES:
            raise ValueError(
                f"Attachment size {len(attachment_bytes)} exceeds HumbleFax 50 MB limit"
            )

        json_payload: dict[str, Any] = {
            "recipients": [int(n) for n in recipients],
            "includeCoversheet": bool(include_coversheet),
            "resolution": resolution,
            "pageSize": page_size,
        }
        if from_number is not None:
            json_payload["fromNumber"] = int(from_number)
        if uuid:
            json_payload["uuid"] = uuid[:100]
        if to_name:
            json_payload["toName"] = to_name[:245]
        if from_name:
            json_payload["fromName"] = from_name[:245]
        if subject:
            json_payload["subject"] = subject[:1045]
        if message:
            json_payload["message"] = message[:9945]
        if company_info:
            json_payload["companyInfo"] = company_info[:2500]

        content_type = "image/tiff" if filename.lower().endswith((".tif", ".tiff")) else "application/pdf"
        files = {
            filename: (filename, attachment_bytes, content_type),
        }
        response = self._request(
            "POST",
            "/quickSendFax",
            data={"jsonData": json.dumps(json_payload)},
            files=files,
        )
        data = self._parse_json_data(response, "POST /quickSendFax")
        fax = data.get("fax") or data.get("sentFax")
        return fax if isinstance(fax, dict) else data

    def create_webhook(
        self,
        url: str,
        *,
        subscriptions: list[str] | None = None,
    ) -> dict[str, Any]:
        """Register a webhook subscription via POST /webhook."""
        payload = {
            "url": url,
            "subscriptions": subscriptions or ["IncomingFax.SendComplete"],
        }
        response = self._request("POST", "/webhook", json=payload)
        data = self._parse_json_data(response, "POST /webhook")
        webhook = data.get("webhook")
        return webhook if isinstance(webhook, dict) else data

    def list_webhooks(self) -> list[dict[str, Any]]:
        """List active webhook URLs via GET /webhooks."""
        response = self._request("GET", "/webhooks")
        data = self._parse_json_data(response, "GET /webhooks")
        webhooks = data.get("webhooks", [])
        if not isinstance(webhooks, list):
            raise HumbleFaxAPIError(
                f"Unexpected webhooks list in response: {data!r}",
                status_code=response.status_code,
                response_body=response.text,
            )
        return webhooks

    def delete_webhook(self, webhook_id: str | int) -> dict[str, Any]:
        """Delete a webhook subscription via DELETE /webhook/{webhookId}."""
        response = self._request("DELETE", f"/webhook/{webhook_id}")
        return self._parse_json_data(response, f"DELETE /webhook/{webhook_id}")
