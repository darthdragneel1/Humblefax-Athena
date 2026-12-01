"""Polling fallback daemon for HumbleFax incoming faxes."""

from __future__ import annotations

import logging
import signal
import threading
import time
from typing import Any

from .client import HumbleFaxClient
from .forwarder import FaxForwarder, ForwardResult
from .store import ForwardedFaxStore

logger = logging.getLogger(__name__)

LAST_POLL_CURSOR_KEY = "last_poll_timestamp"


class FaxPoller:
    """Periodically polls GET /incomingFaxes and forwards unseen inbound faxes."""

    def __init__(
        self,
        client: HumbleFaxClient,
        forwarder: FaxForwarder,
        store: ForwardedFaxStore,
        *,
        poll_interval_seconds: int = 30,
        overlap_seconds: int = 300,
    ) -> None:
        self._client = client
        self._forwarder = forwarder
        self._store = store
        self._poll_interval_seconds = poll_interval_seconds
        self._overlap_seconds = overlap_seconds

    def poll_once(
        self,
        *,
        now: int | None = None,
        since: int | None = None,
    ) -> list[ForwardResult]:
        """Execute a single poll cycle and forward any new incoming faxes."""
        current_ts = int(time.time()) if now is None else int(now)

        if since is not None:
            time_from = max(0, int(since))
        else:
            stored_cursor = self._store.get_state(LAST_POLL_CURSOR_KEY)
            if stored_cursor is None:
                # First boot without --since: anchor cursor at now to avoid flooding old faxes.
                self._store.set_state(LAST_POLL_CURSOR_KEY, str(current_ts))
                logger.info(
                    "Initialized polling cursor at %d; will forward new faxes arriving from now on.",
                    current_ts,
                )
                time_from = current_ts
            else:
                time_from = max(0, int(stored_cursor) - self._overlap_seconds)

        if time_from > current_ts:
            time_from = current_ts

        faxes = self._client.list_incoming_faxes(time_from=time_from, time_to=current_ts)
        faxes_sorted = sorted(
            faxes,
            key=lambda f: (_sort_time(f), str(f.get("id") or "")),
        )

        results: list[ForwardResult] = []
        had_failure = False
        for fax in faxes_sorted:
            fax_id = fax.get("id")
            if fax_id is None:
                continue
            result = self._forwarder.forward_fax(str(fax_id), metadata=fax)
            results.append(result)
            if result.outcome == "failed":
                had_failure = True

        if not had_failure:
            self._store.set_state(LAST_POLL_CURSOR_KEY, str(current_ts))
        else:
            logger.warning(
                "One or more faxes failed during poll window %d..%d; retaining cursor for retry.",
                time_from,
                current_ts,
            )

        return results

    def run_forever(
        self,
        *,
        since: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Continuously poll for incoming faxes until stopped."""
        event = stop_event or threading.Event()

        if stop_event is None and threading.current_thread() is threading.main_thread():
            def _handle_signal(signum: int, _frame: Any) -> None:
                logger.info("Received signal %d; stopping poller...", signum)
                event.set()

            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)

        first_cycle = True
        while not event.is_set():
            cycle_since = since if first_cycle else None
            first_cycle = False
            try:
                results = self.poll_once(since=cycle_since)
                if results:
                    summary = ", ".join(f"{r.incoming_fax_id}:{r.outcome}" for r in results)
                    logger.info("Poll cycle processed %d fax(es): %s", len(results), summary)
            except Exception:
                logger.exception("Error during poll cycle; will retry after interval")

            event.wait(self._poll_interval_seconds)


def _sort_time(fax: dict[str, Any]) -> int:
    try:
        return int(fax.get("time") or 0)
    except (TypeError, ValueError):
        return 0
