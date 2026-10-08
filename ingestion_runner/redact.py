"""Remove secrets and database URLs from anything that is logged or sent to the backend."""
from __future__ import annotations

import logging
import re

_DB_URL = re.compile(r"(?i)postgres(?:ql)?(?:\+\w+)?://[^\s'\"<>]+")
_CRED_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*)://[^\s/@:'\"]+:[^\s/@'\"]+@")
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_KEYED = re.compile(r"(?i)\b(rlkey|token|password|passwd|secret|api[_-]?key|access_token|refresh_token)=([^\s&'\"]+)")
_DROPBOX = re.compile(r"(?i)https://www\.dropbox\.com/[^\s'\"]+")


class Redactor:
    def __init__(self, secrets=()):
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def text(self, value):
        value = str(value)
        for secret in self._secrets:
            value = value.replace(secret, "***")
        value = _DB_URL.sub("postgresql://***", value)
        value = _DROPBOX.sub("https://www.dropbox.com/***", value)
        value = _CRED_URL.sub(lambda m: f"{m.group(1)}://***@", value)
        value = _BEARER.sub("Bearer ***", value)
        return _KEYED.sub(lambda m: f"{m.group(1)}=***", value)

    def data(self, value):
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {str(k): self.data(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.data(v) for v in value]
        return value


class RedactingFilter(logging.Filter):
    def __init__(self, redactor):
        super().__init__()
        self.redactor = redactor

    def filter(self, record):
        record.msg = self.redactor.text(record.getMessage())
        record.args = ()
        return True
