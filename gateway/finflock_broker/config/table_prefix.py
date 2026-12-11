"""Give every table of this broker session its own name prefix inside the platform's shared database.

The hosting platform allows neither CREATE DATABASE nor CREATE SCHEMA (`qfs_guard.no_new_schema`, 11 Dec 2026,
errorfixx.md F13), so the paper account lives in the database and schema the Backend itself uses. Those already
hold the IB Gateway child's tables, which have the same app label (`gateway_service_*`) and the same Django
bookkeeping tables (`django_migrations`, `django_content_type`). The prefix keeps every session's tables, its
migration history and its index and constraint names apart from all of them, and it derives from the session id
alone, so every recreation of the same session finds the same account.

`install(prefix)` is called from settings before any model class exists. It renames each model's table, and the
explicitly named indexes and constraints (PostgreSQL names those per schema, so two sessions would otherwise
clash). It also applies to the models Django builds while migrating, and to its own migration recorder. Indexes
and constraints that a migration adds by name are prefixed by the schema editor (config/prefixed_postgresql).
"""
import re

from django.db.models.signals import class_prepared

_VALID = re.compile(r"^[a-z][a-z0-9_]{1,22}_$")
_prefix = ""


def valid(prefix):
    return bool(_VALID.match(prefix or ""))


def prefixed(item):
    """A copy of an index or constraint with the prefix on its name (the object itself is never changed)."""
    if not _prefix or not item.name or item.name.startswith(_prefix):
        return item
    item = item.clone()
    item.name = f"{_prefix}{item.name}"
    return item


def _rename(sender, **kwargs):
    meta = sender._meta
    if not meta.db_table.startswith(_prefix):
        meta.db_table = f"{_prefix}{meta.db_table}"
    meta.indexes = [prefixed(item) for item in meta.indexes]
    meta.constraints = [prefixed(item) for item in meta.constraints]


def install(prefix):
    global _prefix
    if not valid(prefix):
        raise ValueError("FINFLOCK_POSTGRES_TABLE_PREFIX must be lower-case letters, digits and underscores, "
                         "start with a letter, end with '_' and be at most 24 characters")
    _prefix = prefix
    class_prepared.connect(_rename, dispatch_uid="finflock_table_prefix")
