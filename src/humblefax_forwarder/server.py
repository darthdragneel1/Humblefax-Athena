"""FastAPI webhook receiver for HumbleFax IncomingFax.SendComplete events."""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from .client import HumbleFaxClient
from .config import Settings
from .forwarder import FaxForwarder
from .store import ForwardedFaxStore

logger = logging.getLogger(__name__)


def _verify_webhook_token(request: Request, expected_secret: str | None) -> None:
    if not expected_secret:
        return
    provided = (
        request.query_params.get("token")
        or request.headers.get("X-Webhook-Token")
        or ""
    )
    if not provided or not hmac.compare_digest(provided, expected_secret):
        raise HTTPException(status_code=401, detail="Invalid or missing webhook token")


def create_app(
    settings: Settings | None = None,
    forwarder: FaxForwarder | None = None,
) -> FastAPI:
    """Create the FastAPI application for receiving HumbleFax webhooks."""
    resolved_settings = settings or (
        forwarder.settings if forwarder is not None else Settings.from_env()
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_resources = forwarder is None
        if forwarder is not None:
            app.state.forwarder = forwarder
            client: HumbleFaxClient | None = None
            store: ForwardedFaxStore | None = None
        else:
            store = ForwardedFaxStore(resolved_settings.state_db_path)
            client = HumbleFaxClient(
                access_key=resolved_settings.access_key,
                secret_key=resolved_settings.secret_key,
                base_url=resolved_settings.base_url,
            )
            app.state.forwarder = FaxForwarder(client, store, resolved_settings)

        try:
            yield
        finally:
            if owns_resources:
                if client is not None:
                    client.close()
                if store is not None:
                    store.close()

    app = FastAPI(
        title="HumbleFax Incoming Fax Forwarder",
        version="0.1.0",
        lifespan=lifespan,
    )

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "forward_to": resolved_settings.forward_to_number,
        }

    @app.post("/webhook/humblefax")
    async def handle_humblefax_webhook(
        request: Request,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        _verify_webhook_token(request, resolved_settings.webhook_secret)

        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc

        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object")

        event_type = payload.get("type")
        if event_type != "IncomingFax.SendComplete":
            logger.debug("Ignoring webhook event type %r", event_type)
            return {"status": "ignored", "event_type": event_type}

        data = payload.get("data")
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="Missing 'data' object in webhook payload")

        fax_data = data.get("IncomingFax") or data.get("incomingFax")
        if not isinstance(fax_data, dict) or fax_data.get("id") is None:
            raise HTTPException(
                status_code=400,
                detail="Missing 'data.IncomingFax.id' in webhook payload",
            )

        fax_id = str(fax_data["id"])
        active_forwarder: FaxForwarder = app.state.forwarder
        existing = active_forwarder.store.get_record(fax_id)
        if existing and existing.get("status") in ("forwarded", "skipped"):
            logger.info("Webhook duplicate for already %s fax %s", existing["status"], fax_id)
            return {"status": "duplicate", "incoming_fax_id": fax_id}

        background_tasks.add_task(active_forwarder.forward_fax, fax_id, fax_data)
        logger.info(
            "Accepted IncomingFax.SendComplete webhook for fax %s (webhookMsgId=%s)",
            fax_id,
            payload.get("webhookMsgId"),
        )
        return {"status": "accepted", "incoming_fax_id": fax_id}

    return app
