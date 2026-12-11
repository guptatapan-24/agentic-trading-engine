#!/usr/bin/env python3
"""Make sure this Gateway's PostgreSQL storage exists, and say which one to use.

Runs from entrypoint.sh before migrations. A no-op when FINFLOCK_POSTGRES_HOST is unset (the SQLite path used
for local runs and tests).

The paper account must survive a redeploy (errorfixx.md F1), so the choice is deterministic and sticky:
1. the dedicated database FINFLOCK_POSTGRES_DB, if it exists;
2. else a schema of that name inside FINFLOCK_POSTGRES_FALLBACK_DB, if it exists (an earlier start used it);
3. else CREATE DATABASE FINFLOCK_POSTGRES_DB;
4. else, when the server refuses CREATE DATABASE, CREATE SCHEMA in FINFLOCK_POSTGRES_FALLBACK_DB.
An earlier choice is never abandoned for another one, so the account is never silently replaced by a fresh one.
With `--env-file PATH` the choice is written there as shell exports (FINFLOCK_POSTGRES_DB, FINFLOCK_POSTGRES_SCHEMA)
for entrypoint.sh to source. Any failure raises: the container does not start rather than start empty.
"""
import os
import shlex
import socket
import sys
import time
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=False)


def _settings():
    host = os.getenv("FINFLOCK_POSTGRES_HOST", "").strip()
    name = os.getenv("FINFLOCK_POSTGRES_DB", "").strip()
    user = os.getenv("FINFLOCK_POSTGRES_USER", "").strip()
    password = os.getenv("FINFLOCK_POSTGRES_PASSWORD", "")
    missing = [key for key, value in (("FINFLOCK_POSTGRES_DB", name), ("FINFLOCK_POSTGRES_USER", user),
                                      ("FINFLOCK_POSTGRES_PASSWORD", password)) if not value]
    if missing:
        raise RuntimeError(f"{', '.join(missing)} must be set when FINFLOCK_POSTGRES_HOST is set")
    return {"host": host, "port": int(os.getenv("FINFLOCK_POSTGRES_PORT", "5432")), "user": user,
            "password": password, "name": name,
            "fallback": os.getenv("FINFLOCK_POSTGRES_FALLBACK_DB", "").strip(),
            # pg_database is visible and CREATE DATABASE runs from any database; the platform's own database is
            # the one this user is known to reach, so it is preferred over "postgres".
            "maintenance": (os.getenv("FINFLOCK_POSTGRES_MAINTENANCE_DB", "").strip()
                            or os.getenv("FINFLOCK_POSTGRES_FALLBACK_DB", "").strip() or "postgres")}


def _connect(cfg, dbname):
    import psycopg
    return psycopg.connect(host=cfg["host"], port=cfg["port"], user=cfg["user"], password=cfg["password"],
                           dbname=dbname, connect_timeout=5, autocommit=True)


def _schema_exists(cfg, dbname, schema):
    with _connect(cfg, dbname) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = %s", (schema,))
        return cursor.fetchone() is not None


def _create_schema(cfg, dbname, schema):
    from psycopg import sql
    with _connect(cfg, dbname) as connection, connection.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))


def resolve(cfg):
    """Return {"db": ..., "schema": ...}: where the paper account lives. Raises when nothing is usable."""
    from psycopg import sql
    from psycopg.errors import DuplicateDatabase, InsufficientPrivilege

    name, fallback = cfg["name"], cfg["fallback"]
    with _connect(cfg, cfg["maintenance"]) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
        if cursor.fetchone():
            print(f"Database '{name}' already exists.", flush=True)
            return {"db": name, "schema": ""}
    if fallback and _schema_exists(cfg, fallback, name):
        print(f"Schema '{name}' in database '{fallback}' already exists.", flush=True)
        return {"db": fallback, "schema": name}
    with _connect(cfg, cfg["maintenance"]) as connection, connection.cursor() as cursor:
        try:
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            print(f"Created database '{name}'.", flush=True)
            return {"db": name, "schema": ""}
        except DuplicateDatabase:
            print(f"Database '{name}' was created concurrently.", flush=True)
            return {"db": name, "schema": ""}
        except InsufficientPrivilege:
            if not fallback:
                raise RuntimeError(
                    f"The PostgreSQL user may not create database '{name}' and no FINFLOCK_POSTGRES_FALLBACK_DB "
                    "is set: the paper account has nowhere durable to live.")
    _create_schema(cfg, fallback, name)
    print(f"CREATE DATABASE is not allowed; created schema '{name}' in database '{fallback}'.", flush=True)
    return {"db": fallback, "schema": name}


def ensure_database(env_file=None):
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
            target = resolve(cfg)
            break
        except socket.gaierror:
            error = f"PostgreSQL hostname '{cfg['host']}' cannot be resolved"
        except psycopg.OperationalError as exc:
            error = f"PostgreSQL at {cfg['host']}:{cfg['port']} is not reachable: {exc}"
        if attempt == max_attempts:
            raise RuntimeError(f"{error}. The Gateway container is probably not attached to the PostgreSQL Docker network.")
        print(f"{error}. Retrying in {retry_seconds:g} seconds ({attempt}/{max_attempts}).", file=sys.stderr, flush=True)
        time.sleep(retry_seconds)
    if env_file:
        Path(env_file).write_text(
            f"export FINFLOCK_POSTGRES_DB={shlex.quote(target['db'])}\n"
            f"export FINFLOCK_POSTGRES_SCHEMA={shlex.quote(target['schema'])}\n")
    return target


if __name__ == "__main__":
    arguments = sys.argv[1:]
    ensure_database(arguments[1] if len(arguments) == 2 and arguments[0] == "--env-file" else None)
