"""Tests for ForwardedFaxStore SQLite idempotency and state tracking."""

from humblefax_forwarder.store import ForwardedFaxStore


def test_idempotent_claim_and_retry_flow(tmp_path):
    store = ForwardedFaxStore(tmp_path / "test.db")
    try:
        assert store.try_claim("100", target_number=18334559540, from_number="12125550100") is True
        # Already processing -> duplicate claim rejected
        assert store.try_claim("100", target_number=18334559540) is False

        store.mark_failed("100", "temporary error")
        record = store.get_record("100")
        assert record is not None
        assert record["status"] == "failed"
        assert record["attempts"] == 1

        # Retry allowed when under max_attempts
        assert store.try_claim("100", target_number=18334559540, max_attempts=2) is True
        store.mark_forwarded("100", "9001")

        # Forwarded -> never re-claimed unless force=True
        assert store.try_claim("100", target_number=18334559540) is False
        assert store.try_claim("100", target_number=18334559540, force=True) is True

        recent = store.list_recent(limit=10)
        assert len(recent) == 1
        assert recent[0]["incoming_fax_id"] == "100"
    finally:
        store.close()


def test_max_attempts_and_app_state(tmp_path):
    store = ForwardedFaxStore(tmp_path / "test.db")
    try:
        assert store.try_claim("200", target_number=18334559540, max_attempts=2) is True
        store.mark_failed("200", "err 1")
        assert store.try_claim("200", target_number=18334559540, max_attempts=2) is True
        store.mark_failed("200", "err 2")
        # Exhausted max_attempts=2
        assert store.try_claim("200", target_number=18334559540, max_attempts=2) is False

        assert store.get_state("last_poll_timestamp") is None
        store.set_state("last_poll_timestamp", "1705092039")
        assert store.get_state("last_poll_timestamp") == "1705092039"
    finally:
        store.close()
