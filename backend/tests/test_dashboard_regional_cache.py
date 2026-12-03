"""2026-12-03: the dashboard's region-wide monthly sums and row counts are kept until a data-source row changes."""
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import EmissionFactor, EnergyMonthly


def _row(index, month, grid_id, kwh):
    return EnergyMonthly(id=index, source="국토교통부 건축HUB", sigungu_code="52111", bjdong_code="10100", bun=str(index), ji="0",
                         use_ym=month, energy_type="ELECTRICITY", usage_kwh=kwh, grid_id=grid_id, raw_record={})


def test_regional_stats_are_the_direct_values_and_kept_until_the_sources_change(monkeypatch):
    import app.quality as quality
    from app import service

    engine = create_engine("sqlite+pysqlite:///:memory:")
    EnergyMonthly.__table__.create(engine)
    EmissionFactor.__table__.create(engine)
    TestSession = sessionmaker(engine)
    monkeypatch.setattr(service, "_REGIONAL", {})
    monkeypatch.setattr(service, "_REGIONAL_LOCKS", {})
    monkeypatch.setattr(quality, "quality_stamp", lambda db: "s1")
    with TestSession() as db:
        db.add_all([_row(1, "202501", "cell_1", 100.0), _row(2, "202501", None, 50.0), _row(3, "202503", "cell_1", 10.0)])
        db.commit()
        regional, count, matched = service.regional_energy_stats(db, 2025, None, None)
        direct = service.monthly_energy(db, year=2025)
        assert regional == direct and count == 3 and matched == 2
        assert regional[0]["electricity_kwh"] == 150.0 and regional[2]["electricity_kwh"] == 10.0
        db.add(_row(4, "202502", "cell_1", 7.0))
        db.commit()
        assert service.regional_energy_stats(db, 2025, None, None)[1] == 3  # kept: no collection finished
        monkeypatch.setattr(quality, "quality_stamp", lambda db: "s2")  # a collection finished
        regional2, count2, matched2 = service.regional_energy_stats(db, 2025, None, None)
        assert count2 == 4 and matched2 == 3 and regional2[1]["electricity_kwh"] == 7.0


def test_regional_stats_are_counted_again_when_the_row_condition_changes(monkeypatch):
    """2026-12-03: the row condition is part of the key, so a changed region rule never reuses the old sums."""
    import app.quality as quality
    from app import service

    engine = create_engine("sqlite+pysqlite:///:memory:")
    EnergyMonthly.__table__.create(engine)
    EmissionFactor.__table__.create(engine)
    TestSession = sessionmaker(engine)
    monkeypatch.setattr(service, "_REGIONAL", {})
    monkeypatch.setattr(service, "_REGIONAL_LOCKS", {})
    monkeypatch.setattr(quality, "quality_stamp", lambda db: "s1")   # no collection in between
    with TestSession() as db:
        db.add_all([_row(1, "202501", "cell_1", 100.0), _row(2, "202501", None, 50.0)])
        db.commit()
        everything = service.regional_energy_stats(db, 2025, None, EnergyMonthly.sigungu_code.in_(["52111", "52113"]))
        nothing = service.regional_energy_stats(db, 2025, None, EnergyMonthly.sigungu_code.in_(["99999"]))
        assert everything[1] == 2 and nothing[1] == 0
        assert service.regional_energy_stats(db, 2025, None, EnergyMonthly.sigungu_code.in_(["52111", "52113"]))[1] == 2
