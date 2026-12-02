"""Kite access-token persistence (encrypted at rest with a key derived from DJANGO_SECRET_KEY).

The token is valid until about 06:00 IST the next day; after `expires_at` it
is treated as absent, so the child reports `waiting_for_login`.
"""

import base64
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

from django.conf import settings
from django.db import transaction
from django.utils.dateparse import parse_datetime

from .models import KiteCredential

USER_ID = re.compile(r"^[A-Za-z0-9]{2,16}$")
TOKEN_TEXT = re.compile(r"^[A-Za-z0-9._-]{8,256}$")


def _fernet():
    from cryptography.fernet import Fernet
    digest = hashlib.sha256(f"finflock-kite-token:{settings.SECRET_KEY}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


@dataclass(frozen=True)
class Credential:
    api_key: str
    access_token: str
    user_id: str
    expires_at: datetime
    version: int

    def valid(self, now=None):
        return (now or datetime.now(timezone.utc)) < self.expires_at

    def __repr__(self):  # never print the token
        return f"Credential(user_id={self.user_id!r}, version={self.version}, expires_at={self.expires_at.isoformat()})"


def default_expiry(now=None):
    """Next 06:00 Asia/Kolkata."""
    from broker.finflock.market_calendar import IST
    local = (now or datetime.now(timezone.utc)).astimezone(IST)
    expiry = datetime.combine(local.date(), time(6, 0), tzinfo=IST)
    if expiry <= local:
        expiry += timedelta(days=1)
    return expiry.astimezone(timezone.utc)


def validate_payload(payload):
    api_key = str(payload.get("api_key") or "").strip()
    token = str(payload.get("access_token") or "").strip()
    user_id = str(payload.get("user_id") or "").strip().upper()
    if not api_key or not TOKEN_TEXT.match(api_key):
        raise ValueError("api_key is required")
    if not TOKEN_TEXT.match(token):
        raise ValueError("access_token is required")
    if not USER_ID.match(user_id):
        raise ValueError("user_id must be 2-16 letters or digits")
    raw_expiry = payload.get("expires_at")
    if raw_expiry in (None, ""):
        expires_at = default_expiry()
    else:
        expires_at = parse_datetime(str(raw_expiry))
        if expires_at is None:
            raise ValueError("expires_at must be an ISO-8601 datetime")
        if expires_at.tzinfo is None:
            raise ValueError("expires_at must carry a time zone")
    if expires_at <= datetime.now(timezone.utc):
        raise ValueError("expires_at is in the past")
    return api_key, token, user_id, expires_at.astimezone(timezone.utc)


@transaction.atomic
def store_credential(payload):
    """Persist a new token. A different Kite user than the account's is refused."""
    from .models import PaperAccount
    api_key, token, user_id, expires_at = validate_payload(payload)
    existing_account = PaperAccount.objects.order_by("id").first()
    if existing_account is not None and existing_account.user_id.upper() != user_id:
        raise PermissionError("This broker session belongs to a different Kite user")
    encrypted = _fernet().encrypt(token.encode()).decode()
    current = KiteCredential.objects.select_for_update().filter(pk=1).first()
    if current is not None and current.api_key == api_key and current.user_id == user_id:
        try:
            same = _fernet().decrypt(current.encrypted_access_token.encode()).decode() == token
        except Exception:  # noqa: BLE001
            same = False
        if same and current.expires_at > datetime.now(timezone.utc):
            # A retried push of the same token must not force a reconnect.
            if current.expires_at != expires_at:
                current.expires_at = expires_at
                current.save(update_fields=["expires_at", "updated_at"])
            return current
    if current is None:
        current = KiteCredential.objects.create(pk=1, api_key=api_key, encrypted_access_token=encrypted,
                                                user_id=user_id, expires_at=expires_at, version=1)
    else:
        current.api_key, current.encrypted_access_token = api_key, encrypted
        current.user_id, current.expires_at = user_id, expires_at
        current.version += 1
        current.save()
    return current


def load_credential():
    row = KiteCredential.objects.filter(pk=1).first()
    if row is None:
        return None
    try:
        token = _fernet().decrypt(row.encrypted_access_token.encode()).decode()
    except Exception:  # noqa: BLE001 -- a token sealed with another secret is no token
        return None
    return Credential(row.api_key, token, row.user_id, row.expires_at, row.version)


def current_valid_credential(now=None):
    credential = load_credential()
    return credential if credential is not None and credential.valid(now) else None


def credential_status(now=None):
    row = KiteCredential.objects.filter(pk=1).values("user_id", "expires_at", "version").first()
    if row is None:
        return {"present": False, "valid": False}
    return {"present": True, "valid": row["expires_at"] > (now or datetime.now(timezone.utc)),
            "user_id": row["user_id"], "expires_at": row["expires_at"].isoformat(), "version": row["version"]}
