# 2026-12-03 화면마다 건물 에너지 표 전체를 읽던 계산 정리(기본 지역 전주 중심)
- 관련: 브랜치 `feat/dark-analytics-ui-redesign`, [자료 품질 점수](2026-12-03-quality-single-flight.md), [화면 서버 api 주소](2026-12-03-frontend-proxy-dns.md)
- 바뀐 파일: `backend/app/service.py`(`regional_energy_stats`, `_pooled_rows`), `backend/app/main.py`(`grid_energy_properties`, 단계별 시간 기록 `_report_laps`), `backend/app/area.py`(`load_inputs`, `/api/areas/options`), `backend/app/model_service.py`(`model_rows`), `backend/app/validation.py`(`region_validation`), `backend/app/national_map.py`(`_observation_counts`), `backend/app/energy_parcels.py`(`_parcel_grid`, `_read_register_area`), `backend/app/estimates.py`(`_register_first_year`), 시험 `backend/tests/{test_dashboard_regional_cache,test_national_map,test_energy_parcels}.py`
- main과 합칠 때(12-03 18:00, #133까지): 기본 지역 행 조건은 main의 11-24 수정(`legal_clause`가 전주 자기 코드 `IN ('52111','52113')`, 기록 2026-11-24-screen-speed.md)을 그대로 두고, 이 브랜치의 "표에 있는 코드 목록" 방식(`own_legal`)은 뺐다. 두 방식 모두 `NOT IN` 전체 읽기를 없애며, main 쪽이 더 단순하고 전주 행만 센다
- 계기: 화면을 다시 지은 뒤 대시보드 · 지도 · 지역 시뮬레이션 · 모델 화면의 요청이 240초를 넘겨 504 · 500이 났다. 사용자 보고(12-03 14:06): "데이터를 불러오는 중입니다가 너무 오래 걸리고 504가 뜬다"

## 무엇을 봤나(12-03 12:44~14:00, 작업 실행기로 DB를 직접 봄)
| 확인한 것 | 결과 |
|---|---|
| `energy_monthly` | 약 2,428만 행, 12 GB(F: 하드디스크). DB 컨테이너 메모리 한도 2 GB(공유 버퍼 128 MB) |
| 기본 지역(전주) 행 조건 | `sigungu_code NOT IN (다른 지역 코드)`: 다른 지역이 가져가지 않은 모든 행(전국 건축HUB 대량 수집 이후 표의 대부분). 색인으로 좁히지 못해 표 전체를 디스크에서 읽음 |
| 대시보드 한 번 | 지역 월별 합 · 행 수 · 격자 연결 행 수(각각 표 전체 읽기) → 4~10분, DB 백엔드가 두 번 비정상 종료(`exited with exit code 2`, 13:30 · 13:39, 원인 미확인) |
| 지도(`/api/map`) | 연도의 격자 연결 행 전체를 ORM 객체로 읽은 뒤 전주 격자만 씀 |
| 지역 시뮬레이션 입력(`load_inputs`) · 모델(`model_rows`) · 공식 통계 대조(`validation`) · 공동주택 평균 원단위(`_pooled_rows`) | 같은 조건으로 표 전체 읽기 |
| 전국 지도(`national_map.dynamic`) | 지역별 관측 수 두 GROUP BY를 1분마다 다시 셈(표 전체) |
| 시작 때 미리 계산 | 위 계산들이 한꺼번에 돌아 디스크를 나눠 씀 |
| 2026-10~11 측정 | 표 1천만 행 · DB 메모리 한도 없음: 대시보드 수 초, 지역 입력 적재 10초 |

## 무엇을 바꿨나
| 항목 | 비포 | 애프터 | 값 |
|---|---|---|---|
| 기본 지역 행 조건(`legal_clause`) | `NOT IN (다른 지역 코드)` | (이 브랜치에서 잠시: 표에 있는 코드 목록 `IN`, 151개) → 병합 뒤 main의 11-24 방식: 전주 자기 코드 `IN ('52111','52113')` | 전주 행만(전국 대량 수집 뒤 전주 범위에 섞여 들어간 다른 시군구 행 제외) |
| 대시보드 지역 합계 · 행 수(`regional_energy_stats`) | 요청마다 셈 | 자료 상태(행 수 · 상태; 수집 시각은 api가 켜질 때마다 `factors` 행에 새로 찍혀 뺌)가 바뀔 때만 셈. 메모리 · 디스크(`DATA_DIR/cache/dashboard/<지역>_<연도>.json`)에 보관, 한 번에 하나씩 | 같음 |
| 지도 격자 에너지(`grid_energy_properties`) | 연도의 격자 연결 행 전체 | 그 지역 격자의 행만(격자 색인, 1,000개씩). 지역 조건은 그대로 | 같음(지도는 그 지역 격자만 그림) |
| 지역 시뮬레이션 입력(`load_inputs`) | 지역 조건의 가스 행 전체 | 그 지역 격자의 행만 + 지역 조건 | 대상지 값 같음. 지역 전체 원단위(`city_intensity`)는 그 지역 격자의 행만으로 계산(전주: 전국 미배정 행 제외) |
| 지역 시뮬레이션 월 목록(`/api/areas/options`) | 지역 조건의 `DISTINCT use_ym` | 그 지역 격자의 월 | 그 지역 격자에 자료가 있는 달 |
| 모델 행(`model_rows`) | 지역 조건 + 격자 있는 행 전체 | 그 지역 격자의 행만 + 지역 조건 | 전주: 전주 격자 밖 행 제외 |
| 공식 통계 대조(`validation`) 건축HUB 월합 | 지역 조건(전주: 전국 미배정 행 포함) | 그 지역의 법정 시 · 군 · 구 코드(전주 52111 · 52113). 같은 함수의 나머지 셋(K-apt 짝 · 지번 연결 · 가스 완전성)이 이미 쓰던 조건 | 전주: 전주 행만(비교 대상인 한전 전주 판매량과 같은 범위) |
| 공동주택 평균 원단위 행(`_pooled_rows`) | 지역 조건 | 그 지역의 법정 시 · 군 · 구 코드 | 전주: 전주 행만 |
| 전국 지도 지역별 관측 수 | 1분마다 다시 셈 | 자료 상태가 바뀔 때만, 디스크(`cache/national-map/counts.json`) | 같음 |
| 격자 없는 옛 DB(시험) | - | 격자 목록이 비면 전처럼 격자 있는 행 전체 | 같음 |
| 지번 → 격자 지도(`_parcel_grid`, 전주 20.9만 지번) | 30초 지나면 요청마다 격자 색인으로 건수 세기(47~150초) 뒤 다시 읽음 | PostgreSQL에서는 표의 삽입 · 갱신 · 삭제 계수(`pg_stat_user_tables` 한 줄)로 바뀜을 확인(5초에 한 번), 바뀐 때만 다시 읽음, 디스크 보관. 다른 엔진은 전처럼 건수 | 같음(배치 뒤 1초 안에 반영) |
| 건축물대장 연면적(`_read_register_area`) · 최초 승인 연도(`_register_first_year`) | `substr(pnu,1,5) IN (…)`: 색인을 못 써 표 전체(10 GB) 읽기, 5분마다 | 숫자 범위(`'52111' ≤ pnu < '52112'`)로 색인 사용 + 같은 `substr` 필터 유지 | 같음(전주 73,147행 = 73,147행 확인, 29초 → 0.56초) |

- 전주의 "다른 지역이 가져가지 않은 모든 행" 규칙 자체는 두지 않고 그대로 둔다(`owns_legal` · 지도 · 대시보드). 값이 달라지는 곳은 위 표의 "값" 칸에 적은 넷뿐이며, 모두 전국 대량 수집(2026-11) 뒤에 전주 범위에 섞여 들어간 다른 시 · 군 · 구 행을 빼는 방향이다.

## 확인
- 시험(가짜 DB · sqlite): 대시보드 합계 · 전국 관측 수는 자료 상태가 바뀔 때만 다시 셈; 지번 지도는 계수(또는 건수)가 바뀐 때만 다시 읽음; 모델 행 시험(격자 없는 DB)은 전처럼 통과. 컨테이너 안 전체 시험(`-m "not db"`) 618개 통과(12-03 15:56).

## 측정(12-03 16:15~16:21, api를 새로 띄운 직후 · 뒤)
| 요청 | 처음(미리 계산과 겹침) | 다시 | 비고 |
|---|---|---|---|
| `/api/sources?year=2025` | 0.08초 | 0.08초 | 전: 4분 뒤 504 |
| `/api/system` | 1.1초 | | |
| `/api/dashboard?year=2025` | 180초(미리 계산 중) | 8.0초 → 0.5초 | 전: 240초 뒤 504, 또는 10분 이상 |
| `/api/map?year=2025` | 80초(미리 계산 중) | 19.8초 | 단계별: energy 9.8 · complexes 4.8 · zoning 3.0 · sgis 1.6 · register 1.3(초) |
| `/api/map/overlays` | 11.9초 | | |
| `/api/map/dongs` | 0.66초 | | |
| `/api/map/national` | 1.4초 | 0.12초 | |
| `/api/areas/options` | 1.8초 | | 전: 138초 뒤 500 |
| `/api/model?year=2025` | 1.8초 | | |

- api를 새로 띄운 뒤 5분쯤은 시작 때 미리 계산(대시보드 · 지도 · 지역 입력 2015~2025 · 공식 통계 대조)과 디스크를 나눠 쓰므로 첫 요청이 느리다.
- DB 서버 프로세스의 비정상 종료(13:30 · 13:39 · 14:42)는 이 뒤로 재현되지 않았다(원인 미확인).

## 추가(12-03 18:55) · 대시보드 지역 합계 캐시 키에 행 조건 포함
- 병합 뒤 지역 규칙이 바뀌어도(NOT IN → IN) 디스크 캐시 `cache/dashboard/<region>_<year>.json`이 옛 합계(151개 코드 합 2,217 TWh 급)를 그대로 돌려주는 문제가 있었다. 옛 파일은 `data/cache/_to_delete/`로 옮겼다.
- 이 수정은 #134 병합 뒤 그 가지에만 올라가 있어 따로 반영함(12-03 21시, 가지 `fix/dashboard-cache-key`). 이 PC의 대시보드 디스크 캐시는 병합 뒤 main 코드로 새로 만들어져(18:27) 전주 합계가 맞았음(1월 전력 198,872,268 kWh) — 옛 파일 문제는 없었고, 앞으로 규칙이 바뀔 때를 막는 수정
- 확인(이 PC): 행 조건만 바꾼 새 시험 `test_regional_stats_are_counted_again_when_the_row_condition_changes` — 고치기 전 코드에서 실패(옛 합계 2를 그대로 줌), 고친 뒤 통과. 실행 중 api(main)와 이 가지의 대시보드 · 지도 · 모델 응답이 전주 · 수원 · 부산 강서에서 모두 같음(`scripts/compare_responses.py`). 디스크 캐시 열쇠가 바뀌어 배포 뒤 첫 대시보드 요청만 한 번 다시 셈(전주 약 12초)
- `regional_energy_stats`의 캐시 키(메모리 · 디스크 stamp)에 행 조건(SQL 문자열의 sha1 앞 10자리)을 넣어, 규칙이 바뀌면 다시 센다. 시험 783개 통과(-m "not db"), api 재배포 뒤 대시보드 `더 보기 · 전주시 전체 수집 합계`가 전력 2,217,922,244 kWh(전주시만)로 나오는 것을 화면에서 확인했다.
