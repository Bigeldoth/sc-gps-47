"""Verify the pywin32 text/bytes contract without touching the user's vault."""
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import flight_credentials as credentials


@pytest.fixture
def vault(monkeypatch):
    api = SimpleNamespace(CRED_TYPE_GENERIC=1, CRED_PERSIST_LOCAL_MACHINE=2,
                          CredWrite=Mock(), CredRead=Mock())
    monkeypatch.setattr(credentials, "win32cred", api)
    monkeypatch.setattr(credentials, "pywintypes", SimpleNamespace(error=OSError), raising=False)
    return api


def test_credwrite_requires_text_and_credread_returns_utf16_bytes(vault):
    phrase = "mock-star-telemetry"
    vault.CredRead.return_value = {"CredentialBlob": phrase.encode("utf-16-le")}
    assert credentials.save_passphrase(phrase)
    entry, flags = vault.CredWrite.call_args.args
    assert flags == 0
    assert entry["CredentialBlob"] == phrase
    vault.CredRead.assert_called_once_with(entry["TargetName"], entry["Type"])
    assert credentials.load_passphrase() == phrase


def test_missing_is_distinct_from_unavailable_and_wrong_readback(vault, monkeypatch):
    missing = OSError("no entry")
    missing.winerror = 1168
    vault.CredRead.side_effect = missing
    assert credentials.load_passphrase() == ""
    vault.CredRead.side_effect = None
    vault.CredRead.return_value = {"CredentialBlob": "outdated"}
    assert not credentials.save_passphrase("replacement")
    monkeypatch.setattr(credentials, "win32cred", None)
    assert credentials.load_passphrase() is None


@pytest.mark.parametrize("blob,expected", [("test-text", "test-text"), (b"x", None), (None, None)])
def test_read_text_or_invalid_credential(vault, blob, expected):
    vault.CredRead.return_value = {"CredentialBlob": blob}
    assert credentials.load_passphrase() == expected


@pytest.mark.parametrize("error", [TypeError, OSError, ModuleNotFoundError])
def test_failure_never_exposes_credential(vault, caplog, error):
    phrase = "dummy-private-test"
    vault.CredWrite.side_effect = error(phrase)
    vault.CredRead.side_effect = error(phrase)
    assert not credentials.save_passphrase(phrase)
    assert credentials.load_passphrase() is None
    assert phrase not in caplog.text
