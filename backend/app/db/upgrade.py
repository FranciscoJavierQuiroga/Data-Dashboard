from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

_COLUMNS: dict[str, dict[str, str]] = {
    "users": {
        "eps_id": "INTEGER",
    },
    "import_batches": {
        "eps_id": "INTEGER",
        "period_year": "INTEGER",
        "period_month": "INTEGER",
        "reviewed_by_id": "INTEGER",
        "reviewed_at": "TIMESTAMP",
        "review_notes": "TEXT",
        "quality_report": "JSON NOT NULL DEFAULT '{}'",
    },
}


def ensure_schema(engine: Engine) -> None:
    """Add columns introduced after the first deployment without requiring Alembic."""
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as connection:
        for table, columns in _COLUMNS.items():
            if table not in existing_tables:
                continue
            present = {column["name"] for column in inspector.get_columns(table)}
            for name, sql_type in columns.items():
                if name not in present:
                    connection.execute(
                        text(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")
                    )
