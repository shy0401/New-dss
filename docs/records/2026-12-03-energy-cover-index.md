# 2026-12-03 건물 에너지 표의 덮는 색인과 JIT 끄기: 연도 · 시군구 합계를 표 본문 없이 색인에서 답하게
- 관련: 브랜치 `feat/dark-analytics-ui-redesign`, [화면마다 표 전체를 읽던 계산 정리](2026-12-03-default-region-codes.md), 2026-10-27 색인 기록(`2026102701_energy_sigungu_month_index`)
- 바뀐 파일: `backend/app/migrations.py`(`2026120302_jit_off`; 덮는 색인은 마이그레이션에 넣지 않음, 아래)
- 계기: 앞선 정리 뒤에도 기본 지역 대시보드의 지역 합계(`monthly_energy`, 연도 · 151개 시군구 코드)가 수 분 걸렸고, 그 도중 DB 서버 프로세스가 세 번 비정상 종료됐다(13:30 · 13:39 · 14:42, `server process … exited with exit code 2`; 메모리 한도 초과 종료 아님: `oom_kill 0`, 컨테이너 재시작 0). 종료 원인은 로그에 남지 않아 확인하지 못했다(확인 필요)

## 무엇을 봤나
| 확인한 것 | 결과 |
|---|---|
| 표 · 색인 크기 | 본문 9.5 GB, 색인 3.3 GB(고유키 2.4 GB), DB 볼륨 여유 812 GB |
| 합계 질의의 실행 | `(sigungu_code, use_ym)` 색인으로 행을 찾은 뒤 `usage_kwh` · `energy_type` · `grid_id` · `source`를 본문에서 읽음(`IO:DataFileRead`): 연도 행 수백만 건을 하드디스크에서 무작위로 읽음 |
| 건수만 세는 질의(색인만으로 답하는 경우) | 2.7초(`Heap Fetches: 0`) |
| JIT | 코드 목록을 구하는 재귀 질의가 JIT 켬 25.2초, JIT 끔 0.6초 |
| 메모리 cgroup | 한도 2 GB, `memory.events max` 97만 회(한도에 닿아 캐시를 계속 비움) |

## 무엇을 바꿨나
| 항목 | 비포 | 애프터 |
|---|---|---|
| 색인 | `(sigungu_code, use_ym)` | 이 PC에 손으로 추가: `ix_energy_monthly_sgg_ym_cover (sigungu_code, use_ym) INCLUDE (energy_type, usage_kwh, grid_id, source)` — 연도 · 시군구 합계 · 건수 · 격자 연결 건수 · 자료별 건수를 색인만으로 답함(`CONCURRENTLY`, 실행기 작업 d33). 마이그레이션에는 넣지 않았다: main에 11-24 색인 `ix_energy_monthly_sgg_ym_type (sigungu_code, use_ym, energy_type) INCLUDE (usage_kwh, grid_id)`가 이미 있어 같은 합계를 답하고, 2,400만 행 표에서 시작 때 만들면 10분쯤 api가 멈추기 때문. 이 PC는 두 색인을 둔다(여유 812 GB) |
| JIT | 켬(이미지 기본값) | 이 DB에서 끔(`ALTER DATABASE … SET jit = off`, 새 세션부터). 디스크가 병목이라 JIT 이득이 없고 위 측정처럼 크게 느려지는 경우가 있음 |
| 값 | - | 그대로(색인과 JIT는 실행 방식만 바꿈) |

## 확인
- 색인을 만든 뒤 `EXPLAIN (ANALYZE, BUFFERS)`로 합계 질의가 색인만 읽는지(`Index Only Scan`, `Heap Fetches` 0 근처) 본다.
- api를 다시 띄워 마이그레이션이 기존 색인을 그대로 두는지(`CREATE INDEX IF NOT EXISTS` 즉시 끝), 화면별 응답 시간을 잰다.

## 측정
- 색인 생성 9.6분(15:11~15:20, `CONCURRENTLY`), 크기 2,365 MB. 전주 연도 합계 질의: `Parallel Index Only Scan`, `Heap Fetches: 0`, 0.93초(전에는 수 분).
- `ANALYZE energy_monthly` 1.3분.
- 화면별 응답 시간은 [계산 정리 기록](2026-12-03-default-region-codes.md)의 측정 표.
