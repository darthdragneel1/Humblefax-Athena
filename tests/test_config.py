"""Tests for configuration loading and fax number normalization."""

import pytest

from humblefax_forwarder.config import (
    DEFAULT_FORWARD_TO_NUMBER,
    DEFAULT_FROM_NUMBER,
    Settings,
    normalize_fax_number,
)


def test_normalize_fax_number_formats():
    assert DEFAULT_FORWARD_TO_NUMBER == 18334559540
    assert DEFAULT_FROM_NUMBER == 13133705660
    assert normalize_fax_number("(833) 455-9540") == 18334559540
    assert normalize_fax_number("(313) 370-5660") == 13133705660
    assert normalize_fax_number("313-3705660") == 13133705660
    assert normalize_fax_number("833-455-9540") == 18334559540
    assert normalize_fax_number("+1 (833) 455-9540") == 18334559540
    assert normalize_fax_number(18334559540) == 18334559540


@pytest.mark.parametrize("bad_number", ["", "12345", "28334559540", "183345595401", "abc"])
def test_normalize_fax_number_invalid(bad_number: str):
    with pytest.raises(ValueError):
        normalize_fax_number(bad_number)


def test_settings_defaults_forward_to_target(monkeypatch, tmp_path):
    monkeypatch.setenv("HUMBLEFAX_ACCESS_KEY", "test_key")
    monkeypatch.setenv("HUMBLEFAX_SECRET_KEY", "test_secret")
    monkeypatch.delenv("FORWARD_TO_NUMBER", raising=False)
    monkeypatch.delenv("HUMBLEFAX_FROM_NUMBER", raising=False)
    monkeypatch.delenv("TRY_ORIGINAL_FROM_NUMBER", raising=False)
    monkeypatch.setenv("STATE_DB_PATH", str(tmp_path / "state.db"))

    settings = Settings.from_env(env_file=tmp_path / "nonexistent.env")
    assert settings.forward_to_number == 18334559540
    assert settings.from_number == 13133705660
    assert settings.try_original_from_number is True
    assert settings.access_key == "test_key"
    assert settings.secret_key == "test_secret"
    assert settings.include_coversheet is False
    assert settings.forward_partial_faxes is True

    monkeypatch.setenv("HUMBLEFAX_FROM_NUMBER", "(313) 370-5660")
    settings_custom = Settings.from_env(env_file=tmp_path / "nonexistent.env")
    assert settings_custom.from_number == 13133705660


def test_settings_missing_credentials_raises(monkeypatch, tmp_path):
    monkeypatch.delenv("HUMBLEFAX_ACCESS_KEY", raising=False)
    monkeypatch.delenv("HUMBLEFAX_SECRET_KEY", raising=False)

    with pytest.raises(ValueError, match="HUMBLEFAX_ACCESS_KEY"):
        Settings.from_env(env_file=tmp_path / "nonexistent.env", require_credentials=True)

    settings = Settings.from_env(env_file=tmp_path / "nonexistent.env", require_credentials=False)
    assert settings.forward_to_number == 18334559540
