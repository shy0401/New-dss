# 2026-12-03 본선 유지보수 2단계: 시작 준비 · 계수 조회 · 캐시 도장 한 곳으로, 보고서 시간 한도(값 그대로)
- 관련: 가지 `refactor/finals-maintenance`(main eac7a65에서), 본선 내부 개선 설계(PC `project/working/finals/본선_내부개선_설계_2026-12-03.md`) 2단계 M1~M5 · M7 · S5, 앞 단계 [본선 속도 1단계](2026-12-03-finals-speed-stage1.md)
- 바뀐 파일: 새 `backend/app/{bootstrap,data_stamp,budget}.py`, `backend/ruff.toml`; `main.py` · `cli.py`(시작 준비), `emissions.py` · `service.py` · `area.py`(계수 조회), `national_map.py` · `province_map.py`(같은 함수), `team_grid.py` · `team_model.py`(상수 · 상태 기억 · 시간 한도), `energy_parcels.py` · `service.py` · `sgis_grid500.py`(캐시), `area_report.py`(시간 한도), `collectors.py` · `regions.py` · `reporting.py` · `estimates.py` · `model_service.py`(안 쓰는 코드), `.github/workflows/tests.yml`(린트 경고 단계), 시험 `backend/tests/{conftest,test_bootstrap,test_data_stamp,test_budget,test_emissions_rule,test_team_model}.py`
- 계기: 설계 점검(12-03)의 유지보수 항목. 같은 일을 하는 코드가 여러 벌이라 한쪽만 고치면 어긋날 곳들

## 무엇을 바꿨나
| 항목 | 비포 | 애프터 | 값 |
|---|---|---|---|
| M1 시작 준비 | API 시작(`main.lifespan`)과 명령(`cli.init_tables`, `ops`가 같이 씀)이 확장 · 표 · 마이그레이션 · 가스 계수를 따로. 표 모듈 목록 둘(`reporting`은 어느 목록에도 없어 명령만 돌린 새 DB에는 보고서 표가 빠질 수 있었음). `collect_factors`가 실패하면 API가 안 뜸 | `bootstrap.init_schema()` · `ensure_gas_factor_quietly()` 하나, 표 모듈 목록 하나(+`reporting`). 계수 읽기 실패는 경고만 남기고 저장된 계수로 계속 | 같음 |
| M2 배출계수 조회 | 연도 규칙 `service.factors_for`, area의 "최신 계수 모든 해 적용" 반복문, 세션 없는 `ELECTRICITY_SCHEDULE`이 세 파일에 | 세 규칙을 `emissions.py` 한 곳에(`factors_for` · `latest_factors` · `electricity_factor_for_year`), `service.factors_for`는 그대로 불러 씀 | 같음 |
| M2 0.4541 항목 | 일정 표에 남아 "안 쓰는 항목"으로 보임 | 그대로 두고 까닭을 주석에: DB에 그 공표 행이 있고(어느 해에도 뽑히지 않음) 기준 점검이 이 표와 DB를 해마다 대조 | 같음 |
| M3 같은 함수 | `_num`(전국 · 시도 지도), `change_pct`(전국 지도 · SGIS 500m)가 글자까지 같은 두 벌 | 한 벌씩 | 같음 |
| M3 이름만 같은 함수 | `zeb_grade` 두 벌(20% 미만: 감축 사다리 None / 비교 화면 "등급 기준(20%) 미만"), `change_pct`(온실가스 통계는 분모 > 0, 인구 · 가구는 두 해 모두 20 이상) | 그대로 둠. 둘 다 쓰임이 달라 일부러 다름(ZEB 구간표는 이미 하나, 11-24). 바꾸면 화면 문구 · 값이 달라짐 | 같음 |
| M4 박힌 숫자 | `team_grid.SNAPSHOT`(안 쓰임), 변화 모델 성능 `ACCURACY`가 문서와 따로 | `SNAPSHOT` 삭제. `ACCURACY`는 코드에 두되(api 이미지에는 backend/만) 개발 단위 두 줄을 `docs/TEAM_DATASET.md` 7.3 표와 시험으로 대조. `MODEL_NAME`은 7차 인계 점수 파일의 이름이라 그대로 | 같음 |
| M5 캐시 도장 | 표 변경 계수(`pg_stat_user_tables`) 읽기가 두 곳에 따로, 5분짜리 기억 넷(건축물대장 연면적 · 단지 원단위 행 · 단지 목록 · SGIS 500m 범위)은 자료가 그대로여도 5분마다 다시 읽음 | `data_stamp.table_stamp` 하나 + `StampedMemo`: 5분 안은 전처럼, 그 뒤에는 표가 그대로인 동안 이어 씀(5초에 한 번 확인). 수집 중(표가 계속 바뀜)에는 전처럼 5분마다 | 같음(새 자료가 보이는 시간도 같음) |
| S5 보고서 시간 한도 | 팀 변화 모델(최대 230초)과 요약 모델(180초)을 이어 불러 nginx 240초를 넘을 수 있었음. 팀 모델 `/status`를 한 요청에 2~3번 | 보고서 한 건에 200초(`budget.time_budget`). 바깥 호출은 남은 시간만 기다리고, 요약할 시간이 20초 안 남으면 근거 문장 서식으로(TEMPLATE_FALLBACK, 까닭 표시), 변화 모델은 그 절만 "시간 초과". `/status`는 5초 기억 | 시간 안이면 같음 |
| M7 | 안 쓰는 함수 3개(`collectors.energy_candidates` · `regions.sgis_prefixes` · `reporting._zones`), 안 쓰는 변수 2개 | 삭제. `backend/ruff.toml`(오류 잡는 규칙 F · E9) + CI 린트 단계(막지 않음). 남은 경고 36개(대부분 안 쓰는 import) | 같음 |

- 하지 않은 것: M6(팀 모델 서비스가 팀 내부 함수를 씀)은 3단계에서. 37개 캐시 전체 이전은 하지 않음(지역 입력 `area._INPUTS`처럼 읽는 표가 많은 캐시는 표 하나만 빠져도 낡은 값이 나와, 원본 표가 분명한 넷만 옮김)
- 화면 쪽 계수 사본(팀원 몫, 손대지 않음): `frontend/src/lib/mapMetrics.ts` 35 · 147 · 148 · 201 · 202줄, `pages/AnalysisPage.tsx` 81줄, `pages/GuidePage.tsx` 147 · 194줄(시험 파일 제외)

## 확인
- api 이미지를 다시 빌드해 새 시작 준비로 켬(12-03 22:04): 11초 만에 healthy, 시작 로그에 오류 없음
- 기준 측정(`scripts/finals_baseline.py`, api를 다시 켜고 두 번): main a3903ba 측정과 **결과 해시 44/44 같음**(두 번 모두). 첫 요청 시간은 1단계 그대로(묶음 평가 2.0~3.0초, 보고서 5.1~7.7초, 지도 2.4~4.6초), api 컨테이너 최고 메모리 624~640 MB
- 고정 사례 25개(`verify-cases`): 0단계 결과 파일과 확인 시각만 빼고 같음
- 시험 전체(작업용 컨테이너, `deploy/` · `docs/` 붙임): **832 통과 · 0 실패 · 2 건너뜀**(1단계 815 → 새 시험 17개: 시작 준비 3 · 계수 조회 1 · 캐시 도장 4 · 시간 한도 5 · 성능 숫자 대조 1 등)
- ruff(0.8.4, `backend/ruff.toml`): 오류(정의 안 된 이름 · 문법) 0, 경고 36(안 쓰는 import 34 · 시험 파일 재정의 1 · 안 쓰는 예외 변수 1)
