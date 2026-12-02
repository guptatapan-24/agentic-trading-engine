"""Validate the container environment before migrations; never echoes values."""

import sys

PLACEHOLDERS = {"change-me", "changeme", "replace-me", "<secret>", "<token>"}
REQUIRED = ("DJANGO_SECRET_KEY", "GATEWAY_SERVICE_TOKEN")


def validate(environ):
    missing, invalid = [], []
    for name in REQUIRED:
        value = str(environ.get(name, "") or "").strip()
        if not value:
            missing.append(name)
        elif value.lower() in PLACEHOLDERS or value.lower().startswith(("replace-", "change-")) or "\n" in value:
            invalid.append(name)
    if str(environ.get("FINFLOCK_MODE", "paper")).strip().lower() not in {"paper", "live"}:
        invalid.append("FINFLOCK_MODE")
    if str(environ.get("BROKER_ADAPTER", "finflock")).strip() not in {"finflock", "mock"}:
        invalid.append("BROKER_ADAPTER")
    for name in ("FINFLOCK_INITIAL_CAPITAL", "FINFLOCK_LATENCY_MS", "FINFLOCK_STALE_QUOTE_SECONDS",
                 "FINFLOCK_MIS_LEVERAGE", "FINFLOCK_RISK_FREE_RATE", "BROKER_REFRESH_SECONDS"):
        raw = environ.get(name)
        if raw not in (None, ""):
            try:
                if float(raw) < 0:
                    invalid.append(name)
            except ValueError:
                invalid.append(name)
    if str(environ.get("FINFLOCK_EQUITY_PRODUCT", "CNC")).strip().upper() not in {"CNC", "MIS"}:
        invalid.append("FINFLOCK_EQUITY_PRODUCT")
    if environ.get("NSE_TRADING_HOLIDAYS"):
        from datetime import date
        try:
            for item in str(environ["NSE_TRADING_HOLIDAYS"]).replace(";", ",").split(","):
                if item.strip():
                    date.fromisoformat(item.strip())
        except ValueError:
            invalid.append("NSE_TRADING_HOLIDAYS")
    return missing, invalid


if __name__ == "__main__":
    import os
    missing, invalid = validate(os.environ)
    if missing or invalid:
        details = []
        if missing:
            details.append("missing variables: " + ", ".join(sorted(missing)))
        if invalid:
            details.append("invalid variables: " + ", ".join(sorted(set(invalid))))
        print("FinFlock Broker runtime configuration error; " + "; ".join(details), file=sys.stderr)
        sys.exit(78)
