"""Database start-up in one place (2026-12-03, finals maintenance M1).

The API start (``main.lifespan``) and the commands (``cli.init_tables``, which ``ops`` also calls) each made the PostGIS
extension, the tables and the migrations in their own copy, with two lists of the modules that define tables. Both now
call ``init_schema``; the table modules are listed once here (the longer of the two former lists, so the API start makes
every table the commands make).
"""
from __future__ import annotations

import importlib

from sqlalchemy import text

# modules whose import registers tables on Base.metadata (models.py itself is imported by db users)
TABLE_MODULES = ("models", "official", "kapt", "kapt_energy", "kma_asos", "sgis", "sgis_grid", "vworld", "energy_parcels",
                 "sgis_grid_official", "regions", "national", "ordinances", "sgis_grid500", "regional_stats", "team_grid",
                 "kcsm100", "solar", "estimates", "reporting")  # reporting: was in neither former list (the API imported it via its router)
OPTIONAL_TABLE_MODULES = ("imports",)  # upload tables; the module needs optional packages


def register_tables() -> None:
    """Import every module that defines tables, so ``create_all`` sees them all."""
    for name in TABLE_MODULES:
        importlib.import_module(f"{__package__}.{name}")
    for name in OPTIONAL_TABLE_MODULES:
        try:
            importlib.import_module(f"{__package__}.{name}")
        except ImportError:
            pass


def init_schema() -> None:
    """PostGIS, every table, then the numbered migrations."""
    from .db import Base, engine
    from .migrations import apply_migrations

    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
    register_tables()
    Base.metadata.create_all(engine)
    apply_migrations(engine)


def ensure_gas_factor_quietly(db) -> None:
    """The city-gas factor row (``emissions.ensure_gas_factor``); a failure leaves the session clean and start-up goes on."""
    try:
        from .emissions import ensure_gas_factor
        ensure_gas_factor(db)
    except Exception:  # noqa: BLE001 - as before: start-up does not stop on this row
        db.rollback()
