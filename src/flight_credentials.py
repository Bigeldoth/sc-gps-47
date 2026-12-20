"""Store the local game passphrase in the current user's Windows vault."""

import logging

try:
    import pywintypes
    import win32cred
except ImportError:
    win32cred = None


_TARGET = "SpaceDrive/StarCitizen/Telemetry"


def load_passphrase() -> str | None:
    """Return the saved value, an empty string if absent, or None on a vault error."""
    if win32cred is None:
        return None
    try:
        entry = win32cred.CredRead(_TARGET, win32cred.CRED_TYPE_GENERIC)
        blob = entry["CredentialBlob"]
        if isinstance(blob, str):
            return blob
        return blob.decode("utf-16-le") if isinstance(blob, bytes) else None
    except (ImportError, KeyError, TypeError, UnicodeError, pywintypes.error) as exc:
        # CredRead may import win32timezone while converting LastWritten.
        # Never pass exception text or credential data to Qt or the logs.
        if getattr(exc, "winerror", None) == 1168:  # ERROR_NOT_FOUND
            return ""
        logging.getLogger(__name__).warning(
            "Could not read the game credential (%s)", type(exc).__name__)
        return None


def save_passphrase(value):
    if win32cred is None or not isinstance(value, str) or not value:
        return False
    try:
        win32cred.CredWrite({
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": _TARGET,
            "UserName": "SpaceDrive",
            # CredWrite converts Python text to UTF-16 itself. CredRead
            # returns the raw bytes on pywin32 312.
            "CredentialBlob": value,
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
        }, 0)
        # A successful write is only useful if the next launch can read it.
        return load_passphrase() == value
    except (ImportError, TypeError, UnicodeError, pywintypes.error):
        logging.getLogger(__name__).warning("Could not save the game credential")
        return False
