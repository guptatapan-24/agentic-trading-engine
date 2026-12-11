#!/usr/bin/env python3
"""Wait until this Gateway's PostgreSQL database answers, before migrations run.

Runs from entrypoint.sh. A no-op when FINFLOCK_POSTGRES_HOST is unset (the SQLite path used for local runs and
tests).

The paper account must survive a redeploy (errorfixx.md F1). The hosting platform refuses both CREATE DATABASE
and CREATE SCHEMA (`qfs_guard.no_new_schema`, errorfixx.md F13), so nothing is created here: the account lives in
the database the Backend sends (its own), in tables named with FINFLOCK_POSTGRES_TABLE_PREFIX
(config/table_prefix.py), which `manage.py migrate` creates once and finds again after every redeploy.
Any failure raises: the container does not start rather than start empty.
"""
import os
import socket
import sys
import time
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=False)
sys.path.insert(0, str(BASE_DIR))


def _settings():
    host = os.getenv("FINFLOCK_POSTGRES_HOST", "").strip()
    values = {key: os.getenv(key, "").strip() for key in (
        "FINFLOCK_POSTGRES_DB", "FINFLOCK_POSTGRES_USER", "FINFLOCK_POSTGRES_PASSWORD",
        "FINFLOCK_POSTGRES_TABLE_PREFIX")}
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise RuntimeError(f"{', '.join(missing)} must be set when FINFLOCK_POSTGRES_HOST is set")
    from config.table_prefix import valid
    if not valid(values["FINFLOCK_POSTGRES_TABLE_PREFIX"]):
        raise RuntimeError("FINFLOCK_POSTGRES_TABLE_PREFIX must be lower-case letters, digits and underscores, "
                           "start with a letter, end with '_' and be at most 24 characters")
    return {"host": host, "port": int(os.getenv("FINFLOCK_POSTGRES_PORT", "5432")),
            "user": values["FINFLOCK_POSTGRES_USER"], "password": os.getenv("FINFLOCK_POSTGRES_PASSWORD", ""),
            "name": values["FINFLOCK_POSTGRES_DB"], "prefix": values["FINFLOCK_POSTGRES_TABLE_PREFIX"]}


def check(cfg):
    """Connect to the database the account lives in. Raises when it does not exist or refuses this user."""
    import psycopg
    with psycopg.connect(host=cfg["host"], port=cfg["port"], user=cfg["user"], password=cfg["password"],
                         dbname=cfg["name"], connect_timeout=5, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_schema()")
            schema = cursor.fetchone()[0]
    if not schema:
        raise RuntimeError(f"The PostgreSQL user has no usable schema in database '{cfg['name']}'.")
    print(f"Paper account tables: '{cfg['prefix']}*' in database '{cfg['name']}', schema '{schema}'.", flush=True)
    return {"db": cfg["name"], "schema": schema, "prefix": cfg["prefix"]}


def ensure_database():
    if not os.getenv("FINFLOCK_POSTGRES_HOST", "").strip():
        print("FINFLOCK_POSTGRES_HOST is not set; using SQLite.", flush=True)
        return None
    import psycopg

    cfg = _settings()
    max_attempts = int(os.getenv("DATABASE_BOOTSTRAP_MAX_ATTEMPTS", "30"))
    retry_seconds = float(os.getenv("DATABASE_BOOTSTRAP_RETRY_SECONDS", "2"))
    for attempt in range(1, max_attempts + 1):
        try:
            socket.getaddrinfo(cfg["host"], cfg["port"])
            return check(cfg)
        except socket.gaierror:
            error = f"PostgreSQL hostname '{cfg['host']}' cannot be resolved"
        except psycopg.OperationalError as exc:
            error = f"PostgreSQL at {cfg['host']}:{cfg['port']} is not reachable: {exc}"
        if attempt == max_attempts:
            raise RuntimeError(f"{error}. The Gateway container is probably not attached to the PostgreSQL Docker network.")
        print(f"{error}. Retrying in {retry_seconds:g} seconds ({attempt}/{max_attempts}).", file=sys.stderr, flush=True)
        time.sleep(retry_seconds)


if __name__ == "__main__":
    ensure_database()
