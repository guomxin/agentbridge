"""Compose local store mutations without opening a second writer transaction."""
from contextlib import contextmanager


@contextmanager
def store_transaction(store, connection=None):
    if connection is not None:
        if not connection.in_transaction:
            raise ValueError("an explicit store connection requires an active transaction")
        if not connection.execute("PRAGMA foreign_keys").fetchone()[0]:
            raise ValueError("enable foreign keys before opening a shared store transaction")
        yield connection
        return
    with store._connect() as owned:
        owned.execute("BEGIN IMMEDIATE")
        yield owned
