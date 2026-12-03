"""보고서 시간 한도(2026-12-03 S5): 요약 문장만 남은 시간에 맞추고(모자라면 같은 숫자의 근거 문장 서식), 숫자를 내는 팀 변화 모델은 늘 제 한도를 다 쓴다(같은 날 정확도 재점검)."""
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


def test_team_model_keeps_its_full_limit_inside_a_report_budget(monkeypatch):
    # accuracy re-check (2026-12-03): the budget never shortens or skips the call that produces the change numbers
    seen = []

    def call(path, *a, **k):
        if path == "/status":
            return 200, {"status": "ready", "ready_at": "x"}
        seen.append(k.get("timeout"))
        return team_model.TIMEOUT, None
    monkeypatch.setattr(team_model, "_call", call)
    monkeypatch.setattr(budget, "remaining", lambda cap: 0.5)

    class Req:
        headers: dict = {}
    body = team_model.AreaPredictIn(region="52110", grids=["cell_968500_1762000"], new=[{"use": "residential", "floor_area_m2": 1000}])
    monkeypatch.setattr(team_model, "_model_region", lambda db, code, cells: "52110")
    monkeypatch.setattr(team_model, "Session", _NoDb)
    with budget.time_budget(1):
        with pytest.raises(HTTPException) as err:
            team_model.predict_area(body, Req())
    assert seen == [team_model.PREDICT_TIMEOUT_S] and err.value.status_code == 504


class _NoDb:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
