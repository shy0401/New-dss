from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import DataSource, EnergyMonthly, WeatherMonthly
from app.quality import calculate_quality, dataset_quality


def test_calculate_quality_averages_only_known_dimensions_with_evidence() -> None:
    result = calculate_quality(
        coverage={"score": 0.8, "evidence": "8 of 10 rows normalized"},
        completeness=None,
        temporal={"score": 0.6, "evidence": "6 of 10 periods"},
        spatial_match=None,
    )

    assert result["overall"] == 0.7
    assert result["known_dimensions"] == 2
    assert result["dimensions"]["coverage"] == {
        "score": 0.8,
        "evidence": "8 of 10 rows normalized",
    }
    assert result["dimensions"]["completeness"]["score"] is None
    assert "2/4" in result["explanation"]


def test_calculate_quality_returns_unknown_when_every_dimension_is_null() -> None:
    result = calculate_quality(None, None, None, None)

    assert result["overall"] is None
    assert result["known_dimensions"] == 0
    assert "available evidence 없음" in result["explanation"]


def test_dataset_quality_uses_actual_energy_rows_for_temporal_and_spatial_scores() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    DataSource.__table__.create(engine)
    EnergyMonthly.__table__.create(engine)
    TestSession = sessionmaker(engine)
    with TestSession() as db:
        db.add(
            DataSource(
                id="energy",
                category="건물 에너지",
                name="test",
                organization="test",
                source_url="https://example.test",
                raw_row_count=4,
                normalized_row_count=3,
                missing_count=1,
            )
        )
        for index, (month, grid_id) in enumerate(
            [("202501", "cell_1"), ("202502", "cell_1"), ("202502", None)], start=1
        ):
            db.add(
                EnergyMonthly(
                    id=index,
                    source="국토교통부 건축HUB",
                    sigungu_code="52110",
                    bjdong_code="10100",
                    bun=str(index),
                    ji="0",
                    use_ym=month,
                    energy_type="ELECTRICITY",
                    usage_kwh=100.0,
                    grid_id=grid_id,
                    raw_record={},
                )
            )
        db.commit()

        result = dataset_quality(db, "energy", year=2025)

    assert result["dimensions"]["coverage"]["score"] == 0.75
    assert result["dimensions"]["completeness"]["score"] == 2 / 3
    assert result["dimensions"]["temporal"]["score"] == 2 / 24
    assert result["dimensions"]["spatial_match"]["score"] == 2 / 3
    assert "2 observed energy-type months" in result["dimensions"]["temporal"]["evidence"]


def test_weather_quality_uses_expected_months_and_observed_days_after_aggregation() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    DataSource.__table__.create(engine)
    WeatherMonthly.__table__.create(engine)
    TestSession = sessionmaker(engine)
    with TestSession() as db:
        db.add(
            DataSource(
                id="weather",
                category="기상",
                name="weather",
                organization="provider",
                source_url="https://example.test",
                raw_row_count=365,
                normalized_row_count=12,
                missing_count=5,
            )
        )
        for month in range(1, 13):
            expected = 31
            observed = 30
            db.add(
                WeatherMonthly(
                    use_ym=f"2025{month:02d}",
                    provider="provider",
                    source_type="UNVERIFIED",
                    latitude=35.8,
                    longitude=127.1,
                    days_observed=observed,
                    expected_days=expected,
                )
            )
        db.commit()

        result = dataset_quality(db, "weather", year=2025)

    assert result["dimensions"]["coverage"]["score"] == 1.0
    assert result["dimensions"]["completeness"]["score"] == 360 / 372
    assert result["dimensions"]["temporal"]["score"] == 1.0
    assert "12 normalized months / 12 expected" in result["dimensions"]["coverage"]["evidence"]



def _fake_quality(monkeypatch, delay=0.2):
    import contextlib
    import time
    from types import SimpleNamespace

    from app import quality

    calls = []

    def slow(db, source_id, year=2025):
        calls.append(source_id)
        time.sleep(delay)
        return {"overall": 0.5}

    row = SimpleNamespace(normalized_row_count=10)
    bind = object()
    db = SimpleNamespace(get_bind=lambda: bind)
    monkeypatch.setattr(quality, "_dataset_quality", slow)
    monkeypatch.setattr(quality, "_QUALITY", {})
    monkeypatch.setattr(quality, "_QUALITY_LOCKS", {})
    monkeypatch.setattr(quality, "_WARMING", set())
    monkeypatch.setattr(quality, "quality_stamp", lambda db: str(row.normalized_row_count))
    monkeypatch.setattr(quality, "_session_for", lambda bind: contextlib.nullcontext(db))
    return quality, calls, row, db


def test_dataset_quality_counts_a_source_once_when_requests_arrive_together(monkeypatch) -> None:
    """2026-12-03: screens asked for the same source together and each counted it (dashboard 504)."""
    import threading

    quality, calls, row, db = _fake_quality(monkeypatch)
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(quality.dataset_quality(db, "energy", 2025))) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert calls == ["energy"]
    assert answers == [{"overall": 0.5}] * 6
    row.normalized_row_count = 11  # a finished collection changes a source row, so the next ask counts again
    quality.dataset_quality(db, "energy", 2025)
    assert calls == ["energy", "energy"]


def test_cached_quality_does_not_wait_and_counts_once_in_the_background(monkeypatch) -> None:
    """The source list answers at once: no score (None) until the background count is done, then the score."""
    import time

    quality, calls, row, db = _fake_quality(monkeypatch, delay=0.3)
    started = time.monotonic()
    first = [quality.cached_quality(db, sid, 2025, None, ["energy", "kapt"]) for sid in ("energy", "kapt", "energy")]
    assert time.monotonic() - started < 0.2
    assert first == [None, None, None]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and quality.cached_quality(db, "kapt", 2025, None, ["energy", "kapt"]) is None:
        time.sleep(0.05)
    assert quality.cached_quality(db, "energy", 2025) == {"overall": 0.5}
    assert quality.cached_quality(db, "kapt", 2025) == {"overall": 0.5}
    assert calls == ["energy", "kapt"]
