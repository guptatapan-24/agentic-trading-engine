"""Map what nfo_pipeline raises onto the backend's error codes.

Only service.py and acquire.py raise IngestError (lower-case codes). runner.py raises plain RuntimeError/ValueError,
so those are classified from the last progress phase, the exception type and the message.
"""
from __future__ import annotations

INGEST_CODES = {
    "db_unreachable": "DB_UNREACHABLE", "no_data": "NO_DATA", "download_failed": "DOWNLOAD_FAILED",
    "validation_failed": "VALIDATION_FAILED", "disk_space": "DISK_SPACE", "ingestion_failed": "INGESTION_FAILED",
    "verification_failed": "VERIFICATION_FAILED"}
PHASE_CODES = {"PREFLIGHT_NETBIRD": "NETBIRD_DOWN", "PREFLIGHT_TCP": "DB_UNREACHABLE",
               "PREFLIGHT_DATABASE": "DB_UNREACHABLE", "PREFLIGHT_IBKR": "TWS_UNAVAILABLE"}
DROPBOX_HINTS = ("dropbox authentication", "could not list", "is not configured", "shared folder")


def classify(exc, last_phase="", stage=""):
    """Return (error_code, message). `stage` is "acquire" while talking to Dropbox."""
    message = str(exc) or type(exc).__name__
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code in INGEST_CODES:
        mapped = INGEST_CODES[code]
        if mapped == "DOWNLOAD_FAILED" and stage == "acquire" and any(h in message.lower() for h in DROPBOX_HINTS):
            mapped = "DROPBOX_FAILED"
        return mapped, message
    if "stability window" in message.lower():
        return "STABILITY_WINDOW", message
    if last_phase in PHASE_CODES:
        return PHASE_CODES[last_phase], message
    if isinstance(exc, TimeoutError):
        return "TWS_UNAVAILABLE", message
    if isinstance(exc, ValueError):
        return "VALIDATION_FAILED", message
    return "INGESTION_FAILED", message
