"""PostgreSQL with this session's table prefix on index and constraint names that migrations add by name.

`config.table_prefix` renames what a model declares. A migration's AddIndex, AddConstraint, RemoveIndex,
RemoveConstraint and RenameIndex carry their own objects, which never pass through a model, so the schema
editor prefixes them here. PostgreSQL scopes these names to the schema, which this session shares with the
Backend, the IB Gateway child and other Zerodha sessions (errorfixx.md F13).
"""
from django.db.backends.postgresql import base, schema

from config.table_prefix import prefixed


class DatabaseSchemaEditor(schema.DatabaseSchemaEditor):
    def add_index(self, model, index, concurrently=False):
        return super().add_index(model, prefixed(index), concurrently)

    def remove_index(self, model, index, concurrently=False):
        return super().remove_index(model, prefixed(index), concurrently)

    def rename_index(self, model, old_index, new_index):
        return super().rename_index(model, prefixed(old_index), prefixed(new_index))

    def add_constraint(self, model, constraint):
        return super().add_constraint(model, prefixed(constraint))

    def remove_constraint(self, model, constraint):
        return super().remove_constraint(model, prefixed(constraint))


class DatabaseWrapper(base.DatabaseWrapper):
    SchemaEditorClass = DatabaseSchemaEditor
