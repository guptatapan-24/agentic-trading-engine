#!/usr/bin/env python3
"""Turn plain NAME=value lines into Kestra OSS secrets: SECRET_<NAME>=<base64(value)> in .env.secrets.

    python make_secrets.py                              # reads secrets.plain.env
    python make_secrets.py --import-env path/to/.env    # also take TIMESCALE_DB_URL from another .env
Values are never printed. Re-running replaces .env.secrets; delete secrets.plain.env afterwards.
"""
import argparse
import base64
import json
import secrets as _secrets
from pathlib import Path

HERE = Path(__file__).resolve().parent
REQUIRED = ["NFO_SPOT_PROXY_TOKEN", "TIMESCALE_DB_URL", "DROPBOX_APP_KEY", "DROPBOX_APP_SECRET", "DROPBOX_REFRESH_TOKEN", "GDF_DROPBOX_SHARED_LINK"]
MAIL = ["SMTP_HOST", "SMTP_PORT", "SMTP_TRANSPORT", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM", "ALERT_TO"]
IMPORTABLE = ["TIMESCALE_DB_URL"]


def parse(path: Path) -> dict:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        values[name.strip()] = value.strip().strip("'\"")
    return values


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--plain", default=str(HERE / "secrets.plain.env"))
    parser.add_argument("--import-env", help="another .env to take TIMESCALE_DB_URL from if the plain file lacks it")
    parser.add_argument("--out", default=str(HERE / ".env.secrets"))
    parser.add_argument("--new-spot-token", action="store_true",
                        help="generate NFO_SPOT_PROXY_TOKEN into the plain file if it has none; put the SAME value in the Backend env")
    parser.add_argument("--qch-json", help="also write the same SECRET_* entries as a JSON env object for the QCH create-container call (git-ignored; contains secrets)")
    args = parser.parse_args()
    plain = Path(args.plain)
    values = parse(plain) if plain.exists() else {}
    if args.import_env:
        other = parse(Path(args.import_env))
        for name in IMPORTABLE:
            if not values.get(name) and other.get(name):
                values[name] = other[name]
    if args.new_spot_token and not values.get("NFO_SPOT_PROXY_TOKEN"):
        values["NFO_SPOT_PROXY_TOKEN"] = _secrets.token_urlsafe(48)
        with plain.open("a", encoding="utf-8") as handle:
            handle.write("\nNFO_SPOT_PROXY_TOKEN=" + values["NFO_SPOT_PROXY_TOKEN"] + "\n")
        print(f"generated NFO_SPOT_PROXY_TOKEN in {plain.name}: set the SAME value as env NFO_SPOT_PROXY_TOKEN on the Backend, then delete the plain file")
    values.setdefault("SMTP_PORT", "587")
    values.setdefault("SMTP_TRANSPORT", "SMTP_TLS")
    lines = [f"SECRET_{name}={base64.b64encode(value.encode()).decode()}" for name, value in sorted(values.items()) if value]
    Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    if args.qch_json:
        env = {line.split("=", 1)[0]: line.split("=", 1)[1] for line in lines}
        ui_password = parse(HERE / ".env").get("KESTRA_UI_PASSWORD") if (HERE / ".env").exists() else None
        env["KESTRA_UI_PASSWORD"] = ui_password or _secrets.token_urlsafe(16) + "Aa1"   # the child's UI login; not a SECRET_ entry
        Path(args.qch_json).write_text(json.dumps({"env": env}, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.qch_json} (QCH env entries; contains secrets, do not commit)")
    present = {name for name, value in values.items() if value}
    print(f"wrote {args.out} with {len(lines)} secret(s)")
    for group, names in (("needed for ingestion", REQUIRED), ("needed for failure e-mail", MAIL)):
        missing = [n for n in names if n not in present]
        print(f"  {group}: " + ("all set" if not missing else "MISSING " + ", ".join(missing)))


if __name__ == "__main__":
    main()
