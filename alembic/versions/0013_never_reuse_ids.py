"""Never reuse comic / series IDs

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-21

Without AUTOINCREMENT, SQLite hands the highest deleted ID to the next
row. A new comic then took over whatever still pointed at the deleted
one (bookmarks, cached pages, leftover link rows). The two tables are
rebuilt with AUTOINCREMENT; the data and indexes stay as they are.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0013"
down_revision: Union[str, None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _rebuild(autoincrement: bool) -> None:
    for table in ("series", "comic"):
        with op.batch_alter_table(
            table,
            recreate="always",
            table_kwargs={"sqlite_autoincrement": autoincrement},
        ):
            pass


def upgrade() -> None:
    _rebuild(True)


def downgrade() -> None:
    _rebuild(False)
