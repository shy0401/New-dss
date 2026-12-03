"""건축HUB 건물에너지 for every parcel of Jeonju (not only the K-apt complexes).

The 건축HUB API answers one 법정동 × month with every metered parcel when 번/지 are sent empty
(``bun=''&ji=''``), 100 rows per page. That is ~4,000 requests per year for the whole city instead
of ~6,500 for 298 apartment parcels one by one, and it adds offices, shops, schools and large
apartment blocks alike. Excluded by the provider: 단독주택, 200세대 미만 공동주택(2020-), and
industrial/transport/power uses. Data exist from 2020-01; 전북 months up to 2023-10 answer only to the old
시·군·구 code (45xxx, ``request_sigungu``) — asked with the new code they look empty.

* Rows go into ``energy_monthly`` like the per-parcel collector (same keys, same source name), so the
  apartment analysis keeps working unchanged; ``merge_energy_coordinates`` still links only unique
  K-apt parcels for the apartment metrics.
* ``parcel_grid`` maps every cadastral parcel (PNU) to the 500m grid holding its point-on-surface,
  which lets the map show *all-building* energy per grid ("건물 전체 에너지").
* Floor area for intensities comes from the 건축물대장 표제부 of the same parcel (cleaned by
  ``official.register_areas``). A missing month or area is never 0.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from sqlalchemy import String, bindparam, func, insert, select, text
from sqlalchemy.orm import Mapped, mapped_column

from .cache import CachedClient, ExternalError, parse_cached_response
from .db import Base
from .domain import parse_energy
from .grid_metrics import annual_complete, bimonthly_only

URL = "https://apis.data.go.kr/1613000/BldEngyHubService/"
OPERATIONS = {"ELECTRICITY": "getBeElctyUsgInfo", "GAS": "getBeGasUsgInfo"}
HUB = "국토교통부 건축HUB"
PAGE = 100  # the provider caps numOfRows at 100
AUTH_CODES = {"20", "21", "30", "31", "32"}
# EMPTY_RESPONSE: HTTP 200 with an empty body from the data.go.kr gateway. "No data" is resultCode 03, never an empty body,
# so it is asked again on a fresh connection like 04 HTTP_ERROR (10/10 night: one such page stopped 5 region-years).
TRANSIENT_CODES = {"01", "02", "04", "05", "99", "EMPTY_RESPONSE"}
MIN_KWH_PER_M2, MAX_KWH_PER_M2 = 2.0, 1500.0  # outside: partial meter or area mismatch, kept out of intensities


class ParcelGrid(Base):
    """Cadastral parcel (19-digit PNU, land type 1 일반 / 2 산) → 500m grid of its point-on-surface."""
    __tablename__ = "parcel_grid"
    pnu: Mapped[str] = mapped_column(String, primary_key=True)
    grid_id: Mapped[str] = mapped_column(String, index=True)
    method: Mapped[str] = mapped_column(String, default="CADASTRAL_POINT_ON_SURFACE")


def parcel_pnu(sigungu: str, bjdong: str, lot_type: str | None, bun: str, ji: str) -> str:
    """Energy row key → PNU. 건축HUB 대지구분 0 대지 / 1 산 → PNU 1 일반 / 2 산."""
    land = "2" if str(lot_type or "0").strip() == "1" else "1"
    return f"{sigungu}{bjdong}{land}{str(bun or '0').zfill(4)[-4:]}{str(ji or '0').zfill(4)[-4:]}"


# Placements found one by one from an address (VWorld 주소 API, data/ops 작업 10/14): kept when the table is
# rebuilt from the cadastral layer, unless that parcel has since appeared in the cadastral layer itself.
ADDRESS_METHODS = ("VWORLD_PARCEL_ADDRESS", "VWORLD_ROAD_ADDRESS")


def with_old_sigungu(codes: Any) -> list[str]:
    """5-digit 시·군·구 codes plus their pre-rename codes (전북 52xxx → 45xxx): PNUs of older rows keep the old code."""
    out: set[str] = set()
    for code in codes or ():
        code = str(code)[:5]
        out.add(code)
        rule = OLD_SIGUNGU.get(code[:2])
        if rule:
            out.add(rule[0] + code[2:])
        if code in OLD_SIGUNGU_CODES:
            out.add(OLD_SIGUNGU_CODES[code][0])
    return sorted(out)


def build_parcel_grid(db: Any, sigungu_codes: Any = None) -> int:
    """(Re)build parcel_grid from cadastral_parcels with PostGIS. Returns the row count (0 without PostGIS).

    ``sigungu_codes`` limits the rebuild to the parcels of those 시·군·구 (a prepared region). Without it the whole
    table is rebuilt: with the nationwide cadastral layer that took over 6 minutes of disk reads (2026-10-27), so the
    region steps pass their own codes."""
    scope = with_old_sigungu(sigungu_codes) if sigungu_codes else None
    only = " AND left({col}, 5) IN :codes" if scope else ""
    params: dict[str, Any] = {"codes": scope} if scope else {}

    def stmt(sql: str) -> Any:
        t = text(sql)
        return t.bindparams(bindparam("codes", expanding=True)) if scope else t
    try:
        ParcelGrid.__table__.create(db.get_bind(), checkfirst=True)
        with db.begin_nested():
            db.execute(stmt("DELETE FROM parcel_grid WHERE method NOT IN :kept" + only.format(col="pnu")).bindparams(bindparam("kept", expanding=True)),
                       {"kept": list(ADDRESS_METHODS), **params})
            db.execute(stmt("DELETE FROM parcel_grid p USING cadastral_parcels c WHERE p.pnu = c.pnu" + only.format(col="c.pnu")), params)
            db.execute(stmt(
                "INSERT INTO parcel_grid (pnu, grid_id, method) "
                "SELECT DISTINCT ON (c.pnu) c.pnu, g.id, 'CADASTRAL_POINT_ON_SURFACE' "
                "FROM cadastral_parcels c JOIN grid_500m g ON ST_Contains(g.geom, ST_PointOnSurface(c.geom)) "
                "WHERE c.pnu IS NOT NULL" + only.format(col="c.pnu") + " ORDER BY c.pnu"), params)
        db.commit()
    except Exception:  # noqa: BLE001 - no PostGIS (tests) or no cadastral layer yet
        db.rollback()
        return 0
    place_missing_parcels(db, scope)
    _GRID_CACHE.clear()
    _PARCEL_CHECKED.clear()
    return db.scalar(select(func.count()).select_from(ParcelGrid)) or 0


MAIN_LOT_METHOD = "MAIN_LOT_SIBLING"


def place_missing_parcels(db: Any, sigungu_codes: Any = None) -> dict[str, int]:
    """Metered 건축HUB parcels whose PNU is not in the cadastral layer → the grid of their 본번 siblings.

    The 연속지적도 snapshot lacks parcels split or renumbered after it was taken (전주 2025: 488 metered
    parcels, 80 GWh of 2,182). A parcel with the same 법정동 + 본번 (``pnu[:15]``) lies on the same original
    lot, so it is placed in the grid holding most of those siblings (``method = MAIN_LOT_SIBLING``). The
    energy value stays the observed one; only its location is taken from the siblings. Parcels with no
    sibling stay unplaced (counted, never guessed)."""
    from .models import EnergyMonthly as EnergyMonthly_
    stats = {"missing": 0, "placed": 0, "no_sibling": 0}
    try:
        query = select(EnergyMonthly_.sigungu_code, EnergyMonthly_.bjdong_code, EnergyMonthly_.lot_type, EnergyMonthly_.bun, EnergyMonthly_.ji).where(
            EnergyMonthly_.source == HUB).distinct()
        if sigungu_codes:
            query = query.where(EnergyMonthly_.sigungu_code.in_(list(sigungu_codes)))
        pnus = sorted({parcel_pnu(*row) for row in db.execute(query)})
        known: set[str] = set()
        for start in range(0, len(pnus), 2000):
            batch = pnus[start:start + 2000]
            known.update(db.scalars(select(ParcelGrid.pnu).where(ParcelGrid.pnu.in_(batch))))
        missing = [pnu for pnu in pnus if pnu not in known]
        stats["missing"] = len(missing)
        rows = []
        for pnu in missing:
            main = pnu[:15]
            votes: dict[str, int] = {}
            for grid_id in db.scalars(select(ParcelGrid.grid_id).where(ParcelGrid.pnu.between(main + "0000", main + "9999"),
                                                                       ParcelGrid.method != MAIN_LOT_METHOD)):
                votes[grid_id] = votes.get(grid_id, 0) + 1
            if not votes:
                stats["no_sibling"] += 1
                continue
            rows.append({"pnu": pnu, "grid_id": max(sorted(votes), key=votes.get), "method": MAIN_LOT_METHOD})
        if rows:
            db.execute(insert(ParcelGrid), rows)
        db.commit()
        stats["placed"] = len(rows)
    except Exception:  # noqa: BLE001 - parcel_grid or energy_monthly not created yet
        db.rollback()
    _GRID_CACHE.clear()
    _PARCEL_CHECKED.clear()  # 2026-12-03: the parcel map is re-counted on the next call (same process)
    return stats


# 전북특별자치도 출범(2024-01)으로 시·군·구 코드가 45xxx → 52xxx로 바뀌었다. 건축HUB는 2023-10 사용분까지 옛 코드로만
# 답한다(팀 데이터셋 urban-carbon의 단지 80곳으로 확인: 새 코드로 물으면 2023년 이전이 모두 빈 응답). 2020-01분부터 있다.
OLD_SIGUNGU = {"52": ("45", "202310")}
# 전남광주통합특별시(12xxx): 옛 광주광역시(29xxx) · 전라남도(46xxx)가 합쳐지며 시·군·구 번호까지 바뀐 곳이 있어(광양 46230 →
# 12190, 광주 서구 29140 → 12240 등) 앞 두 자리 규칙으로는 안 됨 → 하나씩 적음. 짝은 행정표준코드 법정동코드 전체자료
# (data/raw/legal-dong.zip, 2026-07-08 판)에서 이름으로 맞춤: 27곳 모두 옛 코드 하나, 법정동 3,176곳의 뒤 5자리 · 이름이 모두 같음
# (2026-11-22). 건축HUB 대용량 파일은 2025-12분까지 옛 코드만 있음(2025-12 파일 확인) → 그달까지 옛 코드. 그 뒤 달은 확인 필요
OLD_SIGUNGU_CODES = {new: (old, "202512") for new, old in {
    "12110": "46110", "12130": "46130", "12150": "46150", "12170": "46170", "12190": "46230", "12210": "29110", "12240": "29140",
    "12270": "29155", "12300": "29170", "12330": "29200", "12710": "46710", "12720": "46720", "12730": "46730", "12740": "46770",
    "12750": "46780", "12760": "46790", "12770": "46800", "12780": "46810", "12790": "46820", "12800": "46830", "12810": "46840",
    "12820": "46860", "12830": "46870", "12840": "46880", "12850": "46890", "12860": "46900", "12870": "46910"}.items()}
# 화성(41590)은 2025-12분부터 일반구(만세 41591 · 효행 41593 · 병점 41595 · 동탄 41597)로 나뉘며 법정동 번호까지 바뀜(예: 반송동
# 4159012700 → 동탄구 반송동 4159710200). 건축HUB 대용량 파일은 2025-01~11분이 옛 41590 · 옛 법정동, 12분이 새 구 코드(파일 시군구
# 조각 행 수로 확인, 2026-11-22) → 그달까지 옛 번호로 읽음. 짝은 법정동코드 전체자료(data/raw/legal-dong.zip, 2026-07-08 판)에서
# "경기도 화성시 <구> X"(존재) ↔ "경기도 화성시 X"(폐지)로 맞춤: 새 법정동 208곳 중 207곳 짝 하나. 여울동(4159711500)은 새로 생긴 동이라
# 옛 짝 없음(그 단지의 1~11월은 비어 둠). 옛 능동(4159011800)은 병점구 능동 · 동탄구 능동 둘로 나뉨 → 지번(PNU)으로 가름(bulk_energy)
HWASEONG_OLD_LAST_MONTH = "202511"
HWASEONG_OLD_BJDONG = {
    "4159110100": "4159014000", "4159125000": "4159025600", "4159125021": "4159025621", "4159125022": "4159025622",
    "4159125023": "4159025623", "4159125024": "4159025624", "4159125025": "4159025625", "4159125026": "4159025626",
    "4159125027": "4159025627", "4159125028": "4159025628", "4159125029": "4159025629", "4159125030": "4159025630",
    "4159125031": "4159025631", "4159125032": "4159025632", "4159125033": "4159025633", "4159125300": "4159025900",
    "4159125321": "4159025921", "4159125322": "4159025922", "4159125323": "4159025923", "4159125324": "4159025924",
    "4159125325": "4159025925", "4159125326": "4159025926", "4159125327": "4159025927", "4159125328": "4159025928",
    "4159125329": "4159025929", "4159125330": "4159025930", "4159125331": "4159025931", "4159125332": "4159025932",
    "4159125333": "4159025933", "4159125334": "4159025934", "4159125335": "4159025935", "4159125336": "4159025936",
    "4159125337": "4159025937", "4159125338": "4159025938", "4159125339": "4159025939", "4159125340": "4159025940",
    "4159125341": "4159025941", "4159125600": "4159026200", "4159125621": "4159026221", "4159125622": "4159026222",
    "4159125623": "4159026223", "4159125624": "4159026224", "4159125625": "4159026225", "4159125626": "4159026226",
    "4159125627": "4159026227", "4159125628": "4159026228", "4159125629": "4159026229", "4159125630": "4159026230",
    "4159125631": "4159026231", "4159125632": "4159026232", "4159125633": "4159026233", "4159125634": "4159026234",
    "4159125635": "4159026235", "4159131000": "4159033000", "4159131021": "4159033021", "4159131022": "4159033022",
    "4159131023": "4159033023", "4159131024": "4159033024", "4159131025": "4159033025", "4159131026": "4159033026",
    "4159131027": "4159033027", "4159131028": "4159033028", "4159131029": "4159033029", "4159131030": "4159033030",
    "4159132000": "4159034000", "4159132021": "4159034021", "4159132022": "4159034022", "4159132023": "4159034023",
    "4159132024": "4159034024", "4159132025": "4159034025", "4159132026": "4159034026", "4159132027": "4159034027",
    "4159132028": "4159034028", "4159132029": "4159034029", "4159132030": "4159034030", "4159132031": "4159034031",
    "4159132032": "4159034032", "4159132033": "4159034033", "4159132034": "4159034034", "4159132035": "4159034035",
    "4159133000": "4159035000", "4159133021": "4159035021", "4159133022": "4159035022", "4159133023": "4159035023",
    "4159133024": "4159035024", "4159133025": "4159035025", "4159133026": "4159035026", "4159133027": "4159035027",
    "4159133028": "4159035029", "4159133029": "4159035030", "4159133030": "4159035031", "4159133031": "4159035032",
    "4159133032": "4159035033", "4159134000": "4159036000", "4159134021": "4159036021", "4159134022": "4159036022",
    "4159134023": "4159036023", "4159134024": "4159036024", "4159134025": "4159036025", "4159134026": "4159036026",
    "4159134027": "4159036027", "4159134028": "4159036028", "4159134029": "4159036029", "4159134030": "4159036030",
    "4159134031": "4159036031", "4159134032": "4159036032", "4159134033": "4159036033", "4159134034": "4159036034",
    "4159134035": "4159036035", "4159134036": "4159036036", "4159135000": "4159037000", "4159135021": "4159037021",
    "4159135022": "4159037022", "4159135023": "4159037023", "4159135024": "4159037024", "4159135025": "4159037025",
    "4159135026": "4159037026", "4159135027": "4159037027", "4159135028": "4159037028", "4159135029": "4159037029",
    "4159135030": "4159037030", "4159136000": "4159040000", "4159136021": "4159040021", "4159136022": "4159040022",
    "4159136023": "4159040023", "4159136024": "4159040024", "4159136025": "4159040025", "4159136026": "4159040026",
    "4159136027": "4159040027", "4159310100": "4159012300", "4159310200": "4159012400", "4159325000": "4159025300",
    "4159325021": "4159025321", "4159325022": "4159025322", "4159325023": "4159025323", "4159325024": "4159025324",
    "4159325025": "4159025325", "4159325026": "4159025326", "4159325027": "4159025327", "4159325028": "4159025328",
    "4159325029": "4159025329", "4159325030": "4159025330", "4159325031": "4159025331", "4159325032": "4159025332",
    "4159325033": "4159025333", "4159325034": "4159025334", "4159325035": "4159025335", "4159325036": "4159025336",
    "4159331000": "4159031000", "4159331021": "4159031021", "4159331022": "4159031022", "4159331023": "4159031023",
    "4159331024": "4159031024", "4159331025": "4159031025", "4159331026": "4159031026", "4159331027": "4159031027",
    "4159332000": "4159032000", "4159332021": "4159032021", "4159332022": "4159032022", "4159332023": "4159032023",
    "4159332024": "4159032024", "4159332025": "4159032025", "4159332026": "4159032026", "4159332027": "4159032027",
    "4159332028": "4159032028", "4159333000": "4159041000", "4159333021": "4159041021", "4159333022": "4159041022",
    "4159333023": "4159041023", "4159333024": "4159041024", "4159333025": "4159041025", "4159333026": "4159041026",
    "4159333027": "4159041027", "4159333028": "4159041028", "4159333029": "4159041029", "4159333030": "4159041030",
    "4159333031": "4159041031", "4159333032": "4159041032", "4159333033": "4159041033", "4159333034": "4159041034",
    "4159333035": "4159041035", "4159333036": "4159041036", "4159333037": "4159041037", "4159333038": "4159041038",
    "4159333039": "4159041039", "4159510100": "4159011600", "4159510200": "4159011700", "4159510300": "4159011800",
    "4159510400": "4159011900", "4159510500": "4159012000", "4159510600": "4159012100", "4159510700": "4159012200",
    "4159510800": "4159012500", "4159510900": "4159012600", "4159710100": "4159011800", "4159710200": "4159012700",
    "4159710300": "4159012800", "4159710500": "4159013000", "4159710600": "4159013100", "4159710700": "4159013200",
    "4159710800": "4159013300", "4159710900": "4159013400", "4159711000": "4159013500", "4159711100": "4159013600",
    "4159711200": "4159013700", "4159711300": "4159013800", "4159711400": "4159013900"}
HUB_FIRST_YEAR = 2020
# Months the provider answered only in part (city-wide, 2026-10-05: 전주 2020-09·10 전력 112.9·86.9 GWh against 157.9·137.7 GWh
# in 2021; large apartment parcels were missing — 팀 사례 자료 TEAM_CASE_JEONJU_DONGS.md). Such a year is kept but not compared.
HUB_PROVIDER_GAPS = {2020: "2020년 9·10월 제공기관 응답에서 대단지 등 일부 지번이 빠져(전주 전력 9월 112.9, 10월 86.9 GWh로 2021년 같은 달의 72%·63%) 다른 해와 비교하지 않습니다"}


def request_sigungu(sigungu: str, use_ym: str) -> str:
    """The 시·군·구 code 건축HUB expects for that month (old code before the province was renamed)."""
    explicit = OLD_SIGUNGU_CODES.get(str(sigungu))
    if explicit and str(use_ym) <= explicit[1]:
        return explicit[0]
    rule = OLD_SIGUNGU.get(str(sigungu)[:2])
    if rule and str(use_ym) <= rule[1]:
        return rule[0] + str(sigungu)[2:]
    return str(sigungu)


def file_codes(sigungu: str, bjdong: str, use_ym: str) -> tuple[str, str]:
    """(시·군·구, 법정동) the 건축HUB month file uses for our parcel codes: 화성 옛 법정동(2025-11분까지), else ``request_sigungu``."""
    old = HWASEONG_OLD_BJDONG.get(f"{sigungu}{bjdong}")
    if old and str(use_ym) <= HWASEONG_OLD_LAST_MONTH:
        return old[:5], old[5:]
    return request_sigungu(sigungu, use_ym), str(bjdong)


# 제공기관이 짧게 몰아서 실패함(2026-11-21: 같은 쪽을 다시 물으면 정상 · 503 · 빈 응답이 섞임). 4번 · 대기 합 12초로는 못 넘겨
# 달서 · 양산의 건물 에너지 단계가 멈춤 → 6번 · 대기 합 59초
RETRY_WAITS_S = (2, 4, 8, 15, 30)


def _request(session: Any, operation: str, params: dict[str, Any], attempts: int = len(RETRY_WAITS_S) + 1) -> tuple[list[dict[str, Any]], int]:
    for attempt in range(attempts):
        response = None
        try:
            response = session.get("molit-dong", operation, URL + operation, params)
            return parse_cached_response(session, response, parse_energy)
        except (ExternalError, ValueError) as exc:
            message = str(exc)
            code = message.split(":", 1)[0].strip()
            if code in AUTH_CODES or "인증 실패" in message:
                raise ExternalError("API 인증 실패: 건축HUB 에너지 활용승인과 DATA_GO_KR_SERVICE_KEY를 확인하세요") from None
            if code == "22" or "호출 제한" in message:
                raise ExternalError("건축HUB 일일 호출 한도 초과(22): 받은 페이지는 저장되므로 다음 날 이어서 받습니다") from None
            cached = response or getattr(exc, "asset", None)
            if code not in TRANSIENT_CODES and "외부 데이터 HTTP 5" not in message and "연결 실패" not in message:
                raise ExternalError(f"건축HUB 응답 오류: {message[:80]}") from None
            if isinstance(cached, dict) and hasattr(session, "forget"):
                session.forget(cached)
            if hasattr(session, "reset_connection"):
                session.reset_connection()  # the gateway pins a kept-alive connection to one backend node
            if attempt == attempts - 1:
                raise ExternalError(f"건축HUB 제공기관 일시 오류: {message[:60]}") from None
            time.sleep(RETRY_WAITS_S[min(attempt, len(RETRY_WAITS_S) - 1)])
    raise ExternalError("건축HUB 제공기관 일시 오류")


def _session(client: Any | None) -> Any:
    if client is not None:
        return client
    root = Path(os.getenv("DATA_DIR", "data")) / "cache" / "energy-dong"
    return CachedClient(root, min_interval=max(float(os.getenv("BUILDING_ENERGY_REQUEST_DELAY_MS", "200")) / 1000, 0))


def prefetch_energy(regions: list[dict[str, str]], year: int, *, flows: int | None = None, months: list[str] | None = None,
                    session_factory: Callable[[], Any] | None = None, service_key: str | None = None) -> tuple[int, int]:
    """Fill the disk cache with every 건축HUB energy page of ``regions`` × months × (전기, 가스) in parallel (2026-11-21).

    Each flow has its own CachedClient on the shared cache folder; ``collect_energy_all`` then reads the cached pages
    and writes the DB in one thread as before. Same-key measurement 2026-10-18: 2 flows 3.8 requests/s without 429,
    3 flows 429 → default 2. Failures are left to the sequential pass. Returns (pages fetched, failed)."""
    import queue
    import threading
    flows = int(flows or os.getenv("BUILDING_ENERGY_FLOWS", "2"))
    key = unquote((service_key or os.getenv("DATA_GO_KR_SERVICE_KEY", "")).strip())
    if not key or flows < 2 or not regions:
        return 0, 0
    months = months or [f"{year}{m:02d}" for m in range(1, 13)]
    make = session_factory or (lambda: _session(None))
    jobs: "queue.Queue[tuple[dict[str, str], str, str]]" = queue.Queue()
    for region in regions:
        for ym in months:
            for operation in OPERATIONS.values():
                jobs.put((region, ym, operation))
    done = [0, 0]
    lock = threading.Lock()

    def work() -> None:
        try:
            session = make()
        except Exception:  # noqa: BLE001 - no prefetch on this flow; the sequential pass still asks every page
            return
        while True:
            try:
                region, ym, operation = jobs.get_nowait()
            except queue.Empty:
                return
            page = 1
            while True:
                params = dict(serviceKey=key, sigunguCd=request_sigungu(region["sigunguCd"], ym), bjdongCd=region["bjdongCd"], bun="", ji="",
                              useYm=ym, numOfRows=PAGE, pageNo=page, _type="json")
                try:
                    rows, total = _request(session, operation, params)
                except Exception:  # noqa: BLE001 - the sequential pass asks again and records the failure
                    with lock:
                        done[1] += 1
                    break
                with lock:
                    done[0] += 1
                if not rows or page * PAGE >= total:
                    break
                page += 1

    threads = [threading.Thread(target=work, name=f"energy-prefetch-{i}", daemon=True) for i in range(flows)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return done[0], done[1]


def probe_year(db: Any, year: int, *, client: Any | None = None, service_key: str | None = None) -> int:
    """Parcels answered for one busy 법정동 in July of ``year`` (2 requests). 0 means not published."""
    from .official import register_regions
    key = unquote((service_key or os.getenv("DATA_GO_KR_SERVICE_KEY", "")).strip())
    if not key:
        raise ExternalError("API 인증 실패: DATA_GO_KR_SERVICE_KEY 미설정")
    regions = register_regions(db, "full")
    if not regions:
        raise ExternalError("법정동 코드가 없습니다. 지역코드 수집 필요")
    session = _session(client)
    # the 법정동 holding the most K-apt complexes answers for sure when the year is published
    from .kapt import ApartmentComplex
    counts = dict(db.execute(select(ApartmentComplex.bjd_code, func.count()).group_by(ApartmentComplex.bjd_code)).all())
    region = max(regions, key=lambda r: counts.get(f"{r['sigunguCd']}{r['bjdongCd']}", 0))
    total = 0
    for operation in OPERATIONS.values():
        _, found = _request(session, operation, dict(serviceKey=key, sigunguCd=request_sigungu(region["sigunguCd"], f"{year}07"),
                                                      bjdongCd=region["bjdongCd"], bun="", ji="", useYm=f"{year}07", numOfRows=PAGE, pageNo=1, _type="json"))
        total += found
    return total


def collect_energy_all(db: Any, year: int, progress: Callable[[float, str], None] | None = None, *,
                       client: Any | None = None, service_key: str | None = None, regions: list[dict[str, str]] | None = None,
                       months: list[str] | None = None) -> dict[str, Any]:
    """Every metered parcel of every 법정동 for the 12 months of ``year`` (electricity and gas)."""
    from .models import EnergyMonthly
    from .official import register_regions
    key = unquote((service_key or os.getenv("DATA_GO_KR_SERVICE_KEY", "")).strip())
    if not key:
        raise ExternalError("API 인증 실패: DATA_GO_KR_SERVICE_KEY 미설정")
    regions = regions if regions is not None else register_regions(db, "full")
    if not regions:
        raise ExternalError("법정동 코드가 없습니다. 지역코드 수집 필요")
    months = months or [f"{year}{m:02d}" for m in range(1, 13)]
    session = _session(client)
    stats = {"requests": 0, "rows": 0, "inserted": 0, "updated": 0, "regions": len(regions)}
    total_steps = max(1, len(regions) * len(months))
    step = 0
    for region in regions:
        sg, bd = region["sigunguCd"], region["bjdongCd"]
        existing: dict[tuple[str, str, str, str, str], tuple[int, float | None, str]] = {
            (r.lot_type or "0", r.bun, r.ji, r.use_ym, r.energy_type): (r.id, r.usage_kwh, r.source)
            for r in db.execute(select(EnergyMonthly.id, EnergyMonthly.lot_type, EnergyMonthly.bun, EnergyMonthly.ji, EnergyMonthly.use_ym,
                                       EnergyMonthly.energy_type, EnergyMonthly.usage_kwh, EnergyMonthly.source).where(
                EnergyMonthly.sigungu_code == sg, EnergyMonthly.bjdong_code == bd, EnergyMonthly.use_ym.in_(months)))
        }
        for ym in months:
            step += 1
            if progress:
                progress((step - 1) / total_steps, f"{region.get('name') or sg + bd} {ym[:4]}-{ym[4:]} ({step}/{total_steps})")
            answered: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
            for energy_type, operation in OPERATIONS.items():
                page = 1
                while True:
                    params = dict(serviceKey=key, sigunguCd=request_sigungu(sg, ym), bjdongCd=bd, bun="", ji="", useYm=ym, numOfRows=PAGE, pageNo=page, _type="json")
                    rows, total = _request(session, operation, params)
                    stats["requests"] += 1
                    for raw in rows:
                        lot = str(raw.get("platGbCd") or "0").strip() or "0"
                        bun, ji = str(raw.get("bun") or "0").zfill(4)[-4:], str(raw.get("ji") or "0").zfill(4)[-4:]
                        key_ = (lot, bun, ji, str(raw.get("useYm") or ym), energy_type)
                        value = raw.get("usage_kwh")
                        stats["rows"] += 1
                        item = answered.setdefault(key_, {"value": None, "rows": 0, "record": {k: v for k, v in raw.items() if k in ("platPlc", "newPlatPlc", "useQty")}})
                        item["rows"] += 1
                        if value is not None:
                            # the same 지번 listed twice (e.g. two road addresses) is one parcel: add them
                            item["value"] = (item["value"] or 0.0) + value
                    if not rows or page * PAGE >= total:
                        break
                    page += 1
            new_rows: list[dict[str, Any]] = []
            for key_, item in answered.items():
                lot, bun, ji, use_ym, energy_type = key_
                value, record = item["value"], dict(item["record"])
                if item["rows"] > 1:
                    record["merged_rows"] = item["rows"]
                if key_ in existing:
                    row_id, old_value, old_source = existing[key_]
                    if old_value != value or old_source != HUB:
                        row = db.get(EnergyMonthly, row_id)
                        merged = dict(row.raw_record or {}, **record)
                        if old_source != HUB and old_value is not None:
                            merged.update(replaced_source=old_source, replaced_usage_kwh=old_value)
                        row.source, row.usage_kwh, row.raw_record = HUB, value, merged
                        existing[key_] = (row_id, value, HUB)
                        stats["updated"] += 1
                    continue
                new_rows.append(dict(source=HUB, sigungu_code=sg, bjdong_code=bd, lot_type=lot, bun=bun, ji=ji, use_ym=use_ym,
                                     energy_type=energy_type, usage_kwh=value, raw_record=record))
            if new_rows:
                db.execute(insert(EnergyMonthly), new_rows)
                stats["inserted"] += len(new_rows)
            db.commit()
    if progress:
        progress(1.0, f"{year}년 {len(regions)}개 법정동 완료")
    # parcels first metered this year may be missing from the cadastral snapshot: place them by their 본번
    stats["placed_by_main_lot"] = place_missing_parcels(db, sorted({region["sigunguCd"] for region in regions}))["placed"]
    _GRID_CACHE.clear()
    return stats


def year_complete(year: int) -> bool:
    """Whether the city-wide collection of ``year`` has finished (history progress says DONE).

    The progress file is not in the database: a data bundle carries it as ``collection-progress.json`` and
    ImportBundle writes it back, otherwise the same rows would read as 잠정값 on another PC."""
    import json
    path = Path(os.getenv("DATA_DIR", "data")) / "ops" / "history-progress.json"
    try:
        item = json.loads(path.read_text(encoding="utf-8-sig"))["items"].get(f"energy:{year}") or {}
    except (OSError, ValueError, KeyError):
        return False
    return item.get("status") == "DONE" and item.get("scope") == "all_parcels"



def region_year_complete(db: Any, region: str | None, year: int) -> bool:
    """Whether ``year`` of 건축HUB is fully collected for one study region.

    The city-wide progress file (``year_complete``) belongs to the original study area (전주, DEFAULT_REGION).
    Another prepared region counts a year as finished only when its own collection said so: the analysis year of
    its 지역 준비 step (``study_regions.datasets.building_energy``) or a year finished by ``region-energy-history``
    (``datasets.energy_years``). A year the daily quota cut off half way stays 잠정값 instead of reading as a whole year.
    Both live in the database, so a data bundle carries them."""
    from .regions import DEFAULT_REGION, StudyRegion
    if not region or region == DEFAULT_REGION:
        return year_complete(year)
    try:
        study = db.get(StudyRegion, region)
    except Exception:  # noqa: BLE001 - table not created yet
        db.rollback()
        study = None
    if study is None:
        return False
    datasets = study.datasets or {}
    step = datasets.get("building_energy") or {}
    if step.get("status") == "DONE":
        step_year = step.get("year")
        if step_year is None:  # recorded before the step kept its year: "2025년 법정동·리 …"
            match = re.match(r"(\d{4})년", str(step.get("message") or ""))
            step_year = int(match.group(1)) if match else None
        if step_year == year:
            return True
    return (datasets.get("energy_years") or {}).get(str(year)) == "DONE"

# --------------------------------------------------------------------------- grid aggregates
# (year, cells) -> (row count of the cells' 시·군·구 that year, per-grid values). Cells = one study region's grids
# (None = every parcel): a region's map no longer reads the whole country, and collecting another region does
# not change its row count, so its cache stays valid while other regions are being collected.
_GRID_CACHE: dict[tuple[int, Any], tuple[tuple[int, int], dict[str, dict[str, Any]]]] = {}
_PARCEL_GRID: dict[Any, tuple[str, dict[str, str]]] = {}
_CACHE_SLOTS = 12
# The row count behind a cached year is checked at most every RECHECK_S seconds (the count itself took 0.6 s
# for 전주 and was paid by every map, year change and detail panel). New rows show up within that time.
RECHECK_S = float(os.getenv("DSS_CACHE_RECHECK_S", "30"))
_CHECKED: dict[tuple[int, Any], float] = {}
# 2026-12-03 (finals stage 1): the per-grid values of a year are also kept on disk (DATA_DIR/cache/grid-energy), so the
# first map · area analysis after an api restart does not re-read the region's 건축HUB rows of every year from the hard
# disk (전주 송천1동: 22 of 32 s waited on the database). A kept year is used only when nothing behind it changed: the
# row-change counters (pg_stat_user_tables, as for the parcel map) of the three tables it is computed from. Any insert,
# update or delete there — any region — re-reads it once; a database crash resets the counters, which also only re-reads.
GRID_ENERGY_TABLES = ("energy_monthly", "parcel_grid", "building_register")


def _grid_energy_disk(key: tuple[int, Any]) -> Path | None:
    root = os.getenv("DATA_DIR")
    if not root or os.getenv("PYTEST_CURRENT_TEST"):
        return None
    import hashlib
    year, cells = key
    name = "all" if cells is None else hashlib.sha256(",".join(sorted(cells)).encode()).hexdigest()[:16]
    return Path(root) / "cache" / "grid-energy" / f"{int(year)}_{name}.json"


# The code that turns the rows into the values (accuracy re-check, 2026-12-03): the disk copy outlives the api image, so a
# release that changes a rule here (MIN_KWH_PER_M2, complete-year tests, the register's floor-area keys) must not be served
# the values of the old rule. Any change to these files makes every copy unused once.
_GRID_ENERGY_CODE = ("energy_parcels.py", "grid_metrics.py", "official.py", "domain.py")


def _code_fingerprint() -> str:
    import hashlib
    digest = hashlib.sha256()
    for name in _GRID_ENERGY_CODE:
        digest.update((Path(__file__).with_name(name)).read_bytes())
    return digest.hexdigest()[:16]


_GRID_ENERGY_CODE_ID: list[str] = []


def _grid_energy_signal(db: Any) -> str | None:
    """The code fingerprint and the tables' row-change counters on PostgreSQL; None elsewhere (no disk copy is used then)."""
    from .data_stamp import table_stamp
    stamp = table_stamp(db, GRID_ENERGY_TABLES)
    if stamp is None:
        return None
    try:
        if not _GRID_ENERGY_CODE_ID:
            _GRID_ENERGY_CODE_ID.append(_code_fingerprint())
    except OSError:
        return None  # the source cannot be read: no disk copy
    return "code:" + _GRID_ENERGY_CODE_ID[0] + ";" + stamp


def _grid_energy_load(db: Any, key: tuple[int, Any]) -> tuple[str | None, tuple[tuple[int, int], dict[str, dict[str, Any]]] | None]:
    """(signal, kept entry when its signal is the current one)."""
    import json
    path = _grid_energy_disk(key)
    if path is None:
        return None, None
    signal = _grid_energy_signal(db)
    if signal is None:
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("signal") == signal:
            return signal, (tuple(data["stamp"]), data["value"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return signal, None


def _grid_energy_save(key: tuple[int, Any], signal: str | None, entry: tuple[tuple[int, int], dict[str, dict[str, Any]]]) -> None:
    import json
    path = _grid_energy_disk(key)
    if path is None or signal is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"signal": signal, "at": time.time(), "stamp": list(entry[0]), "value": entry[1]}), encoding="utf-8")
        tmp.replace(path)
    except (OSError, TypeError, ValueError):
        pass


VWORLD_ADDRESS_URL = "https://api.vworld.kr/req/address"


def _clean_address(address: str | None) -> str | None:
    """'전라북도 전주시 완산구 쑥고개로 356-1 (효자동2가)' → '전북특별자치도 전주시 완산구 쑥고개로 356-1'; None when it ends without a number."""
    if not address:
        return None
    cleaned = re.sub(r"\s*\(.*?\)", "", address).replace("전라북도", "전북특별자치도").strip()
    return cleaned if cleaned and any(ch.isdigit() for ch in cleaned.split()[-1]) else None


def place_by_address(db: Any, sigungu_codes: list[str], *, client: Any | None = None, api_key: str | None = None) -> dict[str, int]:
    """Metered parcels still without a grid (not in the cadastral layer, no 본번 sibling) → VWorld 주소 API point → grid.

    The 건축HUB row keeps the address the provider sent (도로명 ``newPlatPlc``, 지번 ``platPlc``); the point of
    that address is placed in the analysis cell holding it (``method = VWORLD_ROAD_ADDRESS / VWORLD_PARCEL_ADDRESS``).
    Old 지번 that no current address service knows stay unplaced (전주 10/14: 42 of 119 found)."""
    from .models import EnergyMonthly as EnergyMonthly_
    from .settings import offline_mode
    stats = {"missing": 0, "placed": 0, "not_found": 0, "requests": 0}
    key = (api_key or os.getenv("VWORLD_API_KEY", "")).strip()
    if not key or offline_mode():
        return stats
    session = client or CachedClient(Path(os.getenv("DATA_DIR", "data")) / "cache" / "vworld-address", min_interval=0.3)
    keys: dict[str, tuple[str, str, str, str, str]] = {}
    for sg, bd, lot, bun, ji in db.execute(select(EnergyMonthly_.sigungu_code, EnergyMonthly_.bjdong_code, EnergyMonthly_.lot_type, EnergyMonthly_.bun,
                                                  EnergyMonthly_.ji).where(EnergyMonthly_.source == HUB, EnergyMonthly_.sigungu_code.in_(list(sigungu_codes))).distinct()):
        keys[parcel_pnu(sg, bd, lot, bun, ji)] = (sg, bd, lot, bun, ji)
    pnus = sorted(keys)
    known: set[str] = set()
    for start in range(0, len(pnus), 2000):
        known.update(db.scalars(select(ParcelGrid.pnu).where(ParcelGrid.pnu.in_(pnus[start:start + 2000]))))
    missing = [pnu for pnu in pnus if pnu not in known]
    stats["missing"] = len(missing)
    addresses: dict[str, tuple[str | None, str | None]] = {}
    for pnu in missing:
        sg, bd, lot, bun, ji = keys[pnu]
        road = parcel = None
        for record in db.scalars(select(EnergyMonthly_.raw_record).where(
                EnergyMonthly_.sigungu_code == sg, EnergyMonthly_.bjdong_code == bd, EnergyMonthly_.lot_type == lot, EnergyMonthly_.bun == bun,
                EnergyMonthly_.ji == ji, EnergyMonthly_.source == HUB).limit(24)):
            road, parcel = road or (record or {}).get("newPlatPlc"), parcel or (record or {}).get("platPlc")
        addresses[pnu] = (road, parcel)
    for pnu in missing:
        road, parcel = addresses[pnu]
        point = None
        for kind, address in (("ROAD", _clean_address(road)), ("PARCEL", _clean_address(parcel))):
            if not address:
                continue
            params = {"service": "address", "request": "getcoord", "version": "2.0", "crs": "epsg:5179", "address": address, "refine": "true",
                      "simple": "false", "format": "json", "type": kind, "key": key}
            stats["requests"] += 1
            try:
                import json
                body = json.loads(session.get("VWorld-address", f"getcoord-{kind}-{address}", VWORLD_ADDRESS_URL, params)["body"].decode("utf-8-sig"))
            except Exception:  # noqa: BLE001 - one failed lookup leaves that parcel unplaced, never guessed
                continue
            response = body.get("response", body)
            found = (response.get("result") or {}).get("point") if response.get("status") == "OK" else None
            if found:
                point = (kind, float(found["x"]), float(found["y"]))
                break
        grid = None
        if point:
            try:
                grid = db.execute(text("SELECT g.id FROM grid_500m g WHERE ST_Contains(g.geom, ST_SetSRID(ST_MakePoint(:x, :y), 5179)) LIMIT 1"),
                                  {"x": point[1], "y": point[2]}).scalar()
            except Exception:  # noqa: BLE001 - no PostGIS
                db.rollback()
        if not grid:
            stats["not_found"] += 1
            continue
        db.execute(insert(ParcelGrid), [{"pnu": pnu, "grid_id": grid, "method": f"VWORLD_{point[0]}_ADDRESS"}])
        db.commit()
        stats["placed"] += 1
    _GRID_CACHE.clear()
    _PARCEL_CHECKED.clear()  # 2026-12-03: the parcel map is re-counted on the next call (same process)
    return stats


def _cells_key(grid_ids: Any) -> Any:
    return None if grid_ids is None else frozenset(grid_ids)


# 2026-12-03: the parcel → grid map of a region (전주: 209k parcels) was counted through the grid index on every call
# after 30 s; with 4.6M parcels on a hard disk and the database held to 2 GB that took 47 s (seq scan) to 150 s (index,
# under load). On PostgreSQL the check is now the table's insert · update · delete counters (pg_stat_user_tables, one
# catalog row): they move within a second of any placement, from any process, and a crash resets them (which only
# re-reads once). Other engines (tests) still count the rows. The map is kept on disk across restarts
# (DATA_DIR/cache/parcel-grid/<key>.json) and re-read when the counters moved.
_PARCEL_CHECKED: dict[Any, float] = {}
PARCEL_GRID_RECHECK_S = float(os.getenv("DSS_PARCEL_GRID_RECHECK_S", "5"))  # the counters are asked at most this often


def _parcel_grid_disk(key: Any) -> Path | None:
    root = os.getenv("DATA_DIR")
    if not root or os.getenv("PYTEST_CURRENT_TEST"):
        return None
    import hashlib
    name = "all" if key is None else hashlib.sha256(",".join(sorted(key)).encode()).hexdigest()[:16]
    return Path(root) / "cache" / "parcel-grid" / f"{name}.json"


def _parcel_grid_signal(db: Any, key: Any) -> str | None:
    """What must be unchanged for a kept parcel map to be current: on PostgreSQL the table's row-change counters,
    elsewhere the row count of the asked cells. None: the table is not there."""
    try:
        from .data_stamp import table_stamp
        stamp = table_stamp(db, ("parcel_grid",))
        if stamp is not None:
            return "pg:" + stamp  # with the server's start time (accuracy re-check 2026-12-03): kept maps are read once more
        if key is None:
            return "n:" + str(db.scalar(select(func.count()).select_from(ParcelGrid)) or 0)
        ids = sorted(key)
        return "n:" + str(sum(db.scalar(select(func.count()).select_from(ParcelGrid).where(ParcelGrid.grid_id.in_(ids[i:i + 2000]))) or 0
                             for i in range(0, len(ids), 2000)))
    except Exception:  # noqa: BLE001 - table not created yet
        db.rollback()
        return None


def _parcel_grid(db: Any, grid_ids: Any = None) -> dict[str, str]:
    """PNU → grid, for the parcels inside ``grid_ids`` (None: all); re-read when the table's rows changed."""
    import json
    key = _cells_key(grid_ids)
    hit = _PARCEL_GRID.get(key)
    checked = _PARCEL_CHECKED.get(key)
    if hit is not None and checked is not None and time.monotonic() - checked < min(PARCEL_GRID_RECHECK_S, RECHECK_S):
        return hit[1]
    signal = _parcel_grid_signal(db, key)
    if signal is None:
        return hit[1] if hit is not None else {}
    path = _parcel_grid_disk(key)
    if hit is None and path is not None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("signal") == signal:
                hit = (signal, dict(data["value"]))
                _PARCEL_GRID[key] = hit
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if hit is None or hit[0] != signal:
        if key is None:
            value = dict(db.execute(select(ParcelGrid.pnu, ParcelGrid.grid_id)).all())
        else:
            ids = sorted(key)
            value = {}
            for i in range(0, len(ids), 2000):
                value.update(db.execute(select(ParcelGrid.pnu, ParcelGrid.grid_id).where(ParcelGrid.grid_id.in_(ids[i:i + 2000]))).all())
        if len(_PARCEL_GRID) >= _CACHE_SLOTS and key not in _PARCEL_GRID:
            _PARCEL_GRID.pop(next(iter(_PARCEL_GRID)))
        _PARCEL_GRID[key] = (signal, value)
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"signal": signal, "at": time.time(), "value": value}), encoding="utf-8")
                tmp.replace(path)
            except (OSError, TypeError, ValueError):
                pass
    _PARCEL_CHECKED[key] = time.monotonic()
    return _PARCEL_GRID[key][1]


REGISTER_AREA_TTL = 300.0  # seconds, the same five minutes as the area inputs (new register rows show up)
# then kept while the register is unchanged (2026-12-03 M5, data_stamp.StampedMemo)
from .data_stamp import StampedMemo  # noqa: E402
# a failed read (None) is not kept; a region whose register has no rows ({}) is (2026-12-03 accuracy-safe: it was re-read)
_REGISTER_AREA_CACHE = StampedMemo(("building_register",), REGISTER_AREA_TTL, slots=16, keep=lambda area: area is not None)


def _register_area(db: Any, sigungu_codes: Any = None) -> dict[str, float]:
    """PNU → cleaned 연면적 sum (건축물대장 표제부), for the parcels of ``sigungu_codes`` (None: all).

    2026-11-23 (speed): the area inputs call this once per year (6 times) with the same codes and it read the whole
    register of the region each time (26 of 38 s for 수원's first analysis). The areas do not depend on the year, so one
    read is kept for REGISTER_AREA_TTL, then while the register is unchanged."""
    return _register_area_or_none(db, sigungu_codes) or {}


def _register_area_or_none(db: Any, sigungu_codes: Any = None) -> dict[str, float] | None:
    """As ``_register_area``, None when the register could not be read (callers that keep results apart from failures)."""
    key = None if sigungu_codes is None else tuple(sorted(sigungu_codes))
    return _REGISTER_AREA_CACHE.get(db, key, lambda: _read_register_area(db, sigungu_codes))


def _read_register_area(db: Any, sigungu_codes: Any = None) -> dict[str, float] | None:
    try:
        from .official import BuildingRegister, register_areas, register_attributes
        area: dict[str, float] = {}
        query = select(BuildingRegister.parcel_code, register_attributes(db))  # only the floor-area keys (2026-11-24)
        if sigungu_codes is not None:
            if not sigungu_codes:
                return {}
            # substr, not a range ending in "~": under the server's locale collation symbols sort before digits,
            # and the range matched nothing (10/14 deploy: every grid lost its 건물 전체 전력 원단위)
            codes = sorted(sigungu_codes)
            query = query.where(func.substr(BuildingRegister.parcel_code, 1, 5).in_(codes))
            # 2026-12-03: substr() alone cannot use the parcel_code index, so the whole register (5M rows, 10 GB on the
            # PC's hard disk) was read every five minutes. A digit-only range per code ('52111' ≤ pnu < '52112') is
            # answered by the index under any collation (digits order the same way everywhere; the 10/14 range failed
            # on a '~' symbol); the substr() filter above still decides which rows count, so the rows are unchanged.
            from sqlalchemy import and_, or_
            ranges = [and_(BuildingRegister.parcel_code >= code, BuildingRegister.parcel_code < str(int(code) + 1).zfill(len(code)))
                      for code in codes if code.isdigit()]
            if ranges and len(ranges) == len(codes):
                query = query.where(or_(*ranges))
        for pnu, attrs in db.execute(query):
            gfa = register_areas(attrs or {})[0]
            if gfa:
                area[pnu] = area.get(pnu, 0.0) + gfa
        return area
    except Exception:  # noqa: BLE001
        db.rollback()
        return None  # failed read: _register_area gives {} as before, the memo and the disk copy do not keep it


def summarize_parcels(parcels: list[dict[str, Any]], grid_of: dict[str, str], area_of: dict[str, float]) -> dict[str, dict[str, Any]]:
    """parcels: {pnu, energy_type, months, kwh} per parcel-year → per-grid all-building energy.

    Totals use parcels whose rows cover the whole year (all 12 months, or for gas every month but
    summer months billed with the next one: ``annual_complete``; ``month_list`` gives the months, else
    ``months`` must be 12); the intensity uses those of them with a register floor area and a plausible
    2~1,500 kWh/m²·년.
    """
    out: dict[str, dict[str, Any]] = {}
    for p in parcels:
        grid_id = grid_of.get(p["pnu"])
        if not grid_id:
            continue
        item = out.setdefault(grid_id, {"parcels": set(), "ELECTRICITY": {"complete": 0, "kwh": 0.0}, "GAS": {"complete": 0, "kwh": 0.0},
                                        "area_parcels": 0, "area_m2": 0.0, "area_kwh": 0.0, "suspect": 0, "by_parcel": {},
                                        "area_pnus": set(), "gas_by_parcel": {}})
        item["parcels"].add(p["pnu"])
        target = item[p["energy_type"]]
        month_list = p.get("month_list")
        complete = annual_complete(p["energy_type"], month_list) if month_list is not None else p["months"] >= 12
        if not complete or p["kwh"] is None:
            continue
        target["complete"] += 1
        if month_list is not None and bimonthly_only(p["energy_type"], month_list):
            item["bimonthly"] = item.get("bimonthly", 0) + 1
        target["kwh"] += p["kwh"]
        if p["energy_type"] == "GAS":
            item["gas_by_parcel"][p["pnu"]] = p["kwh"]
        if p["energy_type"] == "ELECTRICITY":
            item["by_parcel"][p["pnu"]] = p["kwh"]
            area = area_of.get(p["pnu"])
            if area:
                ratio = p["kwh"] / area
                if MIN_KWH_PER_M2 <= ratio <= MAX_KWH_PER_M2:
                    item["area_parcels"] += 1
                    item["area_m2"] += area
                    item["area_kwh"] += p["kwh"]
                    item["area_pnus"].add(p["pnu"])
                else:
                    item["suspect"] += 1
    result: dict[str, dict[str, Any]] = {}
    for grid_id, item in out.items():
        e, g = item["ELECTRICITY"], item["GAS"]
        result[grid_id] = {
            "parcels": len(item["parcels"]),
            "electricity_complete": e["complete"], "electricity_kwh": round(e["kwh"], 1) if e["complete"] else None,
            "gas_complete": g["complete"], "gas_kwh": round(g["kwh"], 1) if g["complete"] else None,
            "gas_bimonthly": item.get("bimonthly", 0),
            "area_parcels": item["area_parcels"], "area_m2": round(item["area_m2"], 1) if item["area_parcels"] else None,
            "kwh_per_m2": round(item["area_kwh"] / item["area_m2"], 2) if item["area_parcels"] else None,
            "area_gas_kwh": round(sum(item["gas_by_parcel"].get(p, 0.0) for p in item["area_pnus"]), 1),
            "suspect": item["suspect"],
            # 12-month electricity per parcel: lets an area compare the same parcels across years (not serialised by map_properties)
            "electricity_by_parcel": item["by_parcel"],
        }
    return result


def grid_building_energy(db: Any, year: int, grid_ids: Any = None) -> dict[str, dict[str, Any]]:
    """Per-grid all-building energy for ``year``: every metered parcel placed in a cell of ``grid_ids``
    (one study region; None = every cell). Same values as the whole-country computation for those cells,
    because a cell's parcels are taken whatever their 시·군·구. Cached per (year, cells) and checked against that scope's
    건축HUB row count and its number of placed parcels (place-parcels adds cells without new 건축HUB rows)."""
    from .models import EnergyMonthly
    lo, hi = f"{year}01", f"{year}12"
    key = (year, _cells_key(grid_ids))
    hit = _GRID_CACHE.get(key)
    if hit is not None and time.monotonic() - _CHECKED.get(key, 0.0) < RECHECK_S:
        return hit[1]  # the row count was checked moments ago (the map and its detail panel ask together)
    signal = None
    if hit is None:
        # first call in this process: a disk copy whose tables have not changed since is the same value
        signal, kept = _grid_energy_load(db, key)
        if kept is not None:
            if len(_GRID_CACHE) >= _CACHE_SLOTS and key not in _GRID_CACHE:
                _GRID_CACHE.pop(next(iter(_GRID_CACHE)))
            _GRID_CACHE[key] = kept
            _CHECKED[key] = time.monotonic()
            return kept[1]
    grid_of = _parcel_grid(db, grid_ids)
    if not grid_of:
        return {}
    sigungu = None if grid_ids is None else sorted({pnu[:5] for pnu in grid_of})
    within = (EnergyMonthly.use_ym.between(lo, hi), EnergyMonthly.source == HUB)
    if sigungu is not None:
        within = (*within, EnergyMonthly.sigungu_code.in_(sigungu))
    count = db.scalar(select(func.count()).select_from(EnergyMonthly).where(*within)) or 0
    if not count:
        return {}
    stamp = (count, len(grid_of))
    hit = _GRID_CACHE.get(key)
    if hit is None or hit[0] != stamp:
        if signal is None and _grid_energy_disk(key) is not None:
            signal = _grid_energy_signal(db)
        # the months themselves (not only their count): gas billed bi-monthly in summer skips a month
        agg = func.array_agg if db.get_bind().dialect.name == "postgresql" else func.group_concat
        rows = db.execute(
            select(EnergyMonthly.sigungu_code, EnergyMonthly.bjdong_code, EnergyMonthly.lot_type, EnergyMonthly.bun, EnergyMonthly.ji,
                   EnergyMonthly.energy_type, agg(EnergyMonthly.use_ym), func.sum(EnergyMonthly.usage_kwh))
            .where(*within, EnergyMonthly.usage_kwh.is_not(None))
            .group_by(EnergyMonthly.sigungu_code, EnergyMonthly.bjdong_code, EnergyMonthly.lot_type, EnergyMonthly.bun, EnergyMonthly.ji, EnergyMonthly.energy_type)
        ).all()
        parcels = []
        for sg, bd, lot, bun, ji, et, yms, kwh in rows:
            pnu = parcel_pnu(sg, bd, lot, bun, ji)
            if pnu not in grid_of:
                continue
            month_list = sorted(set(yms.split(",") if isinstance(yms, str) else yms))
            parcels.append({"pnu": pnu, "energy_type": et, "months": len(month_list), "month_list": month_list,
                            "kwh": float(kwh) if kwh is not None else None})
        if len(_GRID_CACHE) >= _CACHE_SLOTS and key not in _GRID_CACHE:
            _GRID_CACHE.pop(next(iter(_GRID_CACHE)))
        area_of = _register_area_or_none(db, sigungu)
        _GRID_CACHE[key] = (stamp, summarize_parcels(parcels, grid_of, area_of or {}))
        # the signal read before the rows: a change during the read leaves an older signal, so the copy is not used.
        # Not kept on disk when the register could not be read: the cells' floor areas would stay empty across restarts
        # (accuracy re-check 2026-12-03); a region without register rows is kept (nothing failed)
        if area_of is not None:
            _grid_energy_save(key, signal, _GRID_CACHE[key])
    _CHECKED[key] = time.monotonic()
    return _GRID_CACHE[key][1]


def map_properties(item: dict[str, Any] | None, factor: float | None) -> dict[str, Any]:
    if not item:
        return {"bldg_parcels": None, "bldg_electricity_kwh": None, "bldg_gas_kwh": None, "bldg_electricity_complete": None,
                "bldg_gas_complete": None, "bldg_area_m2": None, "bldg_area_parcels": None, "bldg_kwh_per_m2": None,
                "bldg_carbon_t": None, "bldg_gas_carbon_t": None, "bldg_suspect": None, "bldg_gas_bimonthly": None}
    from .emissions import GAS_FACTOR  # GIR 승인 국가 고유 계수, docs/DATA_STANDARD.md 5.5
    kwh = item["electricity_kwh"]
    gas = item["gas_kwh"]
    return {"bldg_parcels": item["parcels"], "bldg_electricity_kwh": kwh, "bldg_gas_kwh": item["gas_kwh"],
            "bldg_electricity_complete": item["electricity_complete"], "bldg_gas_complete": item["gas_complete"],
            "bldg_area_m2": item["area_m2"], "bldg_area_parcels": item["area_parcels"], "bldg_kwh_per_m2": item["kwh_per_m2"],
            "bldg_carbon_t": round(kwh * factor / 1000, 1) if kwh is not None and factor else None,
            "bldg_gas_carbon_t": round(gas * GAS_FACTOR / 1000, 1) if gas is not None else None, "bldg_suspect": item["suspect"],
            "bldg_gas_bimonthly": item.get("gas_bimonthly", 0)}
