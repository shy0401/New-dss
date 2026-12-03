"""표 변경 계수 도장과 그 기억(2026-12-03 M5): 전처럼 정해진 시간은 그대로 쓰고, 그 뒤에는 표가 그대로일 때만 계속 쓴다."""
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import data_stamp
from app.data_stamp import StampedMemo, table_stamp


def test_no_counters_outside_postgresql():
    db = sessionmaker(create_engine("sqlite+pysqlite:///:memory:"))()
    assert table_stamp(db, ("energy_monthly",)) is None


def _memo(monkeypatch, stamp, **kw):
    clock = {"now": 1000.0}
    asked = []
    monkeypatch.setattr(data_stamp.time, "monotonic", lambda: clock["now"])

    def fake_stamp(db, tables):
        asked.append(tuple(tables))
        return stamp["now"]
    monkeypatch.setattr(data_stamp, "table_stamp", fake_stamp)
    return StampedMemo(("t",), ttl_s=300, recheck_s=5, **kw), clock, asked


def test_kept_for_the_fixed_time_then_while_the_table_is_unchanged(monkeypatch):
    stamp = {"now": "t:1,0,0,0"}
    memo, clock, asked = _memo(monkeypatch, stamp)
    computed = []

    def compute():
        computed.append(clock["now"])
        return len(computed)
    assert memo.get(None, "k", compute) == 1
    clock["now"] += 299
    assert memo.get(None, "k", compute) == 1 and len(asked) == 1   # within the fixed time: the stamp is not even asked
    clock["now"] += 3600                                            # an hour later, nothing written: still the same value
    assert memo.get(None, "k", compute) == 1 and len(asked) == 2
    clock["now"] += 2
    assert memo.get(None, "k", compute) == 1 and len(asked) == 2   # asked at most every recheck_s
    stamp["now"] = "t:2,0,0,0"                                      # a collection wrote rows
    clock["now"] += 5
    assert memo.get(None, "k", compute) == 2 and len(computed) == 2


def test_a_moving_table_is_read_again_no_more_often_than_before(monkeypatch):
    stamp = {"now": "t:1,0,0,0"}
    memo, clock, _ = _memo(monkeypatch, stamp)
    computed = []
    for minute in range(10):
        stamp["now"] = f"t:{minute},0,0,0"                          # rows written all the time
        memo.get(None, "k", lambda: computed.append(clock["now"]) or len(computed))
        clock["now"] += 60
    assert len(computed) == 2                                       # at 0 and after five minutes, as with the old fixed time


def test_without_counters_only_the_fixed_time_applies_and_failed_reads_are_not_kept(monkeypatch):
    stamp = {"now": None}
    memo, clock, _ = _memo(monkeypatch, stamp, keep=lambda v: v is not None)
    values = iter([None, 7, 8])
    assert memo.get(None, "k", lambda: next(values)) is None       # a failed read is not kept
    assert memo.get(None, "k", lambda: next(values)) == 7
    clock["now"] += 301
    assert memo.get(None, "k", lambda: next(values)) == 8           # no counters: re-read after the fixed time
    data_stamp.forget_all()
    assert len(memo) == 0


def test_pooled_rows_are_read_again_when_the_regions_change(monkeypatch):
    """Accuracy re-check 2026-12-03: the rows a region pools come from its 법정 codes (or, without codes, from the codes the
    other regions claim), so the memo is keyed by exactly those codes; a status update of study_regions does not drop it."""
    from types import SimpleNamespace
    from app import service
    assert service._POOLED_ROWS.tables == ("energy_monthly",)
    reads = []
    monkeypatch.setattr(service, "_read_pooled_rows", lambda db, year, sc: reads.append(sc.legal_codes) or [])
    db = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")))
    def sc(legal, foreign=()):
        return SimpleNamespace(code="X", is_default=not legal, legal_codes=legal, foreign_legal=foreign)
    service._pooled_rows(db, 2024, sc(("52111",)))
    service._pooled_rows(db, 2024, sc(("52111",)))
    service._pooled_rows(db, 2024, sc(("52111", "52113")))
    service._pooled_rows(db, 2024, sc((), ("11110",)))
    service._pooled_rows(db, 2024, sc((), ("11110",)))
    service._pooled_rows(db, 2024, sc((), ("11110", "26440")))  # another region claimed its codes
    assert reads == [("52111",), ("52111", "52113"), (), ()]


def test_a_failed_coverage_read_is_not_kept_an_empty_table_is(monkeypatch):
    """Accuracy re-check 2026-12-03: a failed read gives the empty summary as before and is asked again; an empty table
    (read without error) is kept like any other answer."""
    from app import sgis_grid500

    class Broken:
        def execute(self, *a, **k):
            raise RuntimeError("no table")

        def rollback(self):
            pass
    ok, summary = sgis_grid500._read_coverage(Broken())
    assert ok is False and summary["rows"] == 0
    assert sgis_grid500._COVERAGE.keep((False, summary)) is False and sgis_grid500._COVERAGE.keep((True, summary)) is True
