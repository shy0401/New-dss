"""보고서 시간 한도(2026-12-03 S5): 바깥 호출은 남은 시간만 기다리고, 시간이 모자라면 그 절만 비우고 보고서는 완성한다."""
import pytest
from fastapi import HTTPException

from app import area_report, budget, team_model


def test_outside_a_budget_every_call_keeps_its_own_limit():
    assert budget.remaining(180) == 180


def test_inside_a_budget_a_call_waits_only_what_is_left(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(budget.time, "monotonic", lambda: clock["now"])
    with budget.time_budget(200):
        assert budget.remaining(230) == 200
        clock["now"] += 150
        assert budget.remaining(180) == 50
        clock["now"] += 80
        assert budget.remaining(180) == 0
    assert budget.remaining(180) == 180


def test_no_narrative_call_without_time_left_and_the_engine_sentences_stand(monkeypatch):
    facts = [{"id": "scope", "text": "구역 A", "numbers": []}]
    monkeypatch.setattr(area_report, "local_narrative", lambda facts: pytest.fail("the model must not be asked"))
    monkeypatch.setattr(budget, "remaining", lambda cap: 5.0)
    out = area_report.summarize_area(facts, use_local=True)
    assert out["mode"] == "TEMPLATE_FALLBACK" and out["paragraphs"] == ["구역 A"] and "시간 한도" in out["reason"]


def test_no_team_model_call_without_time_left(monkeypatch):
    monkeypatch.setattr(team_model, "_call", lambda *a, **k: pytest.fail("the service must not be asked") if a[0] != "/status" else (200, {"status": "ready", "ready_at": "x"}))
    monkeypatch.setattr(budget, "remaining", lambda cap: 0.5)

    class Req:
        headers: dict = {}
    body = team_model.AreaPredictIn(region="52110", grids=["cell_968500_1762000"], new=[{"use": "residential", "floor_area_m2": 1000}])
    monkeypatch.setattr(team_model, "_model_region", lambda db, code, cells: "52110")
    monkeypatch.setattr(team_model, "Session", _NoDb)
    with pytest.raises(HTTPException) as err:
        team_model.predict_area(body, Req())
    assert err.value.status_code == 504 and "시간 한도" in err.value.detail


def test_status_is_asked_once_in_a_few_seconds(monkeypatch):
    calls = []
    monkeypatch.setattr(team_model, "_call", lambda path, *a, **k: calls.append(path) or (200, {"status": "ready", "regions": []}))
    first = team_model.service_status()
    first["status"] = "changed by a caller"
    assert team_model.service_status()["status"] == "ready" and calls == ["/status"]  # a copy each time, asked once
    team_model.forget_status()
    team_model.service_status()
    assert calls == ["/status", "/status"]


class _NoDb:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
