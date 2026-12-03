"""Area reports (past vs present, before/after development, reduction effort).

Numbers come only from the calculation engine (``area.analyze``). The local model may
write the summary in its own words, but every number, year and direction word it uses is
checked against the engine's facts by ``verify_narrative``. Any mismatch replaces the
model's text with the verified template, so a published report never carries a number
the engine did not produce.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import Field

from .area import AnalyzeInput, analyze, benchmark, benchmark_position, only_in
from .db import Session
from .models import now
from .reporting import DecisionReport, local_config, narrative_model
from .team_model import Item

router = APIRouter(prefix="/api/area-reports", tags=["area-reports"])

NUMBER = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
FORBIDDEN = ("넷제로 달성", "탄소중립 달성", "법적으로 적합", "인허가 가능", "허가 가능", "확실히", "보장합니다")


def _variants(value: float | int) -> set[str]:
    """Display forms a correct sentence may use for one engine number."""
    out: set[str] = set()
    v = float(value)
    for digits in (0, 1, 2, 3):
        rounded = round(v, digits)
        text = f"{rounded:.{digits}f}"
        out.add(text)
        out.add(f"{abs(rounded):.{digits}f}")
        if digits == 0:
            out.add(str(int(round(v))))
            out.add(str(abs(int(round(v)))))
    # thousands / 만 units commonly used in Korean prose
    if abs(v) >= 1000:
        out.add(f"{v / 1000:.1f}")
    if abs(v) >= 10000:
        out.add(f"{v / 10000:.1f}")
        out.add(f"{v / 10000:.0f}")
    if abs(v) >= 1_000_000:
        out.add(f"{v / 1_000_000:.1f}")
    return {t.rstrip("0").rstrip(".") if "." in t else t for t in out} | out


def allowed_numbers(facts: list[dict[str, Any]]) -> set[str]:
    allowed: set[str] = set()
    for fact in facts:
        for n in fact.get("numbers", []):
            allowed |= _variants(n)
        for token in NUMBER.findall(fact["text"]):
            allowed.add(token.replace(",", "").lstrip("+"))
    return allowed


EFFORT_FACTS = ("effort_target", "effort_new", "effort_all", "effort_met", "effort_offset")


def _signatures(facts: Any) -> set[float]:
    """Distinctive numbers of the facts: not years and not small round shares that any sentence may repeat."""
    out: set[float] = set()
    for fact in facts:
        for n in fact.get("numbers", []):
            v = float(n)
            if (v.is_integer() and 1900 <= v <= 2100) or abs(v) < 100:
                continue
            out.add(v)
    return out


def _mentions_any(text: str, values: set[float]) -> bool:
    tokens = {t.replace(",", "").lstrip("+-") for t in NUMBER.findall(text)}
    tokens |= {t.rstrip("0").rstrip(".") for t in tokens if "." in t}
    return any(_variants(v) & tokens for v in values)


def verify_narrative(text: str, facts: list[dict[str, Any]]) -> list[str]:
    """Return violations; an empty list means every number and claim is backed by a fact."""
    problems: list[str] = []
    if not text or not text.strip():
        return ["빈 문장"]
    allowed = allowed_numbers(facts)
    for token in NUMBER.findall(text):
        clean = token.replace(",", "").lstrip("+")
        variants = {clean, clean.lstrip("-")}
        if "." in clean:
            variants.add(clean.rstrip("0").rstrip("."))
        if not variants & allowed:
            problems.append(f"근거에 없는 숫자: {token}")
    for phrase in FORBIDDEN:
        if phrase in text:
            problems.append(f"허용하지 않는 단정 표현: {phrase}")
    # A reduction amount means nothing without what it is measured against: when the engine states the basis
    # (all metered buildings, or an estimated baseline), a summary that quotes the effort must also quote the basis.
    basis = next((f for f in facts if f["id"] == "effort_basis"), None)
    if basis and _mentions_any(text, _signatures(f for f in facts if f["id"] in EFFORT_FACTS)) and not _mentions_any(text, _signatures([basis])):
        problems.append("감축 기준 설명 없이 감축량 서술")
    # Direction words must agree with the sign of every change they describe ('change' predates signed_pct).
    for fact in facts:
        pct = fact.get("signed_pct")
        if pct is None and fact["id"] == "change" and fact.get("numbers"):
            pct = fact["numbers"][0]
        if not pct:
            continue
        variants = _variants(pct)
        for sentence in re.split(r"(?<=[.!?다])\s+", text):
            # also the numbers written with thousands commas ("1,500.4"): the plain substring test missed every value ≥ 1,000
            # (U3 S2, 2026-11-23: the change model value sentence). Only adds detections.
            tokens = {t.replace(",", "").lstrip("+-") for t in NUMBER.findall(sentence)}
            if any(v in sentence for v in variants) or tokens & variants:
                if pct > 0 and "감소" in sentence and "증가를 감소로 서술" not in problems:
                    problems.append("증가를 감소로 서술")
                if pct < 0 and "증가" in sentence and "감소를 증가로 서술" not in problems:
                    problems.append("감소를 증가로 서술")
    return problems


AREA_SYSTEM = ("한국어 도시계획 검토 보고서의 요약 문단을 쓴다. 아래 근거 문장 밖의 숫자·연도·사실을 만들지 않는다. "
               "숫자는 근거에 적힌 값 그대로 쓴다. 법적 판단이나 넷제로 달성은 단정하지 않는다. 4~7문장. summary 필드만 출력한다.")
SUMMARY_SCHEMA = {"type": "object", "properties": {"summary": {"type": "string", "maxLength": 1200}}, "required": ["summary"], "additionalProperties": False}
# Output token budget. Qwen splits every digit into its own token, so a number-heavy Korean summary can approach one token
# per character; the training targets run up to llm_dataset.MAX_SUMMARY (1,100) characters. With 600 the JSON was cut
# mid-string for the longer summaries (2026-10-05: 23 of 40 held-out answers of the retrained model).
NARRATIVE_MAX_TOKENS = 1280
# The retrained writer answers in 30~90 s on the PC's CPU Ollama (longer summaries); loading the model adds ~30 s.
# The nginx proxies in front of the API wait 240 s (frontend/nginx.conf, deploy/gateway.conf), so this must stay below that
# minus the area analysis itself. Keeping the model loaded for 10 minutes avoids the reload between consecutive reports.
NARRATIVE_TIMEOUT_S = 180
NARRATIVE_KEEP_ALIVE = "10m"
# One report's time budget (2026-12-03 S5, budget.py): the team change model (up to 230 s) and the narrative (up to 180 s)
# used to run one after the other past the 240 s nginx cut. Only the narrative gives way: it waits what is left, and with
# less than NARRATIVE_MIN_S left it is not asked and the report keeps the engine sentences (TEMPLATE_FALLBACK, the same
# verified numbers, the reason shown). The change model always keeps its own full limit (accuracy re-check, same day).
REPORT_BUDGET_S = 200.0
NARRATIVE_MIN_S = 20.0
NO_TIME_FOR_NARRATIVE = "보고서 시간 한도({sec:.0f}초) 안에 요약 문장을 만들 시간이 남지 않아 검증된 서식으로 작성했습니다."


# Facts the summary is written from. The long context sentences (SGIS 1km grid totals, the 2020 provider gap,
# comparison-gap notes, the rules line) stay in the report body but are not sent to the model: they made the
# prompt longer than the 2,048-token training window and no summary sentence is built from them.
# The checker still sees every fact, so a number from those sentences is not flagged as invented.
NARRATIVE_FACTS = frozenset({
    "scope", "coverage", "development", "register", "building_energy", "building_energy_trend",
    "latest_energy", "latest_carbon", "latest_intensity", "event", "before_after", "change", "new_share",
    "estimated_change", "effort_fallback", "effort_basis", "effort_target", "effort_met", "effort_new", "effort_all", "effort_offset",
    # v4 (2026-10-27): the 2015~2019 back-cast (DATA_STANDARD 4.1) and the ZEB reference (5.14); the other estimate_*/bench_*
    # sentences stay in the report body only (prompt length)
    "estimate_buildings_backcast", "bench_zeb",
})


def facts_prompt(facts: list[dict[str, Any]]) -> str:
    """The exact user message the model sees (shared by the app, the training set and the evaluation)."""
    return json.dumps([{"id": f["id"], "text": f["text"]} for f in facts if f["id"] in NARRATIVE_FACTS], ensure_ascii=False)


def local_narrative(facts: list[dict[str, Any]], model: str | None = None) -> str:
    from .budget import remaining
    base, _ = local_config()
    with httpx.Client(timeout=remaining(NARRATIVE_TIMEOUT_S), trust_env=False) as client:
        response = client.post(base + "/api/generate", json={
            "model": model or narrative_model(), "stream": False, "format": SUMMARY_SCHEMA, "system": AREA_SYSTEM, "prompt": facts_prompt(facts),
            "options": {"temperature": 0, "seed": 42, "num_predict": NARRATIVE_MAX_TOKENS, "num_ctx": 4096}, "keep_alive": NARRATIVE_KEEP_ALIVE})
        response.raise_for_status()
        body = response.json()
        if not body.get("done"):
            raise ValueError("Incomplete generation")
        return str(json.loads(body["response"])["summary"])


def summarize_area(facts: list[dict[str, Any]], use_local: bool) -> dict[str, Any]:
    template = {"mode": "TEMPLATE", "model": None, "paragraphs": [f["text"] for f in facts],
                "validation": "계산 엔진 근거 문장 사용", "violations": []}
    if not use_local:
        return template
    from .budget import remaining
    if remaining(NARRATIVE_TIMEOUT_S) < NARRATIVE_MIN_S:
        return dict(template, mode="TEMPLATE_FALLBACK", reason=NO_TIME_FOR_NARRATIVE.format(sec=REPORT_BUDGET_S))
    try:
        text = local_narrative(facts)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return dict(template, mode="TEMPLATE_FALLBACK", reason="로컬 모델에 연결할 수 없어 검증된 서식으로 작성했습니다.")
    problems = verify_narrative(text, facts)
    if problems:
        return dict(template, mode="TEMPLATE_FALLBACK", reason="로컬 모델 문장이 근거와 달라 검증된 서식으로 바꿨습니다.", violations=problems, rejected=text)
    return {"mode": "LOCAL_SLM_NARRATIVE", "model": narrative_model(), "paragraphs": [text],
            "validation": "모든 숫자·방향 표현이 계산 엔진 근거와 일치", "violations": [],
            "evidence": [f["text"] for f in facts]}


class AreaReportInput(AnalyzeInput):
    use_local_model: bool = False
    title: str | None = Field(default=None, max_length=80)
    # U3 S2 (2026-11-23): the per-use plan of the bundle (/api/plans/evaluate). With use lines the report adds the team change
    # model section; without them the report is as before (the use is never guessed).
    uses_new: list[Item] = Field(default_factory=list, max_length=4)
    uses_removed: list[Item] = Field(default_factory=list, max_length=4)
    years_after: int | None = Field(default=None, ge=1, le=10)
    include_change_model: bool = True


SECTION3_FACTS = ("development", "register", "event", "before_after", "change", "new_share", "estimated_change")
CHANGE_LIMIT = "변화 모델 예측과 범위가 다른 값입니다(전력만, 가스 · 지역난방 열과 계획 밖 변화 제외)"


def _word(change: float) -> str:
    return "늘어나는" if change > 0 else "줄어드는" if change < 0 else "변하지 않는"


def change_model_facts(block: dict[str, Any], effort: dict[str, Any] | None, plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Engine sentences of the change model section (U3 design 5.2). Every number is in ``numbers``. Below 1,000 tCO2e only
    the direction (DATA_STANDARD 5.8): no value and no band in any sentence. No prediction → the reason and the intensity-based
    increase (② ``plan_added``), which is a different scope and is never added to the model value."""
    facts = [{"id": "change_model_scope", "numbers": [],
              "text": "변화 예측은 팀 변화 모델의 추정(시나리오)이고 탄소공간지도 건물 배출(전기 · 가스 · 지역난방, 칸 안 모든 건물)의 변화입니다. "
                      "위의 원단위 계산(전력만)과 범위가 달라 더하거나 평균하지 않습니다."}]
    if block.get("status") != "OK":
        reason = str(block.get("reason") or "변화 모델 예측을 내지 못했습니다").rstrip(". ")
        added = next((t for t in (effort or {}).get("targets") or [] if t.get("key") == "plan_added"), None)
        net = (added or {}).get("net_added_kgco2eq")
        if net is not None and net > 0:
            year = (effort or {}).get("baseline_year")
            facts.append({"id": "change_model_missing", "numbers": [round(net), year],
                          "text": f"{reason}. 대신 같은 계획을 원단위로 계산한 전력 운영탄소 증가는 연간 {net:,.0f} kgCO2eq입니다({year}년 원단위 · 계수, 계산값). {CHANGE_LIMIT}."})
        else:
            facts.append({"id": "change_model_missing", "numbers": [], "text": f"{reason}."})
        return facts
    used, total, state = block.get("cells_used"), block.get("cells_total"), block.get("state_year")
    after = block.get("after_year")
    n = after - state if after is not None and state is not None else None
    when = f"{state}년 상태에서 {n}년 뒤({after}년)" if n is not None else f"{state}년 상태에서"
    when_numbers = [state, n, after] if n is not None else [state]
    change_raw = block.get("change_tco2e")
    direction = block.get("direction") if block.get("direction") is not None else (0 if change_raw is None else (change_raw > 0) - (change_raw < 0))
    if block.get("reading") == "direction":
        facts.append({"id": "change_model_direction", "numbers": [used, total, *when_numbers, 1000],
                      "text": f"팀 변화 모델은 이 계획을 구역의 500m 칸 {used}개(전체 {total}개)에 같게 나눠 넣으면 {when} 건물 배출이 {_word(direction)} 방향으로 추정합니다. "
                              f"변화가 1,000 tCO2e보다 작아 값과 구간은 적지 않고 방향만 읽습니다({block.get('small_text')})."})
    else:
        change = float(block["change_tco2e"])
        q10, q90 = block.get("band_q10_tco2e"), block.get("band_q90_tco2e")
        model = block.get("model") or {}
        new_m2, removed_m2 = plan.get("added_floor_area_m2") or 0, plan.get("removed_floor_area_m2") or 0
        band = f"80% 구간 {q10:,.1f} ~ {q90:,.1f} tCO2e, 개발 단위 교차검증 잔차" if q10 is not None and q90 is not None else "80% 구간 없음"
        facts.append({"id": "change_model_value", "signed_pct": change,
                      "numbers": [round(new_m2), round(removed_m2), used, total, *when_numbers, round(abs(change), 1), round(change, 1),
                                  *([round(q10, 1), round(q90, 1)] if q10 is not None and q90 is not None else [])],
                      "text": f"팀 변화 모델({model.get('name')}, 학습 합본 {model.get('train')})은 이 계획(신축 {new_m2:,.0f} m² · 철거 {removed_m2:,.0f} m²)을 "
                              f"구역의 500m 칸 {used}개(전체 {total}개)에 같게 나눠 넣으면, {when} 건물 배출이 연간 {abs(change):,.1f} tCO2e {_word(change)} 것으로 추정합니다({band})."})
        row = block.get("accuracy_row")
        if row:
            facts.append({"id": "change_model_accuracy", "numbers": [row["median_error"], round(row["within_50pct"] * 100), row["sum_ratio"], row["cases"]],
                          "text": f"이 크기({row['band']}) 개발의 교차검증 성능은 오차 중앙값 {row['median_error']}, ±50% 안 {row['within_50pct'] * 100:.0f}%, "
                                  f"합계 비 {row['sum_ratio']}({row['cases']}개 개발)입니다. {block.get('requirement_text') or ''}".rstrip()})
    empty = sum(1 for c in block.get("cells") or [] if c.get("start") == "empty")
    skipped = block.get("cells_skipped") or 0
    if skipped or empty:
        cut = f"{skipped}개는 기준 해 자료가 없거나 결함 표시라 뺐" if skipped else ""
        land = f"{empty}개는 건물이 없는 빈 땅으로 보고 시작했습니다(추정)" if empty else ""
        said = f"{cut}고, {land}" if cut and land else f"{cut}습니다" if cut else land
        facts.append({"id": "change_model_cells", "numbers": [total, *([skipped] if skipped else []), *([empty] if empty else []), used],
                      "text": f"칸 {total}개 중 {said}. 연면적은 쓴 칸 {used}개에 같게 나눴습니다."})
    return facts


def stored_change_block(block: dict[str, Any]) -> dict[str, Any]:
    """The block as the report keeps it: below 1,000 tCO2e the value and band are not stored, only the direction (5.8)."""
    out = dict(block)
    change = out.get("change_tco2e")
    if out.get("status") == "OK" and change is not None:
        out["direction"] = 1 if change > 0 else -1 if change < 0 else 0
        if out.get("reading") == "direction":
            out.update(change_tco2e=None, sources_tco2e=None, emission_before_tco2e=None, **{f"band_{q}_tco2e": None for q in ("q10", "q25", "q75", "q90")})
    return out


def _insert_change_facts(facts: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """After the development-history sentences (section 3), else before the effort sentences, else before the rules line."""
    after = [i for i, f in enumerate(facts) if f["id"] in SECTION3_FACTS or f["id"].startswith("gap_")]
    at = after[-1] + 1 if after else next((i for i, f in enumerate(facts) if f["id"].startswith("effort") or f["id"] == "rules"), len(facts))
    return facts[:at] + new + facts[at:]


def _snapshot(request: AreaReportInput, public: bool = False, http: Request | None = None) -> dict[str, Any]:
    from .plan_bundle import change_model_block, normalize_plan
    plan = normalize_plan(request)  # per-use lines are the floor area; two different areas → ValueError (422), as in the bundle
    with Session() as db:
        result = analyze(db, request.area.model_dump(), request.from_year, request.to_year, request.event_year, request.window,
                         plan or None, request.target_pct, request.pv_yield_kwh_per_kw, region=request.region,
                         effort_basis=request.effort_basis, measures=request.measures.model_dump() if request.measures else None, public=public)
    history = result["history"]
    facts = list(result["facts"])
    change_block = None
    # asked only with use lines, and never on the public gateway (U3 Q7: the model is closed there, its section is not shown)
    if request.include_change_model and (request.uses_new or request.uses_removed) and not public:
        added = next((t for t in (result.get("effort") or {}).get("targets") or [] if t.get("key") == "plan_added"), None)
        change_block = change_model_block(request, list((history.get("area") or {}).get("grid_ids") or []),
                                          (result.get("region") or {}).get("code") or request.region, http, (added or {}).get("text"))
        facts = _insert_change_facts(facts, change_model_facts(change_block, result.get("effort"), plan))
        change_block = stored_change_block(change_block)
    bench = None
    e = result["effort"] or {}
    if e.get("available") and e.get("baseline_mode") == "OBSERVED":
        try:
            with Session() as db:
                table = benchmark(db, list(range(request.from_year, request.to_year + 1)), request.region, e["basis"])
            position = benchmark_position(table, e.get("baseline_year"), e.get("intensity_kwh_per_m2"))
            if position:
                bench = {k: table[k] for k in ("basis", "basis_label", "reference_year", "count", "median", "quintiles", "min", "max", "note")} | {"position": position}
                region_name = (result.get("region") or {}).get("short_name") or "같은 시·군·구"
                facts.insert(next((i for i, f in enumerate(facts) if f["id"] == "rules"), len(facts)), {
                    "id": "benchmark",
                    "text": f"{region_name} 행정동 {position['count']}곳의 {table['reference_year']}년 {table['basis_label']} 관측 전력 원단위(중앙값 {table['median']:,.2f} kWh/m²·년)와 비교하면 "
                            f"이 구역({e['intensity_kwh_per_m2']:,.2f})은 낮은 쪽부터 {position['rank']}번째입니다"
                            + (f"(5분위 중 {position['quintile']}분위)" if position.get("quintile") else "") + ". 건물 구성이 달라 등급이 아니라 위치입니다.",
                    "numbers": [position["count"], table["reference_year"], table["median"], round(e["intensity_kwh_per_m2"], 2), position["rank"],
                                *([position["quintile"]] if position.get("quintile") else [])]})
        except Exception as exc:  # noqa: BLE001 - the comparison is context; the report stands without it
            print("행정동 비교 생략:", type(exc).__name__, exc)
    history_public = {k: v for k, v in history.items() if k != "area"}
    area = {k: v for k, v in history["area"].items() if k != "geometry"}
    snapshot = {
        "kind": "AREA", "version": 1, "title": request.title or f"{history['area']['label']} 개발 영향·감축 검토",
        "created_at": now().isoformat(), "request": request.model_dump(exclude={"use_local_model"}),
        "area": area, "geometry": history["area"].get("geometry"), "history": history_public,
        "before_after": result["before_after"], "effort": result["effort"], "facts": facts, "region": result.get("region"), "benchmark": bench,
        **({"change_model": change_block} if change_block is not None else {}),
        # kept for the shared report list
        "year": request.to_year, "grid_id": None,
    }
    snapshot["evidence_hash"] = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    return snapshot


def public_view(snapshot: dict[str, Any]) -> dict[str, Any]:
    """A stored report as the public demo gateway may show it: without the provider's 100m data (선도소프트, 이용 조건 확인 전)
    and without the team change model section (its training table holds NGII values; U3 Q7)."""
    if "change_model" in snapshot or any(str(f.get("id", "")).startswith("change_model") for f in snapshot.get("facts") or []):
        snapshot = dict(snapshot, facts=[f for f in snapshot.get("facts") or [] if not str(f.get("id", "")).startswith("change_model")])
        snapshot.pop("change_model", None)
        if (snapshot.get("summary") or {}).get("mode") != "LOCAL_SLM_NARRATIVE" and snapshot.get("summary"):
            snapshot["summary"] = dict(snapshot["summary"], paragraphs=[f["text"] for f in snapshot["facts"]])
    if not (snapshot.get("history") or {}).get("kcsm") and not any(str(f.get("id", "")).startswith("kcsm") for f in snapshot.get("facts") or []) \
            and (snapshot.get("effort") or {}).get("basis") != "kcsm":
        return snapshot
    from .kcsm100 import RESTRICTED_TEXT
    out = dict(snapshot)
    out["history"] = {k: v for k, v in (snapshot.get("history") or {}).items() if k != "kcsm"}
    out["facts"] = [f for f in snapshot.get("facts") or [] if not str(f.get("id", "")).startswith("kcsm")]
    if (snapshot.get("effort") or {}).get("basis") == "kcsm":
        out["effort"] = {"available": False, "basis": "kcsm", "reason": RESTRICTED_TEXT}
        out["facts"] = [f for f in out["facts"] if not str(f.get("id", "")).startswith("effort")]
    summary = dict(snapshot.get("summary") or {})
    if summary:
        summary["paragraphs"] = [f["text"] for f in out["facts"]] if summary.get("mode") != "LOCAL_SLM_NARRATIVE" else [RESTRICTED_TEXT]
        out["summary"] = summary
    return out


@router.post("", status_code=201)
def create_area_report(request: AreaReportInput, http: Request) -> dict[str, Any]:
    from .budget import time_budget
    from .team_grid import is_public
    with time_budget(REPORT_BUDGET_S):
        try:
            snapshot = _snapshot(request, public=is_public(http), http=http)
        except (ValueError, KeyError) as exc:
            raise HTTPException(422, str(exc)) from None
        snapshot["summary"] = summarize_area(snapshot["facts"], request.use_local_model)
    rid = str(uuid.uuid4())
    with Session() as db:
        db.add(DecisionReport(id=rid, snapshot=snapshot))
        db.commit()
    # 핵심 결과는 응답에만 얹는다(저장 기록 · 근거 해시는 그대로). 화면이 수치 카드로 먼저 보여 준다
    return {"id": rid, **snapshot, "key_results": key_view(snapshot)}


@router.get("")
def list_area_reports(region: str | None = Query(None, max_length=10)) -> list[dict[str, Any]]:
    """The latest 50 area reports; with ``region`` only that region's (old reports saved without a region are left out)."""
    from sqlalchemy import select
    with Session() as db:
        rows = [r for r in db.scalars(select(DecisionReport).order_by(DecisionReport.created_at.desc()).limit(500 if region else 200))
                if r.snapshot.get("kind") == "AREA"]
    if region:
        rows = [r for r in rows if str((r.snapshot.get("region") or {}).get("code") or "") == region]
    return [{"id": r.id, "created_at": r.created_at.isoformat(), "title": r.snapshot.get("title"), "mode": r.snapshot.get("summary", {}).get("mode")}
            for r in rows][:50]


@router.delete("/{report_id}", status_code=204)
def delete_area_report(report_id: str) -> Response:
    with Session() as db:
        r = db.get(DecisionReport, report_id)
        if not r or r.snapshot.get("kind") != "AREA":
            raise HTTPException(404, "지역 보고서를 찾을 수 없습니다")
        db.delete(r)
        db.commit()
    return Response(status_code=204)


@router.get("/{report_id}")
def get_area_report(report_id: str, http: Request = None) -> dict[str, Any]:  # type: ignore[assignment]
    from .team_grid import is_public
    with Session() as db:
        r = db.get(DecisionReport, report_id)
        if not r or r.snapshot.get("kind") != "AREA":
            raise HTTPException(404, "지역 보고서를 찾을 수 없습니다")
        snapshot = public_view(r.snapshot) if http is not None and is_public(http) else r.snapshot
        return {"id": r.id, **snapshot, "key_results": key_view(snapshot)}


def _t(kg: float | None) -> str:
    return "자료 없음" if kg is None else f"{kg / 1000:,.1f} tCO2eq/년"


def change_rows(s: dict[str, Any]) -> list[tuple[str, str]]:
    """The two plan increases of different scopes (U3 design 5.3, rows A and C): the intensity-based increase (electricity)
    and the change model (carbon-map building emission). Values from the snapshot only; below 1,000 t the direction only."""
    e = s.get("effort") or {}
    added = next((t for t in e.get("targets") or [] if t.get("key") == "plan_added"), None)
    net = (added or {}).get("net_added_kgco2eq")
    a = "자료 없음" if added is None or net is None else ("늘지 않음" if net <= 0 else _t(net)) + " — 원단위 계산(전력만, 시나리오)"
    b = s.get("change_model") or {}
    if b.get("status") != "OK":
        c = f"예측 없음 — {b.get('reason') or '변화 모델 예측을 내지 못했습니다'}"
    elif b.get("reading") == "direction":
        c = f"{_word(b.get('direction') or 0)} 방향 — 1,000 tCO2e 미만이라 값 없이 방향만(시나리오)"
    else:
        band = f", 80% 구간 {b['band_q10_tco2e']:,.1f} ~ {b['band_q90_tco2e']:,.1f}" if b.get("band_q10_tco2e") is not None and b.get("band_q90_tco2e") is not None else ""
        c = f"{b['change_tco2e']:+,.1f} tCO2e/년{band} — 팀 변화 모델(건물 배출 전체: 전기 · 가스 · 지역난방, 시나리오)"
    return [("개발 증가분(원단위 · 전력)", a), ("변화 모델 예측(다른 범위, 더하지 않음)", c)]


def key_results(s: dict[str, Any]) -> list[tuple[str, str]]:
    """The few lines a reviewer reads first (all values straight from the engine's effort result)."""
    e = s.get("effort") or {}
    if not e:
        return []
    if not e.get("available"):
        return [("감축 노력", e.get("reason") or "계산할 근거가 없습니다")]
    mode = "관측" if e.get("baseline_mode") == "OBSERVED" else "추정"
    basis = f"{e.get('basis_label')} · {e['baseline_year']}년 {mode}"
    if e.get("fallback_from"):
        basis += " (요청한 기준에 근거가 없어 자동 전환)"
    out = [("기준", basis), ("기준 배출", _t(e.get("baseline_kgco2eq"))),
           ("계획 반영 배출(추가 대책 없음)", _t(e.get("bau_kgco2eq")))]
    if s.get("change_model") is not None:  # U3 S2: the two increases side by side (different scopes, never added)
        out += change_rows(s)
    out += [(f"목표({e['target_pct']:,.0f}% 감축)", _t(e.get("target_kgco2eq"))),
            ("필요 감축량", "추가 감축 불필요" if e.get("already_met") else _t(e.get("required_reduction_kgco2eq")))]
    rec = e.get("recommended")
    if rec and rec.get("steps") and not e.get("already_met"):
        out.append(("구체적 감축 방안", " + ".join(f"{st['title']} {st['detail']}" for st in rec["steps"]) + f" → {_t(rec['total_kgco2eq'])} — "
                    + ("위 한계 기준이라 확정 아님(층수 필요)" if rec.get("onsite_status") == "UPPER_BOUND_ONLY"
                       else "목표 달성" if rec["met"] else f"목표까지 {_t(rec['gap_kgco2eq'])} 부족")))
    elif rec and rec.get("onsite_status") == "NO_ROOF" and not e.get("already_met"):
        out.append(("구체적 감축 방안", f"계획 지붕 없음 — 남는 양 {_t(rec.get('remaining_kgco2eq'))}"))
    mix = e.get("mix")
    if mix and not e.get("already_met"):
        out.append(("감축 수단 조합", f"{_t(mix['total_kgco2eq'])} — " + ("목표 달성" if mix["met"] else f"목표까지 {_t(mix['gap_kgco2eq'])} 부족")))
    b = s.get("benchmark")
    if b and b.get("position"):
        out.append(("같은 시·군·구 행정동 비교", f"{b['reference_year']}년 원단위 낮은 쪽부터 {b['position']['rank']}/{b['position']['count']}번째"))
    return out


def additionality_note(s: dict[str, Any]) -> str:
    """새 건물 연면적이 있는 계획이면 법정 에너지 기준 몫이 감축량에 섞일 수 있다는 한계 문장(2026-11-24), 없으면 빈 문자열."""
    from .reduction_plan import ZEB_ADDITIONALITY_NOTE
    return ZEB_ADDITIONALITY_NOTE if ((s.get("effort") or {}).get("added_floor_area_m2") or 0) > 0 else ""


# 보고서 HTML(인쇄·PDF 저장용)의 장 구성: 기후변화영향평가서(온실가스) 항목 순서 — 대상·방법 → 배출 현황 → 영향 → 목표 → 감축 방안 → 한계.
HTML_SECTIONS = (
    ("1. 검토 대상과 방법", ("scope", "coverage", "rules")),
    ("2. 온실가스 배출 현황 (관측)", ("latest_energy", "latest_carbon", "latest_intensity", "building_energy", "building_energy_trend", "building_energy_gap", "benchmark")),
    ("2-1. 탄소공간지도 100m 전력 배출 (선도소프트 제공)", ("kcsm_",)),
    ("2-2. 빈 자료 보정·추정 (추정값, 관측과 따로)", ("estimate_",)),
    ("2-3. 업계·정부 기준과 대조 (참고)", ("bench_",)),
    ("3. 개발 이력과 전후 영향", ("development", "register", "event", "before_after", "change", "new_share", "estimated_change", "gap_")),
    ("3-1. 계획 반영 뒤 변화 예측 (팀 변화 모델, 시나리오)", ("change_model_",)),
    ("4. 감축 목표와 필요 감축량", ("effort_fallback", "effort_basis", "effort_target", "effort_met", "effort_added", "effort_added_none", "effort_split")),
    ("5. 감축 방안", ("effort_rec_added", "effort_rec", "effort_new", "effort_all", "effort_offset", "effort_pv", "effort_mix", "effort_mix_gap")),
    ("6. 지역 특성 (SGIS 1km 격자)", ("sgis_grid", "sgis_grid_shares")),
)

HTML_STYLE = """
:root{--bg:#F3F3EE;--panel:#FFFFFF;--sunk:#ECEBE4;--ink:#1C2622;--ink2:#505B55;--ink3:#5E6761;--line:#D9D7CE;--line2:#BDBAAE;--accent:#2F5D50;--on-accent:#FFFFFF}
@media screen{:root[data-theme="dark"]{color-scheme:dark;--bg:#101419;--panel:#1C232B;--sunk:#222C35;--ink:#E1EAF0;--ink2:#A1B2BF;--ink3:#8C9CAB;--line:#303D48;--line2:#455462;--accent:#25C7B5;--on-accent:#06201D}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.6 'Pretendard Variable','Pretendard','Malgun Gothic','Apple SD Gothic Neo',sans-serif;font-variant-numeric:tabular-nums;word-break:keep-all;overflow-wrap:anywhere}
main{max-width:920px;margin:16px auto 40px;padding:24px 28px 28px;background:var(--panel);border:1px solid var(--line);border-radius:8px}
.head{display:flex;justify-content:space-between;align-items:flex-start;gap:16px}.kicker{margin:0;color:var(--ink3);font-size:12px}
h1{font-size:22px;line-height:1.35;margin:2px 0 4px}h2{font-size:16px;margin:22px 0 8px;padding:0 0 4px 8px;border-bottom:1px solid var(--line);box-shadow:inset 3px 0 0 var(--accent)}
p{margin:6px 0}.meta{color:var(--ink2);font-size:12.5px}.bar{display:flex;gap:8px;flex:none}
.bar button{font:inherit;font-size:13px;font-weight:500;height:34px;padding:0 12px;border:1px solid var(--line2);border-radius:6px;background:var(--panel);color:var(--ink2);cursor:pointer;white-space:nowrap}
.bar button.main{border-color:var(--accent);background:var(--accent);color:var(--on-accent);font-weight:600}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(168px,1fr));gap:8px;margin:8px 0}
.tile{padding:10px 12px;border:1px solid var(--line);border-top:3px solid var(--accent);border-radius:6px;background:var(--sunk);break-inside:avoid}
.tile span{display:block;color:var(--ink2);font-size:12px;line-height:1.4}.tile b{display:block;margin-top:2px;font-size:18px;font-weight:700;line-height:1.3}
.key{margin:8px 0 0;display:grid;gap:0;border-top:1px solid var(--line)}.key div{display:grid;grid-template-columns:minmax(150px,26%) 1fr;gap:12px;padding:6px 2px;border-bottom:1px solid var(--line)}
.key dt{color:var(--ink2);font-size:12.5px}.key dd{margin:0;font-weight:600;font-size:13px}
.tw{overflow-x:auto;margin:8px 0;border:1px solid var(--line);border-radius:6px}table{width:100%;border-collapse:collapse;font-size:12.5px}
th,td{border-bottom:1px solid var(--line);padding:5px 8px;text-align:left;vertical-align:top}tr:last-child>td,tr:last-child>th{border-bottom:0}
thead th{background:var(--sunk);color:var(--ink2);font-weight:600}tbody th{font-weight:600}td.num{text-align:right}
.note{color:var(--ink3);font-size:12.5px}ul{padding-left:18px;margin:6px 0}li{margin:3px 0}
.badge{display:inline-block;font-size:11.5px;padding:1px 8px;border-radius:10px;background:var(--sunk);border:1px solid var(--line);color:var(--ink2);margin-left:6px}
footer{margin-top:22px;padding-top:10px;border-top:1px solid var(--line);font-size:11.5px;color:var(--ink3)}
@media (max-width:600px){main{margin:0;padding:16px;border:0;border-radius:0}.head{flex-direction:column}.key div{grid-template-columns:1fr;gap:0}}
@media print{body{background:#fff}.bar{display:none}main{max-width:none;margin:0;padding:0;border:0}.tw{overflow:visible}h2{break-after:avoid}table,li,.tile{break-inside:avoid}
.tile,thead th,.badge{print-color-adjust:exact;-webkit-print-color-adjust:exact}@page{size:A4;margin:16mm 14mm}}
"""


# 보고서에 적는 재현 정보(기준 문서 6절, 2026-12-02): 근거 SHA-256과 내부 코드는 저장 기록(스냅숏)에만 남기고,
# 읽는 사람에게는 화면과 같은 짧은 보고서 번호(ID 앞 8자)와 작성 방식의 우리말 이름을 적는다.
MODE_LABEL = {"TEMPLATE": "검증된 서식 문장", "LOCAL_SLM_NARRATIVE": "로컬 AI 문장 (숫자 검증 통과)", "TEMPLATE_FALLBACK": "로컬 AI 문장 불채택 → 검증된 서식"}


def report_number(s: dict[str, Any]) -> str:
    return str(s.get("id") or "")[:8]


def mode_label(s: dict[str, Any]) -> str:
    mode = str((s.get("summary") or {}).get("mode") or "")
    return MODE_LABEL.get(mode, "검증된 서식 문장" if mode.startswith("TEMPLATE") else mode)


# 인쇄 · PDF용 보기가 도구의 화면 설정을 따르게 한다(같은 주소라 저장된 설정을 읽을 수 있음). 값은 프런트 lib/uiPrefs.ts의 저장 키와 같다.
HTML_THEME_SCRIPT = ("(function(){var t='dark';try{var p=JSON.parse(localStorage.getItem('carbon-dss-ui-v2')||'null')||{};t=p.theme||'dark';"
                     "if(t==='system')t=matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'}catch(e){}"
                     "document.documentElement.dataset.theme=t==='light'?'light':'dark'})()")
_FIGURE = re.compile(r"^[-+−]?[\d,]+(?:\.\d+)? tCO2eq/년$")


def area_label_text(label: Any) -> str:
    """구역 이름에서 격자 ID(cell_x_y)를 뺀다(디자인 기준 4.8). 이름이 ID뿐이면 '선택한 격자'."""
    text = re.sub(r"\s{2,}", " ", re.sub(r"\s*cell_\d+_\d+", "", str(label or ""))).strip()
    return text or "선택한 격자"


def key_view(s: dict[str, Any]) -> list[dict[str, str]]:
    """핵심 결과를 화면에 놓는 모양으로: 수치 하나인 줄은 'figure'(수치 카드), 문장인 줄은 'text'(줄). 값은 key_results 그대로다."""
    return [{"label": k, "value": v, "kind": "figure" if _FIGURE.match(v) or v in ("추가 감축 불필요", "자료 없음") else "text"} for k, v in key_results(s)]


def area_html(s: dict[str, Any]) -> str:
    """Printable report (browser → PDF). Same snapshot as the Markdown: every sentence is an engine fact, every table an engine value."""
    from html import escape

    h = s["history"]
    facts = s["facts"]
    used: set[int] = set()

    def section_facts(prefixes: tuple[str, ...]) -> list[str]:
        out = []
        for i, f in enumerate(facts):
            if i not in used and any(f["id"] == p or (p.endswith("_") and f["id"].startswith(p)) for p in prefixes):
                used.add(i)
                out.append(f["text"])
        return out

    def at(table: dict[Any, Any], year: Any) -> dict[str, Any]:
        return table.get(str(year)) or table.get(year) or {}

    def num(v: float | None, digits: int = 0) -> str:
        return "자료 없음" if v is None else f"{v:,.{digits}f}"

    def kst(value: Any) -> str:
        from datetime import datetime, timedelta, timezone
        try:
            stamp = datetime.fromisoformat(str(value))
            if stamp.tzinfo is None:
                return str(value)[:16]
            return stamp.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M (KST)")
        except ValueError:
            return str(value)[:19]

    # 화면은 도구의 화면 설정(어둡게 · 밝게 · 기기 설정)을 따르고, 인쇄 · PDF는 늘 밝은 종이다(디자인 기준 7절, 2026-12-03)
    parts = [f"<!doctype html><html lang=\"ko\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
             f"<title>{escape(s['title'])}</title><link rel=\"stylesheet\" href=\"/fonts/pretendard/pretendardvariable-dynamic-subset.css\">"
             f"<style>{HTML_STYLE}</style><script>{HTML_THEME_SCRIPT}</script></head><body><main>",
             "<div class=\"head\"><div><p class=\"kicker\">Carbon Urban DSS 지역 보고서</p>"
             f"<h1>{escape(s['title'])}</h1><p class=\"meta\">지역 {escape(area_label_text(s['area']['label']))} · 기간 {h['years'][0]}~{h['years'][-1]} · 작성 {escape(kst(s['created_at']))}"
             f"<span class=\"badge\">운영 단계 1차 추정</span><span class=\"badge\">{escape(s['summary']['validation'])}</span></p></div>",
             "<div class=\"bar\"><button type=\"button\" onclick=\"var r=document.documentElement;r.dataset.theme=r.dataset.theme==='dark'?'light':'dark'\">밝게 · 어둡게</button>"
             "<button type=\"button\" class=\"main\" onclick=\"window.print()\">인쇄 · PDF로 저장</button></div></div>"]
    key = key_view(s)
    if key:
        tiles = [r for r in key if r["kind"] == "figure"]
        rows = [r for r in key if r["kind"] != "figure"]
        parts.append("<h2>핵심 결과</h2>"
                     + ("<div class=\"tiles\">" + "".join(f"<div class=\"tile\"><span>{escape(r['label'])}</span><b>{escape(r['value'])}</b></div>" for r in tiles) + "</div>" if tiles else "")
                     + ("<dl class=\"key\">" + "".join(f"<div><dt>{escape(r['label'])}</dt><dd>{escape(r['value'])}</dd></div>" for r in rows) + "</dl>" if rows else ""))
    if s["summary"].get("mode") == "LOCAL_SLM_NARRATIVE":
        parts.append("<h2>요약 (로컬 AI 문장, 숫자 검증 통과)</h2>" + "".join(f"<p>{escape(p)}</p>" for p in s["summary"]["paragraphs"]))
    for title, prefixes in HTML_SECTIONS:
        texts = section_facts(prefixes)
        extra = ""
        if title.startswith("2-1."):
            k = (h.get("kcsm") or {}).get("years") or {}
            if k:
                def t1(v: Any) -> str:
                    return "자료 없음" if v is None else f"{v:,.1f}"
                body = []
                for y, v in sorted(k.items(), key=lambda kv: int(kv[0])):
                    tool = v.get("tool")
                    tool_text = "자료 없음" if not tool else f"{t1(tool.get('t'))} ({tool.get('share_pct')}%)"
                    body.append(f"<tr><td>{y}</td><td class=num>{v.get('cells', 0):,}</td><td class=num>{t1(v.get('boundary_t'))}</td>"
                                f"<td class=num>{t1(v.get('grid_t'))}</td><td class=num>{escape(tool_text)}</td><td class=num>{v.get('drop_cells', 0)}</td></tr>")
                extra += ("<table><thead><tr><th>연도</th><th>경계 안 100m 칸</th><th>경계 기준 tCO2eq</th><th>500m 격자 기준 tCO2eq</th>"
                          "<th>건축HUB 계측 tCO2eq (같은 격자, 비율)</th><th>급감 칸</th></tr></thead><tbody>" + "".join(body) + "</tbody></table>")
        if title.startswith("2."):
            rows = []
            for y in h["years"]:
                e = at(h["energy"], y)
                elec = e.get("electricity", {})
                if elec.get("kwh") is None and e.get("electricity_carbon_kgco2eq") is None:
                    continue
                rows.append(f"<tr><td>{y}</td><td class=num>{num(elec.get('kwh'))}</td><td class=num>{elec.get('complete_parcels', 0)}</td><td class=num>{num(e.get('electricity_carbon_kgco2eq'))}</td></tr>")
            if rows:
                extra += ("<table><thead><tr><th>연도</th><th>공동주택 전력 kWh (K-apt)</th><th>12개월 관측 단지</th><th>전력 탄소 kgCO2eq</th></tr></thead><tbody>"
                          + "".join(rows) + "</tbody></table>")
            be = (h.get("building_energy") or {}).get("years") or {}
            if be:
                extra += ("<table><thead><tr><th>연도</th><th>건물 전체 전력 kWh (건축HUB)</th><th>12개월 계측 지번</th><th>원단위 kWh/m²</th><th>전력 탄소 kgCO2eq</th></tr></thead><tbody>"
                          + "".join(f"<tr><td>{y}{' (일부 결측·비교 제외)' if be[y].get('provider_gap') else ''}</td><td class=num>{num(be[y].get('electricity_kwh'))}</td>"
                                    f"<td class=num>{be[y].get('electricity_complete', 0):,}</td><td class=num>{num(be[y].get('kwh_per_m2'), 1)}</td><td class=num>{num(be[y].get('electricity_carbon_kgco2eq'))}</td></tr>"
                                    for y in sorted(be, key=lambda v: int(v)))
                          + "</tbody></table>")
        if title.startswith("2-2."):
            est = h.get("estimates") or {}
            eb = est.get("buildings") or {}
            if eb:
                def method_label(v: dict[str, Any]) -> str:
                    if v.get("backcast"):
                        return "되돌림 추정(2021년 지번 사용량 × K-apt 같은 단지 지수, 그해 있던 건물만)"
                    return f"계측 달 + 빈 달 {v.get('electricity_filled_months', 0):,}개월 채움" if v.get("electricity_filled_months") else "계측 달 합(채운 달 없음)"
                extra += ("<table><thead><tr><th>연도</th><th>관측 kWh (12개월 계측 지번)</th><th>보정·추정 합계 kWh</th><th>그중 추정분 kWh</th><th>가스 보정·추정 kWh</th><th>방법</th></tr></thead><tbody>"
                          + "".join(f"<tr><td>{y}{' (수집 중)' if v.get('complete') is False else ''}{' (일부 결측)' if v.get('provider_gap') else ''}</td><td class=num>{num(v.get('electricity_observed_kwh'))}</td>"
                                    f"<td class=num>{num(v.get('electricity_kwh'))}</td>"
                                    f"<td class=num>{num(v.get('electricity_kwh')) if v.get('backcast') else num(v.get('electricity_filled_kwh'))}</td>"
                                    f"<td class=num>{num(v.get('gas_kwh'))}</td><td>{escape(method_label(v))}</td></tr>"
                                    for y, v in sorted(eb.items(), key=lambda kv: int(kv[0])))
                          + "</tbody></table><p class=note>건물 전체 = 건축HUB 계측 지번(단독주택·200세대 미만 공동주택 제외). 보정·추정 합계는 관측 합계와 더하지 않고 나란히 둡니다.</p>")
            ea = est.get("apartments") or {}
            if ea:
                extra += ("<table><thead><tr><th>연도</th><th>공동주택 관측 kWh (12개월 단지)</th><th>추정 단지</th><th>추정 kWh</th><th>보정 합계 kWh</th></tr></thead><tbody>"
                          + "".join(f"<tr><td>{y}</td><td class=num>{num(v.get('observed_kwh'))} ({v.get('observed_complexes', 0)}곳)</td><td class=num>{v.get('estimated_complexes', 0)}</td>"
                                    f"<td class=num>{num(v.get('estimated_kwh'))}</td><td class=num>{num(v.get('total_kwh'))}</td></tr>"
                                    for y, v in sorted(ea.items(), key=lambda kv: int(kv[0])))
                          + "</tbody></table>")
        if title.startswith("2-3."):
            bench = h.get("industry") or {}
            rows = bench.get("table") or []
            if rows:
                extra += ("<table><thead><tr><th>항목</th><th>이 구역</th><th>기준</th><th>출처</th></tr></thead><tbody>"
                          + "".join(f"<tr><td>{escape(r['label'])}</td><td class=num>{escape(r['value'])}</td><td>{escape(r['reference'])}</td><td>{escape(r['source'])}</td></tr>" for r in rows)
                          + "</tbody></table>" + "".join(f"<p class=note>{escape(n)}</p>" for n in bench.get("notes") or []))
        if title.startswith("3-1.") and s.get("change_model") is not None:
            b = s["change_model"]
            extra += ("<table><thead><tr><th>범위</th><th>계획 반영 뒤 연간 변화</th></tr></thead><tbody>"
                      + "".join(f"<tr><td>{escape(k)}</td><td>{escape(v)}</td></tr>" for k, v in change_rows(s))
                      + "</tbody></table><p class=note>두 값은 범위가 달라 더하거나 평균하지 않습니다.</p>")
            assumed = list(b.get("filled") or []) + list(b.get("warnings") or []) + [f"범위 밖 입력: {w}" for w in b.get("out_of_range") or []]
            if assumed:
                extra += "<p class=note>변화 예측의 가정: " + escape(" · ".join(str(a) for a in assumed)) + "</p>"
        rec = (s.get("effort") or {}).get("recommended")
        if title.startswith("5.") and rec and rec.get("steps"):
            factor = (s.get("effort") or {}).get("factor_kgco2eq_per_kwh") or 0
            rec_tail = "목표를 채웁니다." if rec["met"] else f"필요 감축량의 {rec['share_pct']:,.1f}%입니다."
            extra += ("<p><b>구체적 감축 방안 (순서대로)</b></p><table><thead><tr><th>순서</th><th>방안</th><th>내용</th><th>연간 감축 kWh</th><th>연간 감축 tCO2eq</th></tr></thead><tbody>"
                      + "".join(f"<tr><td>{i}</td><td>{escape(st['title'])}</td><td>{escape(st['detail'])}</td><td class=num>{num(st['kwh'])}</td><td class=num>{num(st['kgco2eq'] / 1000, 1)}</td></tr>"
                                for i, st in enumerate(rec["steps"], 1))
                      + f"<tr><th colspan=3>합계 (필요 감축량 {num(rec['required_kgco2eq'] / 1000, 1)} t)</th><td class=num>{num(rec['total_kwh'])}</td><td class=num>{num(rec['total_kgco2eq'] / 1000, 1)}</td></tr></tbody></table>"
                      + f"<p class=note>{rec_tail} 태양광은 남는 양을 10 kW 단위로 올려 채우되 계획 지붕 한도(건축면적 × 60% ÷ 10 m²/kW)까지만 세고, 넘는 몫은 남는 양으로 따로 적습니다(기준 문서 5.15). 전력 배출계수 {factor} kgCO2eq/kWh.</p>")
        if title.startswith("5.") and (s.get("effort") or {}).get("mix"):
            m = s["effort"]["mix"]
            extra += ("<table><thead><tr><th>감축 수단</th><th>입력</th><th>연간 감축 kWh</th></tr></thead><tbody>"
                      f"<tr><td>신축 건물 전력 절감</td><td class=num>{m['new_efficiency_pct']:,.1f}%</td><td class=num>{num(m['new_kwh'])}</td></tr>"
                      f"<tr><td>기존 건물 전력 절감</td><td class=num>{m['existing_efficiency_pct']:,.1f}%</td><td class=num>{num(m['existing_kwh'])}</td></tr>"
                      f"<tr><td>태양광</td><td class=num>{m['pv_kw']:,.1f} kW</td><td class=num>{num(m['pv_kwh']) if m['pv_counted'] else '발전량 근거 없음'}</td></tr>"
                      # 합계 kWh는 kWh 열에, 탄소 환산은 단위를 적은 별도 행에 (UX 검토 F18: kWh 열에 kgCO2eq가 섞여 있었음)
                      f"<tr><th>합계</th><td></td><td class=num>{num(m['total_kwh'])}</td></tr>"
                      f"<tr><th>탄소 환산 합계</th><td colspan=2 class=num>{num(m['total_kgco2eq'])} kgCO2eq</td></tr></tbody></table>"
                      f"<p class=note>{escape(m['basis'])}</p>")
        if texts or extra:
            parts.append(f"<h2>{escape(title)}</h2>" + ("<ul>" + "".join(f"<li>{escape(t)}</li>" for t in texts) + "</ul>" if texts else "") + extra)
    rest = [f["text"] for i, f in enumerate(facts) if i not in used]
    limits = [h.get("factor_basis", ""), "관측이 없는 연도는 0이 아니라 자료 없음입니다. 행정동 통계는 격자·반경에 배분하지 않았습니다.",
              "운영 단계 1차 추정이며 법적 적합성이나 넷제로 달성을 판정하지 않습니다.", additionality_note(s)] + list((s.get("effort") or {}).get("assumptions") or [])
    parts.append("<h2>7. 자료 범위와 한계</h2><ul>" + "".join(f"<li>{escape(t)}</li>" for t in rest + [x for x in limits if x]) + "</ul>")
    parts.append(f"<footer>재현 정보 · 보고서 번호 {escape(report_number(s))} · 작성 방식 {escape(mode_label(s))} — {escape(s['summary']['validation'])}"
                 f" · 구역 선정 {escape(s['area'].get('method') or '')}</footer></main></body></html>")
    # 넓은 표는 좁은 화면에서 옆으로 밀어 보게 감싼다(인쇄에서는 그대로 펼침)
    return "".join(parts).replace("<table>", "<div class=\"tw\"><table>").replace("</table>", "</table></div>")


def area_markdown(s: dict[str, Any]) -> str:
    lines = [f"# {s['title']}", f"지역: {s['area']['label']} | 기간: {s['history']['years'][0]}~{s['history']['years'][-1]} | 작성: {s['created_at']}"]
    key = key_results(s)
    if key:
        lines.append("\n".join(f"- {label}: {value}" for label, value in key))
    lines += ["## 검토 요약"] + list(s["summary"]["paragraphs"])
    lines += ["## 연도별 관측"]
    table = ["| 연도 | 공동주택 전력 kWh (K-apt, 12개월 관측 단지 수) | 전력 탄소 kgCO2eq | 난방도일 | 냉방도일 | 인구 | 사용승인 세대 |", "| --- | --- | --- | --- | --- | --- | --- |"]
    h = s["history"]
    def at(table: dict[Any, Any], year: int) -> dict[str, Any]:
        # JSON storage turns integer year keys into strings; accept both.
        return table.get(str(year)) or table.get(year) or {}

    def fmt(value: float | None) -> str:
        return "자료 없음" if value is None else f"{value:,.0f}"

    for y in h["years"]:
        e, w, p, ev = at(h["energy"], y), at(h["weather"], y), at(h["population"], y), at(h["events"], y)
        elec = e.get("electricity", {})
        table.append(f"| {y} | {fmt(elec.get('kwh'))} ({elec.get('complete_parcels', 0)}곳) | {fmt(e.get('electricity_carbon_kgco2eq'))} | {fmt(w.get('hdd'))} | {fmt(w.get('cdd'))} | {fmt(p.get('population'))} | {int(ev.get('households') or 0):,} |")
    lines.append("\n".join(table))
    be = (h.get("building_energy") or {}).get("years") or {}
    if be:
        rows = ["| 연도 | 계측 지번 | 12개월 전력 지번 | 전력 kWh | 가스 kWh | 전력 원단위 kWh/m² | 전력 탄소 kgCO2eq |", "| --- | --- | --- | --- | --- | --- | --- |"]
        for year in sorted(be, key=lambda y: int(y)):
            v = be[year]
            rows.append(f"| {year}{' (일부 결측·비교 제외)' if v.get('provider_gap') else ''} | {v['parcels']:,} | {v['electricity_complete']:,} | {fmt(v.get('electricity_kwh'))} | {fmt(v.get('gas_kwh'))} | "
                        f"{'자료 없음' if v.get('kwh_per_m2') is None else format(v['kwh_per_m2'], ',.1f')} | {fmt(v.get('electricity_carbon_kgco2eq'))} |")
        t = (h.get("building_energy") or {}).get("trend")
        if t and t.get("same_change_pct") is not None:
            rows.append("")
            rows.append(f"같은 지번 비교({t['from']}→{t['to']}): 두 해 모두 12개월 계측된 지번 {t['same_parcels']:,}곳의 전력 {t['same_from_kwh']:,.0f} → {t['same_to_kwh']:,.0f} kWh "
                        f"({t['same_change_pct']:+.1f}%). 한 해에만 계측된 지번: {only_in(t['to'], t['new_parcels'], t['new_kwh'])}, {only_in(t['from'], t['gone_parcels'], t['gone_kwh'])} "
                        "(신축·계량 변경·다른 지번으로의 기록 이동이 섞일 수 있음).")
        lines += ["## 건물 전체 에너지 (건축HUB 전 지번)", "\n".join(rows),
                  "상가·업무·학교·대형 공동주택 등 건축HUB가 계측하는 모든 지번의 합계입니다. 단독주택, 200세대 미만 공동주택, 산업·수송용은 제공 범위 밖입니다. 원단위는 같은 필지의 건축물대장 연면적 기준입니다."
                  + "".join(f" {year}년: {be[year]['provider_gap']}." for year in sorted(be, key=lambda y: int(y)) if be[year].get("provider_gap"))]
    est = h.get("estimates") or {}
    if est.get("available"):
        rows = ["| 연도 | 관측 kWh (12개월 계측 지번) | 보정·추정 합계 kWh | 그중 추정분 kWh | 가스 보정·추정 kWh | 방법 |", "| --- | --- | --- | --- | --- | --- |"]
        for year, v in sorted((est.get("buildings") or {}).items(), key=lambda kv: int(kv[0])):
            how = "되돌림 추정" if v.get("backcast") else (f"빈 달 {v.get('electricity_filled_months', 0):,}개월 채움" if v.get("electricity_filled_months") else "계측 달 합")
            part = v.get("electricity_kwh") if v.get("backcast") else v.get("electricity_filled_kwh")
            rows.append(f"| {year} | {fmt(v.get('electricity_observed_kwh'))} | {fmt(v.get('electricity_kwh'))} | {fmt(part)} | {fmt(v.get('gas_kwh'))} | {how} |")
        lines += ["## 빈 자료 보정·추정 (추정값, 관측과 따로)", "\n".join(rows)]
        apts = est.get("apartments") or {}
        if apts:
            arow = ["| 연도 | 공동주택 관측 kWh (12개월 단지) | 추정 단지 | 추정 kWh | 보정 합계 kWh |", "| --- | --- | --- | --- | --- |"]
            for year, v in sorted(apts.items(), key=lambda kv: int(kv[0])):
                arow.append(f"| {year} | {fmt(v.get('observed_kwh'))} ({v.get('observed_complexes', 0)}곳) | {v.get('estimated_complexes', 0)} | {fmt(v.get('estimated_kwh'))} | {fmt(v.get('total_kwh'))} |")
            lines.append("\n".join(arow))
        lines.append("추정값은 관측 합계에 더하지 않습니다. 방법과 시험 결과: docs/DATA_STANDARD.md 4.1절.")
    ind = h.get("industry") or {}
    if ind.get("available") and ind.get("table"):
        lines += ["## 업계·정부 기준과 대조 (참고)", "\n".join(["| 항목 | 이 구역 | 기준 | 출처 |", "| --- | --- | --- | --- |"]
                                                         + [f"| {r['label']} | {r['value']} | {r['reference']} | {r['source']} |" for r in ind["table"]])]
        lines += [f"- {n}" for n in ind.get("notes") or []]
    sg = h.get("sgis_grid") or {}
    if sg.get("overlap"):
        o = sg["overlap"]
        pct = lambda v: "자료 부족" if v is None else f"{v:,.1f}%"  # noqa: E731
        lines += [f"## 지역 특성 (SGIS {sg['year']}년 1km 격자)",
                  f"구역이 걸친 1km 격자 {sg['cells']}개(통계 있는 격자 {sg['cells_with_stats']}개)의 합계입니다. 구역은 이 격자 면적의 {sg['coverage_pct']:,.1f}%입니다.",
                  "\n".join(["| 항목 | 값 |", "| --- | --- |",
                             f"| 인구 | {fmt(o.get('population'))} |", f"| 가구 | {fmt(o.get('households'))} |", f"| 주택 | {fmt(o.get('housing'))} |",
                             f"| 사업체 | {fmt(o.get('businesses'))} |", f"| 종사자 | {fmt(o.get('workers'))} |",
                             f"| 65세 이상 비율 | {pct(o.get('elderly_pct'))} |", f"| 1인가구 비율 | {pct(o.get('single_household_pct'))} |",
                             f"| 2000년 이전 준공 주택 비율 | {pct(o.get('old_housing_pct'))} |", f"| 아파트 비율 | {pct(o.get('apartment_pct'))} |"]),
                  "공식 격자 통계(공공데이터포털, 기준시점 6월 30일)이며 비밀보호를 위해 5 미만 값은 0 또는 5로 확률 대체되고 그 이상은 최대 ±7의 잡음이 들어 있습니다. 통계가 없는 격자는 0이 아니라 통계 없음입니다."]
    if s.get("change_model") is not None:
        b = s["change_model"]
        assumed = list(b.get("filled") or []) + list(b.get("warnings") or []) + [f"범위 밖 입력: {w}" for w in b.get("out_of_range") or []]
        lines += ["## 변화 예측 (팀 변화 모델, 시나리오)",
                  "\n".join(["| 범위 | 계획 반영 뒤 연간 변화 |", "| --- | --- |"] + [f"| {k} | {v} |" for k, v in change_rows(s)]),
                  "두 값은 범위가 달라 더하거나 평균하지 않습니다." + (" 변화 예측의 가정: " + " · ".join(str(a) for a in assumed) + "." if assumed else "")]
    lines += ["## 해석 범위", h.get("factor_basis", ""), "관측이 없는 연도는 0이 아니라 자료 없음입니다. 행정동 통계는 격자·반경에 배분하지 않았습니다.",
              "운영 단계 1차 추정이며 법적 적합성이나 넷제로 달성을 판정하지 않습니다."] + [x for x in [additionality_note(s)] if x]
    rec = (s.get("effort") or {}).get("recommended")
    if rec and rec.get("steps"):
        rows = ["| 순서 | 방안 | 내용 | 연간 감축 kWh | 연간 감축 tCO2eq |", "| --- | --- | --- | --- | --- |"]
        rows += [f"| {i} | {st['title']} | {st['detail']} | {fmt(st['kwh'])} | {st['kgco2eq'] / 1000:,.1f} |" for i, st in enumerate(rec["steps"], 1)]
        rows.append(f"| 합계 | | 필요 감축량 {rec['required_kgco2eq'] / 1000:,.1f} t | {fmt(rec['total_kwh'])} | {rec['total_kgco2eq'] / 1000:,.1f} |")
        lines += ["## 구체적 감축 방안 (순서대로)", "\n".join(rows),
                  ("목표를 채웁니다." if rec["met"] else f"필요 감축량의 {rec['share_pct']:,.1f}%입니다.") + " 태양광은 남는 양을 10 kW 단위로 올려 채우되 계획 지붕 한도(건축면적 × 60% ÷ 10 m²/kW)까지만 세고, 넘는 몫은 남는 양으로 따로 적습니다(기준 문서 5.15)."]
    if s.get("effort") and s["effort"].get("available"):
        lines += ["## 감축 노력 계산의 가정"] + [f"- {a}" for a in s["effort"]["assumptions"]]
    lines += ["## 재현 정보", f"보고서 번호: {report_number(s)}", f"작성 방식: {mode_label(s)} — {s['summary']['validation']}"]
    return "\n\n".join(lines) + "\n"


@router.get("/{report_id}/html")
def area_report_html(report_id: str, http: Request) -> Response:
    """인쇄·PDF 저장용 보고서 (브라우저 인쇄 → PDF). 숫자는 마크다운과 같은 스냅숏에서만 가져온다."""
    report = get_area_report(report_id, http)
    return Response(area_html(report), media_type="text/html; charset=utf-8")


@router.get("/{report_id}/markdown")
def download_area_report(report_id: str, http: Request) -> Response:
    report = get_area_report(report_id, http)
    return Response(area_markdown(report), media_type="text/markdown", headers={"Content-Disposition": f'attachment; filename="area-report-{report_id}.md"'})
