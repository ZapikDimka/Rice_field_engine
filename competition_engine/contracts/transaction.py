"""Відкрита SQL-сесія PostgreSQL; commit/rollback виконує лише власник операції."""

from typing import TypeAlias

from psycopg import Connection
from psycopg.rows import TupleRow

Transaction: TypeAlias = Connection[TupleRow]
