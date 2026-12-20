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
        return entry["CredentialBlob"].decode("utf-16-le")
    except (pywintypes.error, UnicodeError):
        return ""


def save_passphrase(value):
    if win32cred is None:
        return False
    try:
        win32cred.CredWrite({
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": _TARGET,
            "UserName": "SpaceDrive",
            "CredentialBlob": value.encode("utf-16-le"),
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
        }, 0)
        return True
    except pywintypes.error:
        logging.getLogger(__name__).warning("Could not save the game credential")
        return False
