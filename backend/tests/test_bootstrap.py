"""시작 준비 한 곳(2026-12-03 M1): API 시작과 명령이 같은 표 목록 · 같은 순서를 쓴다."""
import re
from pathlib import Path

from app import bootstrap

APP = Path(bootstrap.__file__).parent


def test_every_module_that_defines_a_table_is_in_the_start_up_list():
    defines = {p.stem for p in APP.glob("*.py") if re.search(r"__tablename__\s*=", p.read_text(encoding="utf-8"))}
    listed = set(bootstrap.TABLE_MODULES) | set(bootstrap.OPTIONAL_TABLE_MODULES)
    assert defines - listed == set()
    assert listed - defines == set()  # no stale names either


def test_api_start_and_commands_both_use_the_one_start_up():
    main = (APP / "main.py").read_text(encoding="utf-8")
    cli = (APP / "cli.py").read_text(encoding="utf-8")
    for source in (main, cli):
        assert "init_schema()" in source and "ensure_gas_factor_quietly(db)" in source
        assert "create_all(engine)" not in source and "apply_migrations(engine)" not in source


def test_registering_the_tables_puts_them_all_on_the_metadata():
    from app.db import Base
    bootstrap.register_tables()
    names = set(Base.metadata.tables)
    assert {"decision_reports", "parcel_grid", "energy_monthly"} <= names
