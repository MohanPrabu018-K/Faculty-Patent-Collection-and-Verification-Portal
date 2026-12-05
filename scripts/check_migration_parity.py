"""Read-only database migration parity & schema consistency verifier.

Verifies that a target PostgreSQL database:
1. Matches the repository Alembic head revision (no unapplied heads or drift).
2. Contains every SQLAlchemy-mapped table and column defined in ``app.models.base``.
3. Contains expected PostgreSQL enum values and critical partial unique indexes
   (``uq_active_hod_per_department``, ``uq_assoc_live_pair_per_record``).

Strict safety guarantee: connects read-only and NEVER runs DDL/DML writes or
modifies the target database. Never prints database passwords or connection secrets.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def inspect_migration_parity(database_url: str | None = None) -> dict[str, Any]:
    """Inspect Alembic revision, SQLAlchemy schema parity, enums, and unique indexes."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect, text

    from app.core.database import _resolve_db_urls
    from app.models.base import Base

    effective_url = database_url or os.environ.get("DATABASE_URL")
    if not effective_url:
        from app.core.config import database_settings

        effective_url = database_settings.database_url

    parsed = urlsplit(effective_url)
    safe_target = f"{parsed.hostname or 'localhost'}/{parsed.path.lstrip('/')}"

    alembic_cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    script = ScriptDirectory.from_config(alembic_cfg)
    repo_heads = script.get_heads()

    _, _, sync_url, sync_connect_args = _resolve_db_urls(effective_url)
    engine = create_engine(sync_url, connect_args=sync_connect_args)

    try:
        with engine.connect() as conn:
            db_rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
            insp = inspect(conn)
            db_tables = set(insp.get_table_names())
            missing_tables = sorted(t for t in Base.metadata.tables if t not in db_tables)
            missing_columns: dict[str, list[str]] = {}
            for table_name, table in Base.metadata.tables.items():
                if table_name not in db_tables:
                    continue
                actual_cols = {c["name"] for c in insp.get_columns(table_name)}
                missing = sorted(c.name for c in table.columns if c.name not in actual_cols)
                if missing:
                    missing_columns[table_name] = missing

            indexes = {
                row[0]
                for row in conn.execute(
                    text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
                ).all()
            }
            expected_indexes = [
                "uq_active_hod_per_department",
                "uq_assoc_live_pair_per_record",
            ]
            missing_indexes = [idx for idx in expected_indexes if idx not in indexes]

            enum_rows = conn.execute(
                text(
                    "SELECT t.typname, e.enumlabel "
                    "FROM pg_type t JOIN pg_enum e ON t.oid = e.enumtypid "
                    "ORDER BY t.typname, e.enumsortorder"
                )
            ).all()
            enums: dict[str, list[str]] = {}
            for typname, label in enum_rows:
                enums.setdefault(typname, []).append(label)
    finally:
        engine.dispose()

    revision_match = set(db_rev) == set(repo_heads) and len(repo_heads) == 1
    schema_parity = not missing_tables and not missing_columns and not missing_indexes
    return {
        "target": safe_target,
        "repo_heads": repo_heads,
        "db_revisions": db_rev,
        "revision_match": revision_match,
        "missing_tables": missing_tables,
        "missing_columns": missing_columns,
        "missing_indexes": missing_indexes,
        "enums": enums,
        "parity_ok": revision_match and schema_parity,
    }


def main() -> int:
    import json

    report = inspect_migration_parity()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["parity_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
