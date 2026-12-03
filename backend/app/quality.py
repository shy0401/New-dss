"""Evidence-backed dataset quality scores.

Unknown dimensions remain ``None`` and never lower or inflate the overall
score.  The overall score is the unweighted mean of dimensions supported by
evidence from stored rows.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy import distinct, func, select

from .models import Building, DataSource, EnergyMonthly, Grid, PopulationGrid, WeatherMonthly


DIMENSIONS = ("coverage", "completeness", "temporal", "spatial_match")


def _dimension(value: Any) -> dict[str, Any]:
    if value is None:
        return {"score": None, "evidence": "available evidence 없음"}
    if isinstance(value, dict):
        score = value.get("score")
        evidence = value.get("evidence") or "근거 설명 없음"
    else:
        score = value
        evidence = "caller-provided score"
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise ValueError("quality score must be numeric or null")
    if not 0 <= float(score) <= 1:
        raise ValueError("quality score must be between 0 and 1")
    return {"score": float(score), "evidence": str(evidence)}


def calculate_quality(
    coverage: float | dict[str, Any] | None,
    completeness: float | dict[str, Any] | None,
    temporal: float | dict[str, Any] | None,
    spatial_match: float | dict[str, Any] | None,
) -> dict[str, Any]:
    """Calculate a transparent [0, 1] score from known dimensions only."""

    dimensions = {
        name: _dimension(value)
        for name, value in zip(
            DIMENSIONS,
            (coverage, completeness, temporal, spatial_match),
            strict=True,
        )
    }
    known = [item["score"] for item in dimensions.values() if item["score"] is not None]
    if known:
        overall = sum(known) / len(known)
        explanation = (
            f"{len(known)}/4 dimensions supported by available evidence; "
            "overall is the mean of known dimensions only."
        )
    else:
        overall = None
        explanation = "0/4 dimensions supported; available evidence 없음."
    return {
        "overall": overall,
        "known_dimensions": len(known),
        "dimensions": dimensions,
        "explanation": explanation,
    }


def _ratio(numerator: int, denominator: int, evidence: str) -> dict[str, Any] | None:
    if denominator <= 0:
        return None
    return {"score": min(max(numerator / denominator, 0.0), 1.0), "evidence": evidence}


# The dashboard asks for every source's quality on each open and year change (28 sources, 1.6 s of
# counting on 2026-10-14). Quality only moves when a collection finishes, which updates a source row.
# 2026-11-24: the energy sources took seconds (24M rows), so the answer was kept 30 minutes.
# 2026-12-03: with 24 million energy rows on a hard disk and the database held to 2 GB, one source's
# counts read the whole table (minutes each), so the dashboard and every screen's title block ran past the
# 240 s proxy limit (504 · 500). Now (docs/records/2026-12-03-quality-single-flight.md):
# - the answer is keyed by every source row (row counts, status): a finished collection starts a new count,
#   nothing else does (not an api restart);
# - it is also kept on disk (DATA_DIR/cache/quality/<year>.json), so restarting or rebuilding the api does
#   not count again;
# - one request counts a source at a time, the others wait for it and take its answer;
# - the source list (``cached_quality``) never waits: a source not counted yet shows no score (None) while
#   one background thread counts the year.
QUALITY_TTL_S = 24 * 3600
_QUALITY: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_QUALITY_LOCKS: dict[tuple[Any, ...], Any] = {}
_QUALITY_GUARD = threading.Lock()
_WARMING: set[tuple[Any, ...]] = set()


def quality_stamp(db: Any) -> str:
    """One text for the state of every source row (30 rows: cheap): row counts and status, not the collection time.
    A finished collection changes the counts; the api start-up only re-stamps the time of the ``factors`` row
    (``collect_factors``), which must not throw every kept value away (2026-12-03)."""
    rows = db.execute(
        select(DataSource.id, DataSource.normalized_row_count, DataSource.raw_row_count, DataSource.missing_count, DataSource.status)
        .order_by(DataSource.id)
    ).all()
    return hashlib.sha256(json.dumps([[str(v) for v in row] for row in rows]).encode()).hexdigest()


def _disk_path(year: int) -> Path | None:
    root = os.getenv("DATA_DIR")
    if not root or os.getenv("PYTEST_CURRENT_TEST"):
        return None
    return Path(root) / "cache" / "quality" / f"{int(year)}.json"


def _disk_read(year: int, stamp: str) -> dict[str, Any]:
    path = _disk_path(year)
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if data.get("stamp") != stamp or time.time() - float(data.get("at", 0)) > QUALITY_TTL_S:
        return {}
    return data.get("values") or {}


def _disk_write(year: int, stamp: str, source_id: str, value: dict[str, Any]) -> None:
    path = _disk_path(year)
    if path is None:
        return
    try:
        values = _disk_read(year, stamp)
        values[source_id] = value
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"stamp": stamp, "at": time.time(), "values": values}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except (OSError, TypeError, ValueError):
        pass  # the disk copy only saves time; the answer itself is unchanged


def _key(db: Any, source_id: str, year: int, stamp: str) -> tuple[Any, ...]:
    return (id(db.get_bind()), source_id, int(year), stamp)


def _fresh(key: tuple[Any, ...]) -> dict[str, Any] | None:
    hit = _QUALITY.get(key)
    if hit and time.monotonic() - hit[0] < QUALITY_TTL_S:
        return hit[1]
    return None


def _remember(key: tuple[Any, ...], value: dict[str, Any]) -> None:
    with _QUALITY_GUARD:
        if len(_QUALITY) > 512:
            _QUALITY.clear()
            _QUALITY_LOCKS.clear()
        _QUALITY[key] = (time.monotonic(), value)


def _known(db: Any, source_id: str, year: int, stamp: str) -> dict[str, Any] | None:
    key = _key(db, source_id, year, stamp)
    value = _fresh(key)
    if value is None:
        value = _disk_read(year, stamp).get(source_id)
        if value is not None:
            _remember(key, value)
    return value


def dataset_quality(db: Any, source_id: str, year: int = 2025, stamp: str | None = None) -> dict[str, Any]:
    """Quality of one source for ``year``: kept until a source row changes, one count at a time per key."""
    stamp = stamp or quality_stamp(db)
    value = _known(db, source_id, year, stamp)
    if value is not None:
        return value
    key = _key(db, source_id, year, stamp)
    with _QUALITY_GUARD:
        lock = _QUALITY_LOCKS.setdefault(key, threading.Lock())
    with lock:
        value = _known(db, source_id, year, stamp)
        if value is not None:
            return value
        value = _dataset_quality(db, source_id, year)
        _remember(key, value)
        _disk_write(year, stamp, source_id, value)
    return value


def cached_quality(db: Any, source_id: str, year: int = 2025, stamp: str | None = None,
                   source_ids: list[str] | None = None) -> dict[str, Any] | None:
    """The quality already counted, or None at once while one background thread counts ``source_ids``."""
    stamp = stamp or quality_stamp(db)
    value = _known(db, source_id, year, stamp)
    if value is None:
        _warm_in_background(db, int(year), stamp, source_ids or [source_id])
    return value


def _session_for(bind: Any) -> Any:
    from sqlalchemy.orm import Session as OrmSession
    return OrmSession(bind)


def _warm_in_background(db: Any, year: int, stamp: str, source_ids: list[str]) -> None:
    job = (id(db.get_bind()), year, stamp)
    with _QUALITY_GUARD:
        if job in _WARMING:
            return
        _WARMING.add(job)
    bind = db.get_bind()

    def run() -> None:
        try:
            with _session_for(bind) as session:
                for source_id in source_ids:
                    try:
                        dataset_quality(session, source_id, year, stamp)
                    except Exception:  # noqa: BLE001 - one source's failure leaves its score empty, not the rest
                        session.rollback()
        finally:
            with _QUALITY_GUARD:
                _WARMING.discard(job)

    threading.Thread(target=run, name=f"quality-{year}", daemon=True).start()


def _dataset_quality(db: Any, source_id: str, year: int = 2025) -> dict[str, Any]:
    """Calculate quality from the source catalogue and its stored normalized rows."""

    source = db.get(DataSource, source_id)
    if source is None:
        raise LookupError(f"data source not found: {source_id}")

    raw_count = int(source.raw_row_count or 0)
    normalized_count = int(source.normalized_row_count or 0)
    coverage = _ratio(
        normalized_count,
        raw_count,
        f"{normalized_count} normalized rows / {raw_count} raw rows",
    )
    missing_count = source.missing_count
    completeness = None
    if normalized_count > 0 and missing_count is not None:
        present = max(normalized_count - int(missing_count), 0)
        completeness = _ratio(
            present,
            normalized_count,
            f"{present} complete rows / {normalized_count} normalized rows",
        )

    temporal = None
    spatial_match = None
    year_prefix = str(year)
    if source_id == "energy" or "에너지" in source.category:
        base = EnergyMonthly.use_ym.startswith(year_prefix)
        if source_id != "energy":
            base = (EnergyMonthly.source == source_id) & base
        # 2026-11-24: one pass instead of three over the 24M-row table (energy 8.3 s, kapt_energy 6.7 s): rows per
        # (month, energy type) group, COUNT(grid_id) = rows with a grid. The number of groups is the former DISTINCT.
        groups = db.execute(
            select(EnergyMonthly.use_ym, EnergyMonthly.energy_type, func.count(), func.count(EnergyMonthly.grid_id))
            .where(base)
            .group_by(EnergyMonthly.use_ym, EnergyMonthly.energy_type)
        ).all()
        total = sum(int(row[2]) for row in groups)
        matched = sum(int(row[3]) for row in groups)
        energy_type_months = len(groups)
        temporal = _ratio(
            energy_type_months,
            24,
            f"{energy_type_months} observed energy-type months in {year} / 24 expected (12 x electricity/gas)",
        )
        spatial_match = _ratio(matched, total, f"{matched} grid-matched rows / {total} rows")
    elif source_id == "weather" or "기상" in source.category:
        base = WeatherMonthly.use_ym.startswith(year_prefix)
        months = int(
            db.scalar(select(func.count(distinct(WeatherMonthly.use_ym))).where(base)) or 0
        )
        observed_days, expected_days = db.execute(
            select(
                func.coalesce(func.sum(WeatherMonthly.days_observed), 0),
                func.coalesce(func.sum(WeatherMonthly.expected_days), 0),
            ).where(base)
        ).one()
        coverage = _ratio(
            months,
            12,
            f"{months} normalized months / 12 expected in {year}",
        )
        completeness = _ratio(
            int(observed_days),
            int(expected_days),
            f"{int(observed_days)} observed days / {int(expected_days)} expected days",
        )
        temporal = _ratio(months, 12, f"{months} distinct months in {year} / 12 expected")
    elif source_id == "buildings" or "건축물" in source.category:
        base = Building.id.is_not(None) if source_id == "buildings" else Building.source == source_id
        total = int(db.scalar(select(func.count()).select_from(Building).where(base)) or 0)
        matched = int(
            db.scalar(
                select(func.count()).select_from(Building).where(base, Building.grid_id.is_not(None))
            )
            or 0
        )
        spatial_match = _ratio(matched, total, f"{matched} grid-matched buildings / {total} buildings")
    elif source_id == "population" or "인구" in source.category:
        base = PopulationGrid.source == source_id
        total = int(db.scalar(select(func.count()).select_from(PopulationGrid).where(base)) or 0)
        matched = int(
            db.scalar(
                select(func.count())
                .select_from(PopulationGrid)
                .where(base, PopulationGrid.grid_id.is_not(None))
            )
            or 0
        )
        spatial_match = _ratio(matched, total, f"{matched} grid-referenced rows / {total} rows")
    elif source_id == "grid" or "격자" in source.category:
        total = int(db.scalar(select(func.count()).select_from(Grid)) or 0)
        spatial_match = (
            {"score": 1.0, "evidence": f"{total} stored grid geometries validated at import"}
            if total
            else None
        )

    result = calculate_quality(coverage, completeness, temporal, spatial_match)
    result.update({"source_id": source_id, "year": year})
    return result
