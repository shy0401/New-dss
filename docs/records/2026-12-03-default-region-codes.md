# 2026-12-03 화면마다 건물 에너지 표 전체를 읽던 계산 정리(기본 지역 전주 중심)
- 관련: 브랜치 `feat/dark-analytics-ui-redesign`, [자료 품질 점수](2026-12-03-quality-single-flight.md), [화면 서버 api 주소](2026-12-03-frontend-proxy-dns.md)
- 바뀐 파일: `backend/app/regions.py`(`Scope.own_legal`, `default_own_legal`, `legal_clause`), `backend/app/service.py`(`regional_energy_stats`, `_pooled_rows`), `backend/app/main.py`(`grid_energy_properties`), `backend/app/area.py`(`load_inputs`, `/api/areas/options`), `backend/app/model_service.py`(`model_rows`), `backend/app/validation.py`(`region_validation`), `backend/app/national_map.py`(`_observation_counts`), 시험 `backend/tests/{test_regions,test_dashboard_regional_cache,test_national_map}.py`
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
| 기본 지역 행 조건(`legal_clause`) | `NOT IN (다른 지역 코드)` | 표에 실제 있는 시 · 군 · 구 코드 중 다른 지역 것이 아닌 목록으로 `IN (…)`(151개). 목록은 코드마다 색인 한 번씩 찾는 재귀 질의로, 자료 상태가 바뀌면 다시 구함(길어야 1시간). 못 구하면 `NOT IN` | 같음(`sigungu_code`가 빈 행은 둘 다 제외) |
| 대시보드 지역 합계 · 행 수(`regional_energy_stats`) | 요청마다 셈 | 자료 상태(행 수 · 상태; 수집 시각은 api가 켜질 때마다 `factors` 행에 새로 찍혀 뺌)가 바뀔 때만 셈. 메모리 · 디스크(`DATA_DIR/cache/dashboard/<지역>_<연도>.json`)에 보관, 한 번에 하나씩 | 같음 |
| 지도 격자 에너지(`grid_energy_properties`) | 연도의 격자 연결 행 전체 | 그 지역 격자의 행만(격자 색인, 1,000개씩). 지역 조건은 그대로 | 같음(지도는 그 지역 격자만 그림) |
| 지역 시뮬레이션 입력(`load_inputs`) | 지역 조건의 가스 행 전체 | 그 지역 격자의 행만 + 지역 조건 | 대상지 값 같음. 지역 전체 원단위(`city_intensity`)는 그 지역 격자의 행만으로 계산(전주: 전국 미배정 행 제외) |
| 지역 시뮬레이션 월 목록(`/api/areas/options`) | 지역 조건의 `DISTINCT use_ym` | 그 지역 격자의 월 | 그 지역 격자에 자료가 있는 달 |
| 모델 행(`model_rows`) | 지역 조건 + 격자 있는 행 전체 | 그 지역 격자의 행만 + 지역 조건 | 전주: 전주 격자 밖 행 제외 |
| 공식 통계 대조(`validation`) 건축HUB 월합 | 지역 조건(전주: 전국 미배정 행 포함) | 그 지역의 법정 시 · 군 · 구 코드(전주 52111 · 52113). 같은 함수의 나머지 셋(K-apt 짝 · 지번 연결 · 가스 완전성)이 이미 쓰던 조건 | 전주: 전주 행만(비교 대상인 한전 전주 판매량과 같은 범위) |
| 공동주택 평균 원단위 행(`_pooled_rows`) | 지역 조건 | 그 지역의 법정 시 · 군 · 구 코드 | 전주: 전주 행만 |
| 전국 지도 지역별 관측 수 | 1분마다 다시 셈 | 자료 상태가 바뀔 때만, 디스크(`cache/national-map/counts.json`) | 같음 |
| 격자 없는 옛 DB(시험) | - | 격자 목록이 비면 전처럼 격자 있는 행 전체 | 같음 |

- 전주의 "다른 지역이 가져가지 않은 모든 행" 규칙 자체는 두지 않고 그대로 둔다(`owns_legal` · 지도 · 대시보드). 값이 달라지는 곳은 위 표의 "값" 칸에 적은 넷뿐이며, 모두 전국 대량 수집(2026-11) 뒤에 전주 범위에 섞여 들어간 다른 시 · 군 · 구 행을 빼는 방향이다.

## 확인
- 시험(가짜 DB · sqlite): 코드 목록이 있으면 `IN`, 없으면 `NOT IN`; 목록 · 대시보드 합계 · 전국 관측 수는 자료 상태가 바뀔 때만 다시 셈; 모델 행 시험(격자 없는 DB)은 전처럼 통과. 컨테이너 안 전체 시험(`-m "not db"`) 결과는 아래 측정에 적음.

## 측정
- (적용 뒤 채움)
