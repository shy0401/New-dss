"""팀 변화 모델 연결: 공개 주소 거부, 서비스가 꺼졌을 때의 안내, 칸 좌표 전달과 추정 표시."""
from pathlib import Path
from typing import Any

import pytest


def _client():
    from fastapi.testclient import TestClient

    from app.main import app
    return TestClient(app)


def test_the_public_gateway_never_reaches_the_team_model():
    c = _client()
    public = {"X-Public-Gateway": "1"}
    assert c.get("/api/team-model/status", headers=public).json()["status"] == "restricted"
    r = c.post("/api/team-model/predict", json={"region": "52110", "plans": [{"grid": "cell_959500_1760500", "new": [{"floor_area_m2": 1000}]}]},
               headers=public)
    assert r.status_code == 403 and "공개 시연 주소" in r.json()["detail"]
    assert c.get("/api/team-model/cell", params={"grid": "cell_959500_1760500"}, headers=public).status_code == 403


def test_status_says_the_service_is_off_when_it_does_not_answer(monkeypatch):
    from app import team_model
    monkeypatch.setattr(team_model, "_call", lambda path, body=None, timeout=5.0: (0, None))
    body = _client().get("/api/team-model/status").json()
    assert body["status"] == "off" and "profile team-model" in body["reason"]
    assert body["accuracy"]["test"][1]["band"] == "1천~1만" and body["accuracy"]["test"][1]["median_error"] == 0.27


def test_predict_sends_the_cell_corner_and_marks_the_answer_as_a_scenario(monkeypatch):
    from app import team_model
    sent: dict[str, Any] = {}

    def fake(path, body=None, timeout=5.0):
        sent.update(path=path, body=body)
        return 200, {"dataset": "52110_전주시", "results": [{"change_tco2e": 2500.0, "band": {"q10": 900.0}}], "combined": None}
    monkeypatch.setattr(team_model, "_call", fake)
    monkeypatch.setattr(team_model, "_model_region", lambda db, code, cells: None)   # 팀 표를 못 찾으면 지역 코드 그대로
    r = _client().post("/api/team-model/predict", json={"region": "52110", "plans": [
        {"grid": "cell_959500_1760500", "new": [{"use": "residential", "floor_area_m2": 120000, "dwellings": 1200}], "years_after": 3}]})
    assert r.status_code == 200
    plan = sent["body"]["plans"][0]
    assert sent["path"] == "/predict" and sent["body"]["region"] == "52110" and (plan["x"], plan["y"]) == (959500, 1760500)
    assert plan["new"] == [{"use": "residential", "floor_area_m2": 120000.0, "dwellings": 1200.0}] and plan["removed"] == []
    body = r.json()
    assert body["data_class"] == "SCENARIO" and body["results"][0]["grid"] == "cell_959500_1760500" and "방향만" in body["note"]


@pytest.mark.parametrize("payload,code", [
    ({"region": "52110", "plans": [{"grid": "cell_1_2"}]}, 422),                                               # nothing built or removed
    ({"region": "52110", "plans": [{"grid": "cell_1_2", "new": [{"use": "factory", "floor_area_m2": 10}]}]}, 422),  # unknown use
    ({"region": "52110", "plans": [{"grid": "x", "new": [{"floor_area_m2": 10}]}]}, 422),
])
def test_predict_rejects_plans_the_model_cannot_read(monkeypatch, payload, code):
    from app import team_model
    monkeypatch.setattr(team_model, "_call", lambda *a, **k: pytest.fail("the service must not be asked"))
    assert _client().post("/api/team-model/predict", json=payload).status_code == code


def test_predict_passes_the_reason_when_the_model_is_off_or_still_training(monkeypatch):
    from app import team_model
    plan = {"region": "52110", "plans": [{"grid": "cell_959500_1760500", "new": [{"floor_area_m2": 5000}]}]}
    monkeypatch.setattr(team_model, "_call", lambda *a, **k: (0, None))
    r = _client().post("/api/team-model/predict", json=plan)
    assert r.status_code == 503 and "꺼져" in r.json()["detail"]
    monkeypatch.setattr(team_model, "_call", lambda *a, **k: (503, {"detail": "변화 모델을 학습하는 중입니다(1~3분)", "status": "training"}))
    r = _client().post("/api/team-model/predict", json=plan)
    assert r.status_code == 503 and "학습하는 중" in r.json()["detail"]


def test_area_predict_sends_cell_corners_and_totals_and_names_the_cells_back(monkeypatch):
    from app import team_model
    sent: dict[str, Any] = {}

    def fake(path, body=None, timeout=5.0):
        sent.update(path=path, body=body)
        return 200, {"dataset": "52110_전주시", "results": [{"change_tco2e": 1200.0}],
                     "combined": {"change_tco2e": 1200.0, "band": {"q10": 500.0, "q90": 1900.0}},
                     "area": {"split": "equal", "cells_total": 2, "cells_used": [{"x": 959500, "y": 1760500, "grid_id": "g1"}],
                              "cells_skipped": [{"x": 960000, "y": 1760500, "reason": "쓸 수 있는 해가 없는 칸(결측·결함 표시)"}]}}
    monkeypatch.setattr(team_model, "_call", fake)
    monkeypatch.setattr(team_model, "_model_region", lambda db, code, cells: "52113" if len(cells) == 2 else None)
    r = _client().post("/api/team-model/predict-area", json={
        "region": "52110", "grids": ["cell_959500_1760500", "cell_960000_1760500", "cell_959500_1760500"],
        "new": [{"use": "residential", "floor_area_m2": 200000, "dwellings": 2000}, {"use": "commercial", "floor_area_m2": 30000}],
        "years_after": 7})
    assert r.status_code == 200
    assert sent["path"] == "/predict-area" and sent["body"]["region"] == "52113"  # the team region holding the cells
    assert sent["body"]["cells"] == [{"x": 959500, "y": 1760500}, {"x": 960000, "y": 1760500}]  # duplicates dropped, order kept
    assert sent["body"]["new"][0] == {"use": "residential", "floor_area_m2": 200000.0, "dwellings": 2000.0} and sent["body"]["removed"] == []
    body = r.json()
    assert body["data_class"] == "SCENARIO" and "같게 나눠" in body["note"]
    assert body["results"][0]["grid"] == "cell_959500_1760500"
    assert body["area"]["cells_skipped"][0]["grid"] == "cell_960000_1760500"


@pytest.mark.parametrize("payload", [
    {"region": "52110", "grids": ["cell_959500_1760500"]},                                                  # nothing built or removed
    {"region": "52110", "grids": [f"cell_{959500 + 500 * i}_1760500" for i in range(65)], "new": [{"floor_area_m2": 10}]},  # > 64 cells
    {"region": "52110", "grids": ["x"], "new": [{"floor_area_m2": 10}]},
    {"region": "52110", "grids": ["cell_1_2"], "new": [{"floor_area_m2": 10}] * 5},                            # > 4 use rows
])
def test_area_predict_rejects_what_the_model_cannot_read(monkeypatch, payload):
    from app import team_model
    monkeypatch.setattr(team_model, "_call", lambda *a, **k: pytest.fail("the service must not be asked"))
    assert _client().post("/api/team-model/predict-area", json=payload).status_code == 422


def test_area_predict_is_closed_on_the_public_gateway():
    r = _client().post("/api/team-model/predict-area", json={"region": "52110", "grids": ["cell_959500_1760500"], "new": [{"floor_area_m2": 1000}]},
                       headers={"X-Public-Gateway": "1"})
    assert r.status_code == 403


# The api image holds only backend/, so inside the Compose container deploy/ is not there.
# GitHub CI and a pytest run from the repo checkout (docs/TEAM_SETUP.md 4절) do run it.
TEAM_SERVER = Path(__file__).resolve().parents[2] / "deploy" / "team-model" / "server.py"


@pytest.mark.skipif(not TEAM_SERVER.exists(),
                    reason="deploy/team-model/server.py가 없음(api 컨테이너에는 backend/만 들어 있음). 저장소 폴더에서 돌리면 확인됨")
def test_service_splits_a_development_equally_over_its_cells():
    import importlib.util
    spec = importlib.util.spec_from_file_location("team_server", TEAM_SERVER)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    got = server.split_equal([{"use": "residential", "floor_area_m2": 90000, "dwellings": 900}, {"use": "office", "floor_area_m2": 30000}], 3)
    assert got == [{"use": "residential", "floor_area_m2": 30000.0, "dwellings": 300.0}, {"use": "office", "floor_area_m2": 10000.0}]
    assert server.MAX_PLANS == 64
    # every cell of the development starts from the same year: the latest year at least half of the cells can use
    assert server.common_year([{2016, 2021}, {2021}, {2014, 2021}, {2024}]) == 2021
    assert server.common_year([{2018, 2024}, {2018, 2024}, {2018}, {2018}]) == 2024
    assert server.common_year([{2016}, {2021}]) == 2021
    assert server.common_year([{2014}, {2016}, {2018}]) == 2018  # no year with half: the most cells, the later on a tie
    assert server.common_year([set(), set()]) is None
    assert server.nearest_year({2014, 2018, 2021}, 2019) == 2018 and server.nearest_year({2017, 2021}, 2019) == 2017


def test_cell_predict_asks_the_team_table_of_the_gu_like_the_area_predict(monkeypatch):
    """2026-11-23: 수원(41110)처럼 팀 데이터셋이 구 단위 표인 시는 칸이 든 구 표(예: 41117)로 묻는다(전에는 시 코드로 물어 404)."""
    from app import team_model
    sent: dict[str, Any] = {}

    def fake(path, body=None, timeout=5.0):
        sent.update(body=body)
        return 200, {"results": [{"change_tco2e": 10.0}], "combined": None}
    monkeypatch.setattr(team_model, "_call", fake)
    monkeypatch.setattr(team_model, "_model_region", lambda db, code, cells: "41117" if code == "41110" and len(cells) == 1 else None)
    r = _client().post("/api/team-model/predict", json={"region": "41110", "plans": [{"grid": "cell_961000_1916500", "new": [{"floor_area_m2": 1000}]}]})
    assert r.status_code == 200 and sent["body"]["region"] == "41117"
    def broken(db, code, cells):
        raise OSError("팀 격자 자료 없음")
    monkeypatch.setattr(team_model, "_model_region", broken)
    assert _client().post("/api/team-model/predict", json={"region": "41110", "plans": [{"grid": "cell_961000_1916500", "new": [{"floor_area_m2": 1000}]}]}).status_code == 200
    assert sent["body"]["region"] == "41110"


def test_area_predict_says_why_before_asking_when_the_region_has_no_team_table(monkeypatch):
    """U2-0(2026-11-23): 팀 표가 없는 지역 · 같은 시 다른 구 표만 있는 구역은 서비스에 묻기 전에 까닭을 담아 404."""
    from app import team_grid, team_model
    monkeypatch.setattr(team_model, "_call", lambda *a, **k: pytest.fail("the service must not be asked"))
    monkeypatch.setattr(team_model, "_model_region", lambda db, code, cells: None)
    body = {"region": "41130", "grids": ["cell_961000_1916500"], "new": [{"floor_area_m2": 1000}]}
    monkeypatch.setattr(team_grid, "region_datasets", lambda db, code: [])
    r = _client().post("/api/team-model/predict-area", json=body)
    assert r.status_code == 404 and "준비 중" in r.json()["detail"]
    monkeypatch.setattr(team_grid, "region_datasets", lambda db, code: ["41131_경기도_성남시_수정구"])
    r = _client().post("/api/team-model/predict-area", json=body)
    assert r.status_code == 404 and "다른 구 표만" in r.json()["detail"]


def test_area_predict_keeps_the_same_answer_a_short_while_per_trained_model(monkeypatch):
    """U3 S4 (2026-11-23): the screen and the report of one plan ask once; a retrained model or another plan asks again."""
    from app import team_model
    calls: list[str] = []
    ready = {"at": "2026-11-22T18:49:44+0000"}

    def fake(path, body=None, timeout=5.0):
        calls.append(path)
        if path == "/status":
            return 200, {"status": "ready", "ready_at": ready["at"]}
        return 200, {"dataset": "52110_전주시", "results": [{"change_tco2e": 1200.0}], "combined": {"change_tco2e": 1200.0},
                     "area": {"cells_used": [{"x": 959500, "y": 1760500}], "cells_skipped": []}}
    monkeypatch.setattr(team_model, "_call", fake)
    monkeypatch.setattr(team_model, "_model_region", lambda db, code, cells: "52113")
    monkeypatch.setattr(team_model, "_PREDICT_CACHE", {})
    plan = {"region": "52110", "grids": ["cell_959500_1760500"], "new": [{"use": "residential", "floor_area_m2": 30000}]}
    first = _client().post("/api/team-model/predict-area", json=plan).json()
    first["combined"]["change_tco2e"] = -1   # a caller changing its copy does not change the kept answer
    second = _client().post("/api/team-model/predict-area", json=plan).json()
    assert calls.count("/predict-area") == 1 and second["cached"] is True and second["combined"]["change_tco2e"] == 1200.0
    assert second["results"][0]["grid"] == "cell_959500_1760500"
    _client().post("/api/team-model/predict-area", json=dict(plan, years_after=3))   # another plan
    assert calls.count("/predict-area") == 2
    ready["at"] = "2026-11-23T09:00:00+0000"   # the model was trained again
    third = _client().post("/api/team-model/predict-area", json=plan).json()
    assert calls.count("/predict-area") == 3 and "cached" not in third
    ready["at"] = None   # no training time (not ready, or an old service): never kept
    _client().post("/api/team-model/predict-area", json=plan)
    _client().post("/api/team-model/predict-area", json=plan)
    assert calls.count("/predict-area") == 5


@pytest.mark.skipif(not TEAM_SERVER.exists(), reason="deploy/team-model/server.py가 없음(api 컨테이너에는 backend/만 들어 있음)")
def test_saved_model_is_reused_only_while_every_input_is_the_same(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("team_server_cache", TEAM_SERVER)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    code = tmp_path / "code"
    for rel in ("src/urban_carbon/m.py", "config/modeling.yaml", f"data/processed/{server.TRAIN}/training.csv"):
        (code / rel).parent.mkdir(parents=True, exist_ok=True)
        (code / rel).write_text("a", encoding="utf-8")
    versions = {"pandas": "3.1.1"}
    key = server.model_cache_key(code, versions)
    assert server.model_cache_key(code, versions) == key
    assert server.model_cache_key(code, {"pandas": "3.2.0"}) != key          # another library version
    (code / "config/modeling.yaml").write_text("b", encoding="utf-8")
    assert server.model_cache_key(code, versions) != key                      # team config changed
    (code / "config/modeling.yaml").write_text("a", encoding="utf-8")
    monkeypatch.setenv("TEAM_REGION_DROP", "team")
    assert server.model_cache_key(code, versions) != key                      # a TEAM_* setting changed
    monkeypatch.delenv("TEAM_REGION_DROP")
    (code / f"data/processed/{server.TRAIN}/training.csv").write_text("ab", encoding="utf-8")
    assert server.model_cache_key(code, versions) != key                      # training table changed (size)
    # save → load round trip; another key or a broken file is not loaded
    monkeypatch.setattr(server, "CACHE_DIR", tmp_path / "cache")
    server.STATE["model_cache"] = {}
    server.save_model("k1", {"key": "k1", "trained": {"x": 1}, "tables": {}, "train_seconds": 1.0})
    assert server.STATE["model_cache"]["state"] == "saved"
    assert server.load_model("k1")["trained"] == {"x": 1}
    assert server.load_model("k2") is None
    server.save_model("k2", {"key": "k2", "trained": {"x": 2}, "tables": {}, "train_seconds": 1.0})
    assert sorted(p.name for p in (tmp_path / "cache").glob("model_*.pkl")) == ["model_k2.pkl"]  # only the current one kept
    (tmp_path / "cache" / "model_k2.pkl").write_bytes(b"broken")
    assert server.load_model("k2") is None and server.STATE["model_cache"]["state"] == "load_error"


@pytest.mark.skipif(not TEAM_SERVER.exists(), reason="deploy/team-model/server.py가 없음(api 컨테이너에는 backend/만 들어 있음)")
def test_service_predicts_the_rows_of_all_cells_together_with_the_same_answers(monkeypatch):
    """2026-12-03 (finals speed): the model rows of every cell go through each model once, and every answer is the number
    the cells get one by one; an input sklearn would not read as plain numbers runs the cells one by one."""
    import importlib.util
    from types import SimpleNamespace

    numpy = pytest.importorskip("numpy")
    pandas = pytest.importorskip("pandas")
    spec = importlib.util.spec_from_file_location("team_server", TEAM_SERVER)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    columns = pandas.Index(["floor_before", "floor_delta", "gas_delta"])

    class Tree:  # stands in for a fitted HistGradientBoostingRegressor: every row answered on its own
        def __init__(self, w):
            self.w, self.calls = numpy.array(w), 0

        def predict(self, frame):
            self.calls += 1
            x = frame.to_numpy(dtype=float)
            return x @ self.w + numpy.sin(x).sum(axis=1) / 3

    fitted = SimpleNamespace(columns=columns, total=[Tree([1, 2, 3]), Tree([1.5, 2, 2.5])],
                             sources={"elec": [Tree([0.5, 1, 0])], "gas": [Tree([0, 1, 2.5])]})

    def predict_one(ctx, path, settings, change):  # like the team's: the pair input, then the attribution variants
        row = pandas.DataFrame([path], columns=columns)
        if settings == "object":
            row = row.astype({"gas_delta": object})
        variants = [row, row.assign(floor_delta=0.0, gas_delta=0.0), row.assign(gas_delta=0.0), row.assign(floor_delta=0.0)]
        total = [float(numpy.mean([m.predict(v) for m in ctx.fitted.total], axis=0)[0]) for v in variants]
        sources = {k: float(numpy.mean([m.predict(row) for m in ms], axis=0)[0]) for k, ms in ctx.fitted.sources.items()}
        return total, sources

    P, ctx = SimpleNamespace(_predict_one=predict_one), SimpleNamespace(fitted=fitted)
    paths = [[1200.5, 300.25, -0.1], [0.0, 9000.0, 0.0], [1200.5, 300.25, -0.1], [55.5, 0.0, 7.0]]  # one row asked twice
    models = server._change_models(fitted)
    monkeypatch.setattr(server, "BATCH_PREDICT", False)
    one_by_one = server.predict_paths(P, ctx, paths, None, None)
    calls = [m.calls for m in models]
    monkeypatch.setattr(server, "BATCH_PREDICT", True)
    together = server.predict_paths(P, ctx, paths, None, None)
    assert together == one_by_one
    assert [m.calls - c for m, c in zip(models, calls)] == [2, 2, 2, 2]  # the table once, the probe row once
    assert all("predict" not in vars(m) for m in models)  # the models' own predict is back
    calls = [m.calls for m in models]
    assert server.predict_paths(P, ctx, paths, "object", None) == one_by_one  # not plain numbers → one by one
    assert [m.calls - c for m, c in zip(models, calls)] == [16, 16, 4, 4]
    assert server.predict_paths(P, ctx, paths[:1], None, None) == one_by_one[:1]  # one cell: nothing to batch

    def divide_by_total(ctx, path, settings, change):  # a cell step that fails on the 0 answers of the collecting pass
        total, sources = predict_one(ctx, path, settings, change)
        return total, {k: v / total[0] for k, v in sources.items()}
    P2 = SimpleNamespace(_predict_one=divide_by_total)
    monkeypatch.setattr(server, "BATCH_PREDICT", False)
    plain = server.predict_paths(P2, ctx, paths, None, None)
    monkeypatch.setattr(server, "BATCH_PREDICT", True)
    assert server.predict_paths(P2, ctx, paths, None, None) == plain  # accuracy re-check 12-03: falls back, same answers
    assert all("predict" not in vars(m) for m in models)


TEAM_DATASET_DOC = Path(__file__).resolve().parents[2] / "docs" / "TEAM_DATASET.md"


@pytest.mark.skipif(not TEAM_DATASET_DOC.exists(), reason="docs/가 없음(api 컨테이너에는 backend/만 들어 있음)")
def test_accuracy_shown_with_predictions_is_the_one_in_the_dataset_document():
    """2026-12-03 M4: the development rows the plan bundle shows (team_model.ACCURACY) are the numbers of
    docs/TEAM_DATASET.md 7.3 — a changed document (or code) fails here instead of drifting apart."""
    import re

    from app.team_model import ACCURACY

    text = TEAM_DATASET_DOC.read_text(encoding="utf-8")
    rows = {r["band"]: r for r in ACCURACY["development"]["rows"]}
    for doc_band, band in (("지역 빼기 교차검증(42개 지역)", "지역 빼기 교차검증(42개 지역)"), ("시험 10개 지역", "학습에 없던 10개 지역")):
        m = re.search(rf"^\| {re.escape(doc_band)} \| (\d+) \| ([\d.]+) \| (\d+)% \| ([\d.]+) \|", text, re.M)
        assert m, doc_band
        cases, error, within, ratio = int(m[1]), float(m[2]), int(m[3]) / 100, float(m[4])
        row = rows[band]
        assert (row["cases"], row["median_error"], row["within_50pct"], row["sum_ratio"]) == (cases, round(error, 2), within, ratio)


def test_status_is_asked_once_within_one_change_model_request_and_fresh_for_the_next(monkeypatch):
    """2026-12-03 (accuracy-safe S5): the checks and the prediction of one request share one /status answer; a new
    request asks again, so a model that just became ready is seen at once (no time-based memo)."""
    from app import team_model
    calls = []
    answers = iter([{"status": "training"}, {"status": "ready", "ready_at": "t1"}, {"status": "ready", "ready_at": "t1"}])
    monkeypatch.setattr(team_model, "_call", lambda path, *a, **k: calls.append(path) or (200, next(answers)))
    with team_model.one_status():
        first = team_model.service_status()
        first["status"] = "changed by a caller"
        assert team_model.service_status()["status"] == "training" and calls == ["/status"]
    assert team_model.service_status()["status"] == "ready" and calls == ["/status", "/status"]  # next request: fresh
    assert team_model.service_status()["status"] == "ready" and len(calls) == 3  # outside one request: never kept
