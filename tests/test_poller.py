"""Tests for FaxPoller fallback polling daemon."""

import httpx

from humblefax_forwarder.client import HumbleFaxClient
from humblefax_forwarder.config import Settings
from humblefax_forwarder.forwarder import FaxForwarder
from humblefax_forwarder.poller import LAST_POLL_CURSOR_KEY, FaxPoller
from humblefax_forwarder.store import ForwardedFaxStore


def test_poller_initial_cursor_and_overlap_dedup(tmp_path):
    time_queries: list[tuple[str | None, str | None]] = []
    sent_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/incomingFaxes":
            time_from = request.url.params.get("timeFrom")
            time_to = request.url.params.get("timeTo")
            time_queries.append((time_from, time_to))
            if time_to == "1000":
                return httpx.Response(200, json={"data": {"numResults": 0, "incomingFaxes": []}})
            return httpx.Response(
                200,
                json={
                    "data": {
                        "numResults": 2,
                        "incomingFaxes": [
                            {"id": 2, "time": "1020", "toNumber": "12013992814", "status": "success"},
                            {"id": 1, "time": "1010", "toNumber": "12013992814", "status": "success"},
                        ],
                    }
                },
            )
        if request.url.path.endswith("/download"):
            return httpx.Response(200, content=b"%PDF-1.4\npoll")
        if request.url.path == "/quickSendFax":
            sent_ids.append("ok")
            return httpx.Response(200, json={"data": {"fax": {"id": 300 + len(sent_ids)}}})
        return httpx.Response(404)

    settings = Settings(
        access_key="k",
        secret_key="s",
        forward_to_number=18334559540,
        state_db_path=tmp_path / "poll.db",
    )
    store = ForwardedFaxStore(settings.state_db_path)
    client = HumbleFaxClient(
        "k", "s", requests_per_second=1000.0, transport=httpx.MockTransport(handler)
    )
    try:
        forwarder = FaxForwarder(client, store, settings)
        poller = FaxPoller(
            client,
            forwarder,
            store,
            poll_interval_seconds=30,
            overlap_seconds=300,
        )

        # First poll anchors cursor at now=1000 so it doesn't backfill 30 days
        res1 = poller.poll_once(now=1000)
        assert res1 == []
        assert time_queries[0] == ("1000", "1000")
        assert store.get_state(LAST_POLL_CURSOR_KEY) == "1000"

        # Second poll at 1030 uses overlap window (1000 - 300 = 700) and sorts chronologically
        res2 = poller.poll_once(now=1030)
        assert time_queries[1] == ("700", "1030")
        assert [(r.incoming_fax_id, r.outcome) for r in res2] == [
            ("1", "forwarded"),
            ("2", "forwarded"),
        ]
        assert store.get_state(LAST_POLL_CURSOR_KEY) == "1030"

        # Third poll with overlapping window sees 1 & 2 again, deduplicates both
        res3 = poller.poll_once(now=1060)
        assert [(r.incoming_fax_id, r.outcome) for r in res3] == [
            ("1", "duplicate"),
            ("2", "duplicate"),
        ]
        assert len(sent_ids) == 2
    finally:
        client.close()
        store.close()


def test_poller_does_not_advance_cursor_on_failure(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/incomingFaxes":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "incomingFaxes": [
                            {"id": 55, "time": "2005", "toNumber": "12013992814", "status": "success"}
                        ]
                    }
                },
            )
        if request.url.path.endswith("/download"):
            return httpx.Response(400, text="download failed")
        return httpx.Response(404)

    settings = Settings(
        access_key="k",
        secret_key="s",
        forward_to_number=18334559540,
        state_db_path=tmp_path / "poll_fail.db",
    )
    store = ForwardedFaxStore(settings.state_db_path)
    store.set_state(LAST_POLL_CURSOR_KEY, "2000")
    client = HumbleFaxClient(
        "k", "s", requests_per_second=1000.0, transport=httpx.MockTransport(handler)
    )
    try:
        forwarder = FaxForwarder(client, store, settings)
        poller = FaxPoller(client, forwarder, store)
        res = poller.poll_once(now=2010)
        assert len(res) == 1
        assert res[0].outcome == "failed"
        assert store.get_state(LAST_POLL_CURSOR_KEY) == "2000"
    finally:
        client.close()
        store.close()
