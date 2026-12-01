"""Configuration loading and validation for HumbleFax forwarder."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_FORWARD_TO_NUMBER = 18334559540  # (833) 455-9540
DEFAULT_FROM_NUMBER = 13133705660  # (313) 370-5660
DEFAULT_BASE_URL = "https://api.humblefax.com"
ALLOWED_RESOLUTIONS = ("Fine", "Standard")
ALLOWED_PAGE_SIZES = ("Letter", "Legal", "A4", "B4")


def normalize_fax_number(value: str | int) -> int:
    """Normalize a US/Canadian fax number to an 11-digit integer starting with 1."""
    digits = re.sub(r"\D", "", str(value))
    if len(digits) == 10:
        digits = f"1{digits}"
    if len(digits) != 11 or not digits.startswith("1"):
        raise ValueError(
            f"Invalid US/Canadian fax number {value!r}; expected 10 digits or 11 digits starting with '1'."
        )
    return int(digits)


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _parse_int(value: str | None, default: int, *, minimum: int | None = None) -> int:
    if value is None or value.strip() == "":
        parsed = default
    else:
        parsed = int(value.strip())
    if minimum is not None and parsed < minimum:
        raise ValueError(f"Expected integer >= {minimum}, got {parsed}")
    return parsed


@dataclass(frozen=True)
class Settings:
    """Application settings loaded from environment variables."""

    access_key: str
    secret_key: str
    forward_to_number: int = DEFAULT_FORWARD_TO_NUMBER
    from_number: int = DEFAULT_FROM_NUMBER
    try_original_from_number: bool = True
    base_url: str = DEFAULT_BASE_URL
    state_db_path: Path = Path("humblefax_forwarder.db")
    include_coversheet: bool = False
    forward_partial_faxes: bool = True
    resolution: str = "Fine"
    page_size: str = "Letter"
    webhook_secret: str | None = None
    poll_interval_seconds: int = 30
    poll_overlap_seconds: int = 300
    max_retry_attempts: int = 5
    log_level: str = "INFO"

    @classmethod
    def from_env(
        cls,
        env_file: str | Path | None = None,
        *,
        require_credentials: bool = True,
    ) -> Settings:
        """Load settings from environment variables and an optional .env file."""
        if env_file is not None:
            load_dotenv(dotenv_path=env_file, override=False)
        else:
            load_dotenv(override=False)

        access_key = os.environ.get("HUMBLEFAX_ACCESS_KEY", "").strip()
        secret_key = os.environ.get("HUMBLEFAX_SECRET_KEY", "").strip()

        if require_credentials and (not access_key or not secret_key):
            raise ValueError(
                "HUMBLEFAX_ACCESS_KEY and HUMBLEFAX_SECRET_KEY must be set in the environment or .env file."
            )

        raw_forward_to = os.environ.get("FORWARD_TO_NUMBER", "").strip()
        forward_to_number = (
            normalize_fax_number(raw_forward_to)
            if raw_forward_to
            else DEFAULT_FORWARD_TO_NUMBER
        )

        raw_from_number = os.environ.get("HUMBLEFAX_FROM_NUMBER", "").strip()
        from_number = (
            normalize_fax_number(raw_from_number)
            if raw_from_number
            else DEFAULT_FROM_NUMBER
        )
        try_original_from_number = _parse_bool(
            os.environ.get("TRY_ORIGINAL_FROM_NUMBER"), True
        )

        base_url = (
            os.environ.get("HUMBLEFAX_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
        ).rstrip("/")

        raw_db_path = os.environ.get("STATE_DB_PATH", "humblefax_forwarder.db").strip()
        state_db_path = Path(raw_db_path or "humblefax_forwarder.db")

        include_coversheet = _parse_bool(os.environ.get("INCLUDE_COVERSHEET"), False)
        forward_partial_faxes = _parse_bool(os.environ.get("FORWARD_PARTIAL_FAXES"), True)

        resolution = os.environ.get("FAX_RESOLUTION", "Fine").strip() or "Fine"
        if resolution not in ALLOWED_RESOLUTIONS:
            raise ValueError(
                f"Invalid FAX_RESOLUTION {resolution!r}; allowed values: {', '.join(ALLOWED_RESOLUTIONS)}"
            )

        page_size = os.environ.get("FAX_PAGE_SIZE", "Letter").strip() or "Letter"
        if page_size not in ALLOWED_PAGE_SIZES:
            raise ValueError(
                f"Invalid FAX_PAGE_SIZE {page_size!r}; allowed values: {', '.join(ALLOWED_PAGE_SIZES)}"
            )

        webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip() or None
        poll_interval_seconds = _parse_int(
            os.environ.get("POLL_INTERVAL_SECONDS"), 30, minimum=5
        )
        poll_overlap_seconds = _parse_int(
            os.environ.get("POLL_OVERLAP_SECONDS"), 300, minimum=0
        )
        max_retry_attempts = _parse_int(
            os.environ.get("MAX_RETRY_ATTEMPTS"), 5, minimum=1
        )
        log_level = (os.environ.get("LOG_LEVEL", "INFO").strip() or "INFO").upper()

        return cls(
            access_key=access_key,
            secret_key=secret_key,
            forward_to_number=forward_to_number,
            from_number=from_number,
            try_original_from_number=try_original_from_number,
            base_url=base_url,
            state_db_path=state_db_path,
            include_coversheet=include_coversheet,
            forward_partial_faxes=forward_partial_faxes,
            resolution=resolution,
            page_size=page_size,
            webhook_secret=webhook_secret,
            poll_interval_seconds=poll_interval_seconds,
            poll_overlap_seconds=poll_overlap_seconds,
            max_retry_attempts=max_retry_attempts,
            log_level=log_level,
        )
