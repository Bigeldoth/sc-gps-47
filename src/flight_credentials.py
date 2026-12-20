"""Store the local game passphrase in the current user's Windows vault."""

import logging

try:
    import pywintypes
    import win32cred
except ImportError:
    win32cred = None


_TARGET = "SpaceDrive/StarCitizen/Telemetry"


def load_passphrase():
    if win32cred is None:
        return ""
    try:
        entry = win32cred.CredRead(_TARGET, win32cred.CRED_TYPE_GENERIC)
        blob = entry["CredentialBlob"]
        if isinstance(blob, str):
            return blob
        return blob.decode("utf-16-le") if isinstance(blob, bytes) else ""
    except (pywintypes.error, TypeError, UnicodeError):
        return ""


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
        return True
    except (pywintypes.error, TypeError, UnicodeError):
        logging.getLogger(__name__).warning("Could not save the game credential")
        return False
