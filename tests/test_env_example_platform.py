"""The hosting platform reads .env.example (baked into the image as .env) before every deploy and treats each BLANK
`KEY=` line as a secret it must attach; one it cannot attach fails the whole deploy (2026-11-03: six blank e-mail/alert
lines did exactly that). Only the keys the platform itself provides may be blank."""
import re
from pathlib import Path

PLATFORM_PROVIDED = {"REDIS_PASSWORD", "REDIS_USERNAME", "QCH_APP_ID", "QCH_API_HOST", "QCH_SERVICE_TOKEN"}
# Zerodha deployment (zerodha.md section 8): secrets and the FinFlock image are filled in the deployment's secret
# store before the first deploy. Blank on purpose, each marked "SECRET: fill in" (or "Fill in") in the file.
DEPLOYMENT_FILLED = {
    "POSTGRES_PASSWORD", "DATABASE_URL", "IB_GATEWAY_POSTGRES_PASSWORD", "KITE_API_KEY", "KITE_API_SECRET",
    "FINFLOCK_BROKER_IMAGE", "FINFLOCK_BROKER_POSTGRES_PASSWORD",
}


def test_env_example_has_no_blank_keys_the_platform_cannot_attach():
    text = (Path(__file__).resolve().parent.parent / ".env.example").read_text(encoding="utf-8")
    blank = {m.group(1) for m in re.finditer(r"^([A-Za-z_][A-Za-z0-9_]*)=\s*$", text, re.M)}
    assert blank - PLATFORM_PROVIDED - DEPLOYMENT_FILLED == set(), "comment these out or give them a value"


def test_no_email_settings_while_email_is_on_hold():
    text = (Path(__file__).resolve().parent.parent / ".env.example").read_text(encoding="utf-8")
    assert not re.search(r"^(EMAIL_[A-Z_]+|DEFAULT_FROM_EMAIL|NFO_FRESHNESS_ALERT_TO)=", text, re.M)


def test_deployment_filled_keys_are_blank_and_marked():
    text = (Path(__file__).resolve().parent.parent / ".env.example").read_text(encoding="utf-8")
    for key in DEPLOYMENT_FILLED:
        match = re.search(rf"^(?P<comment>(?:#.*\n)+){key}=[ \t]*$", text, re.M)
        assert match, f"{key} must be blank and preceded by a comment"
        assert "fill in" in match.group("comment").lower(), key
