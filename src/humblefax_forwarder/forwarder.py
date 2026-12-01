"""Core forwarding orchestrator for HumbleFax incoming faxes."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Literal

from .client import HumbleFaxAPIError, HumbleFaxClient
from .config import Settings, normalize_fax_number
from .store import ForwardedFaxStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ForwardResult:
    """Outcome of processing a single incoming fax."""

    incoming_fax_id: str
    outcome: Literal["forwarded", "duplicate", "skipped", "failed"]
    sent_fax_id: str | None = None
    detail: str = ""


def _safe_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _try_normalize_number(value: Any) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return normalize_fax_number(str(value))
    except ValueError:
        return None


def _build_from_name(fax_meta: dict[str, Any], from_number: str | None) -> str | None:
    sender_name = fax_meta.get("fromNameAddressBook") or fax_meta.get("fromNameIdentity")
    if sender_name and from_number:
        return f"{sender_name} ({from_number})"[:245]
    if from_number:
        return str(from_number)[:245]
    if sender_name:
        return str(sender_name)[:245]
    return None


class FaxForwarder:
    """Downloads an incoming HumbleFax PDF and forwards it to the target number."""

    def __init__(
        self,
        client: HumbleFaxClient,
        store: ForwardedFaxStore,
        settings: Settings,
    ) -> None:
        self._client = client
        self._store = store
        self._settings = settings
        self._from_lock = threading.Lock()
        self._external_from_rejected = False

    @property
    def store(self) -> ForwardedFaxStore:
        return self._store

    @property
    def settings(self) -> Settings:
        return self._settings

    def forward_fax(
        self,
        incoming_fax_id: str | int,
        metadata: dict[str, Any] | None = None,
        *,
        force: bool = False,
    ) -> ForwardResult:
        """Download and forward one incoming fax idempotently."""
        fax_id = str(incoming_fax_id)

        try:
            fax_meta = metadata if metadata is not None else self._client.get_incoming_fax(fax_id)
        except Exception as exc:
            logger.exception("Failed fetching metadata for incoming fax %s", fax_id)
            return ForwardResult(
                incoming_fax_id=fax_id,
                outcome="failed",
                detail=f"Failed fetching incoming fax metadata: {exc}",
            )

        from_number = str(fax_meta["fromNumber"]) if fax_meta.get("fromNumber") is not None else None
        to_number = str(fax_meta["toNumber"]) if fax_meta.get("toNumber") is not None else None
        num_pages = _safe_int(fax_meta.get("numPages"))
        incoming_status = str(fax_meta["status"]) if fax_meta.get("status") is not None else None
        received_at = _safe_int(fax_meta.get("time"))

        claimed = self._store.try_claim(
            fax_id,
            target_number=self._settings.forward_to_number,
            from_number=from_number,
            to_number=to_number,
            num_pages=num_pages,
            incoming_status=incoming_status,
            received_at=received_at,
            force=force,
            max_attempts=self._settings.max_retry_attempts,
        )
        if not claimed:
            logger.info("Skipping duplicate/claimed incoming fax %s", fax_id)
            existing = self._store.get_record(fax_id)
            return ForwardResult(
                incoming_fax_id=fax_id,
                outcome="duplicate",
                sent_fax_id=existing.get("sent_fax_id") if existing else None,
                detail="already processed or in progress",
            )

        try:
            normalized_to = _try_normalize_number(to_number)
            if normalized_to is not None and normalized_to == self._settings.forward_to_number:
                reason = (
                    f"Loop prevention: incoming fax toNumber ({to_number}) matches "
                    f"forward target ({self._settings.forward_to_number})"
                )
                logger.warning("Skipping incoming fax %s: %s", fax_id, reason)
                self._store.mark_skipped(fax_id, reason)
                return ForwardResult(incoming_fax_id=fax_id, outcome="skipped", detail=reason)

            if (
                self._settings.from_number is not None
                and self._settings.from_number == self._settings.forward_to_number
            ):
                reason = (
                    f"Loop prevention: HUMBLEFAX_FROM_NUMBER ({self._settings.from_number}) "
                    f"matches forward target ({self._settings.forward_to_number})"
                )
                logger.warning("Skipping incoming fax %s: %s", fax_id, reason)
                self._store.mark_skipped(fax_id, reason)
                return ForwardResult(incoming_fax_id=fax_id, outcome="skipped", detail=reason)

            if (
                incoming_status
                and incoming_status.strip().lower() == "partial fax received"
                and not self._settings.forward_partial_faxes
            ):
                reason = "Partial fax skipped because FORWARD_PARTIAL_FAXES=false"
                logger.info("Skipping incoming fax %s: %s", fax_id, reason)
                self._store.mark_skipped(fax_id, reason)
                return ForwardResult(incoming_fax_id=fax_id, outcome="skipped", detail=reason)

            logger.info(
                "Downloading incoming fax %s (from=%s, to=%s, pages=%s, status=%s)",
                fax_id,
                from_number,
                to_number,
                num_pages,
                incoming_status,
            )
            pdf_bytes = self._client.download_incoming_fax(fax_id, file_format="pdf")

            subject: str | None = None
            message: str | None = None
            if self._settings.include_coversheet:
                sender_label = (
                    fax_meta.get("fromNameAddressBook")
                    or fax_meta.get("fromNameIdentity")
                    or from_number
                    or "Unknown"
                )
                subject = f"Forwarded Fax #{fax_id}"
                message = (
                    f"Forwarded incoming HumbleFax #{fax_id}\n"
                    f"From: {sender_label} ({from_number or 'N/A'})\n"
                    f"To: {to_number or 'N/A'}\n"
                    f"Pages: {num_pages if num_pages is not None else 'N/A'}\n"
                    f"Status: {incoming_status or 'N/A'}"
                )

            from_name = _build_from_name(fax_meta, from_number)
            fallback_from = self._settings.from_number
            original_from = _try_normalize_number(from_number)

            with self._from_lock:
                external_rejected = self._external_from_rejected

            should_try_original = (
                self._settings.try_original_from_number
                and not external_rejected
                and original_from is not None
                and original_from != fallback_from
                and original_from != self._settings.forward_to_number
            )

            send_kwargs: dict[str, Any] = {
                "recipients": [self._settings.forward_to_number],
                "attachment_bytes": pdf_bytes,
                "filename": f"incoming_fax_{fax_id}.pdf",
                "include_coversheet": self._settings.include_coversheet,
                "from_name": from_name,
                "resolution": self._settings.resolution,
                "page_size": self._settings.page_size,
                "uuid": f"fwd-{fax_id}"[:100],
                "subject": subject,
                "message": message,
            }

            if should_try_original:
                try:
                    sent_fax = self._client.quick_send_fax(
                        from_number=original_from,
                        **send_kwargs,
                    )
                except HumbleFaxAPIError as exc:
                    if exc.status_code != 400:
                        raise
                    logger.warning(
                        "HumbleFax rejected original fromNumber %s for fax %s (%s); "
                        "falling back to %s.",
                        original_from,
                        fax_id,
                        exc,
                        fallback_from,
                    )
                    sent_fax = self._client.quick_send_fax(
                        from_number=fallback_from,
                        **send_kwargs,
                    )
                    with self._from_lock:
                        self._external_from_rejected = True
            else:
                sent_fax = self._client.quick_send_fax(
                    from_number=fallback_from,
                    **send_kwargs,
                )

            sent_fax_id = str(sent_fax.get("id", ""))
            self._store.mark_forwarded(fax_id, sent_fax_id)
            logger.info(
                "Forwarded incoming fax %s -> %s (sentFaxId=%s)",
                fax_id,
                self._settings.forward_to_number,
                sent_fax_id,
            )
            return ForwardResult(
                incoming_fax_id=fax_id,
                outcome="forwarded",
                sent_fax_id=sent_fax_id,
                detail=f"Sent to {self._settings.forward_to_number}",
            )
        except Exception as exc:
            logger.exception("Failed forwarding incoming fax %s", fax_id)
            self._store.mark_failed(fax_id, str(exc))
            return ForwardResult(
                incoming_fax_id=fax_id,
                outcome="failed",
                detail=str(exc),
            )
