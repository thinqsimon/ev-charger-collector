# 아파트 전기차 충전기 상태 이력 수집기

한국환경공단 전기차 충전소 API(`getChargerInfo`, `getChargerStatus`)로 아파트 충전기의 상태 변화를 Supabase에 쌓고,
단지별 **요일 × 시간대 사용률(히트맵)** 과 **월별 가동률·고장률** 을 계산합니다. 기본 대상은 서울 강서구(11500)·강남구(11680) 아파트(`H001`)입니다.

## 구성

| 파일 | 역할 |
|---|---|
| `supabase/schema.sql` | 테이블·가공 함수·화면용 뷰 |
| `supabase/seed_complexes.sql` | 강서·강남 단지 535곳과 주소 551개의 묶음 (엑셀 '단지별' 시트와 같은 기준) |
| `supabase/web_reader.sql` | 웹앱 전용 읽기 계정과 권한 (선택) |
| `supabase/dispatch_cron.sql` | Supabase 가 GitHub Actions 수집을 실행시키는 예약 작업 (상태 5분마다, 목록 매일 04:37) |
| `scripts/set-dispatch-token.sh` | 위 예약 작업이 쓰는 GitHub 토큰을 Supabase Vault 에 저장 |
| `collect.py` | 수집기. `status` 모드(5분마다), `info` 모드(하루 1번) |
| `.github/workflows/collect-status.yml` | `status` 실행 (Supabase 가 5분마다 실행시킴) |
| `.github/workflows/collect-info.yml` | 매일 04:37 KST `info` 실행 |
| `tests/` | 로컬 PostgreSQL 로 수집기·집계를 검증하는 스크립트 (아래 '테스트') |
| `CLAUDE.md` | 코딩 에이전트용 작업 규칙 |

## 설치 순서

1. Supabase SQL Editor에서 `supabase/schema.sql` 실행
2. 이어서 `supabase/seed_complexes.sql` 실행
   - 이 DB를 읽는 웹앱이 있다면 `supabase/web_reader.sql` 도 실행하고, 비밀번호는 따로 설정합니다(파일 주석 참고)
3. GitHub 저장소 → Settings → Secrets and variables → Actions → **Secrets** 에 등록
   - `DATA_GO_KR_SERVICE_KEY` : 공공데이터포털 인증키
   - `SUPABASE_URL` : `https://xxxx.supabase.co`
   - `SUPABASE_SERVICE_ROLE_KEY` : service_role 키
4. Actions 탭에서 **collect-info** 를 수동 실행(Run workflow) → 충전소·충전기 목록이 먼저 들어가야 합니다
5. 자동 실행 설정. 워크플로에는 GitHub 자체 예약(schedule)이 없고, Supabase 가 시간을 맞춰 실행시킵니다
   - SQL Editor 에서 `supabase/dispatch_cron.sql` 실행
   - GitHub 에서 fine-grained 토큰 발급: 이 저장소만, 권한은 **Actions: Read and write** 하나
   - `bash scripts/set-dispatch-token.sh` 로 토큰을 Vault 에 저장 (토큰을 갱신할 때도 같은 명령)
   - 확인: `select * from public.v_dispatch_log limit 5;` 에서 `status_code` 가 204 면 성공

다른 구를 추가하려면 **Variables** 에 `EV_ZSCODES` 를 `11500,11680,11470` 처럼 넣으면 됩니다. 새 구의 단지는 주소별로 자동 생성되므로, 같은 단지가 여러 주소로 나뉘어 있으면 `complex_address.complex_id` 를 고쳐 합치세요.

## 데이터 흐름

```
getChargerInfo (매일) ─→ operator · station · charger · complex_address(새 주소) · status_event(전체 스냅샷)
getChargerStatus (5분) ──→ status_event(바뀐 것만)
                                   │  refresh_* 함수 (매 실행 끝)
                                   ▼
              charging_session(충전 1건) · status_interval(상태 구간)
                                   ▼
          usage_hourly(단지 × 1시간, 35일 보관) ──→ usage_monthly(단지 × 월, 영구)
                    ▼                                     ▼
       v_complex_heatmap(최근 4주)              v_complex_monthly(월별)

  원하는 기간·간격의 히트맵 = complex_heatmap() 함수가 원본(charging_session·status_interval)에서 직접 계산
```

## 보관 정책

| 표 | 보관 | 비고 |
|---|---|---|
| `status_event`, `charging_session`, `status_interval` | 영구 | 원본. 이걸로 어떤 기간·간격이든 다시 계산 가능 |
| `usage_hourly` | 35일 | 매일 `info` 실행 때 `maintain_usage()` 가 지움 (최근 4주 히트맵용) |
| `usage_monthly` | 영구 | 지우기 전에 월 단위로 옮겨 둔 가동률·고장률 |

보관 일수는 Variables 의 `EV_KEEP_DAYS` 로 바꿀 수 있습니다(최소 33일 — 한 달 전체가 지워지기 전에 월 집계가 확정돼야 하므로).
이번 달 월 집계는 하루 1번 갱신되므로 최대 하루 늦습니다.

## 확인용 쿼리

```sql
-- 최근 실행이 잘 되고 있는지
select api, zscode, started_at at time zone 'Asia/Seoul' as kst, ok, fetched, inserted, error
  from collection_run order by run_id desc limit 20;

-- 염창동아3차처럼 특정 단지의 히트맵
select h.dow, h.hour, h.usage_pct
  from v_complex_heatmap h join apt_complex c using (complex_id)
 where c.name like '%염창동아3차%' order by 1, 2;

-- 원하는 기간·간격의 히트맵 (원본에서 계산, 시간은 KST)
--   complex_heatmap(시작, 끝(미포함), 칸 분, 단지ID 또는 null)
select h.dow, h.slot_start, h.usage_pct, h.fault_pct
  from complex_heatmap('2027-01-01', '2027-04-01', 30,
                       (select complex_id from apt_complex where name like '%염창동아3차%' limit 1)) h;

-- 단지별 월 가동률·고장률
select c.name, m.month, m.utilization_pct, m.fault_pct
  from v_complex_monthly m join apt_complex c using (complex_id)
 order by m.month desc, m.utilization_pct desc;
```

## 지표 정의

- 사용률(히트맵) = 충전 중이던 분 ÷ (충전기 수 × 60분), 최근 4주 같은 요일·시간 평균
- 가동률(월) = 충전 중이던 분 ÷ (충전기 수 × 그달 분)
- 고장률(월) = 통신이상·운영중지·점검중 상태의 분 ÷ (충전기 수 × 그달 분)

다른 서비스의 계산식과는 다를 수 있습니다.

## 알아둘 점

- 실행 시각은 Supabase(pg_cron)가 맞춥니다. GitHub 자체 예약(schedule)은 새 저장소에서 1시간 넘게 한 번도 시작되지 않는 등 믿기 어렵고,
  함께 돌리면 공공 API 하루 한도를 넘을 수 있어 쓰지 않습니다. Supabase 프로젝트가 일시 중지되면 수집도 멈춥니다.
- 실행이 빠지면 놓친 구간의 충전 건은 다음 이벤트의 `lastTsdt`/`lastTedt` 로 대부분 복구되고,
  매 실행마다 최근 6시간(info 는 48시간)을 다시 계산합니다. 빠진 실행은 `collection_run` 에서 확인할 수 있습니다.
- 5분마다 최근 10분의 변경분을 조회하므로 실행이 한 번 빠져도 다음 실행이 메웁니다. 겹쳐서 받은 행은 `status_event` 의 unique 제약으로 걸러집니다.
- 공공 API 호출은 2개 구 기준 하루 약 578회입니다(상태 576 + 목록 2). 공공데이터포털에서 본인 계정의 일일 한도를 확인하세요. 구를 늘리면 구 하나당 하루 289회씩 늘어납니다.
- 비공개 저장소는 Actions 무료 시간(월 2,000분)을 넘습니다. 공개 저장소는 무료입니다.
- GitHub 토큰(fine-grained)은 만료일이 있습니다. 만료되면 `v_dispatch_log` 에 401 이 쌓이고 수집이 멈추므로, 새로 발급해 `scripts/set-dispatch-token.sh` 로 바꿉니다.
- `complex_heatmap()` 은 단지 하나면 금방 끝나지만, 모든 단지(null)를 길게 잡으면 오래 걸립니다.
  로컬 테스트 기준 535단지 × 1분기 × 30분 칸이 약 4.5초였고, 1년이면 수십 초가 걸릴 수 있습니다.
- 집계는 수집을 시작한 시점부터 쌓입니다. 히트맵(최근 4주)이 제 모양을 갖추려면 4주가 필요합니다.

## 테스트

`schema.sql` 이나 `collect.py` 를 고치면 아래를 모두 돌립니다. 운영 DB 가 아닌 **빈 테스트 DB** 에서만 실행하세요.

```bash
docker run -d --name ev-test-pg -e POSTGRES_HOST_AUTH_METHOD=trust -p 127.0.0.1:55439:5432 postgres:16
docker exec ev-test-pg createdb -U postgres ev_test
docker exec ev-test-pg psql -U postgres ev_test -c "create role anon" -c "create role authenticated" -c "create role service_role"
cat supabase/schema.sql supabase/seed_complexes.sql | docker exec -i ev-test-pg psql -U postgres ev_test -v ON_ERROR_STOP=1 -q

python3 -m venv .venv && .venv/bin/pip install requests "psycopg[binary]"
export TEST_PG_DSN="postgresql://postgres@localhost:55439/ev_test"

.venv/bin/python tests/test_mask_key.py      # 오류 메시지에서 인증키가 가려지는지 (네트워크·DB 불필요)
.venv/bin/python tests/test_retention.py     # 월 집계·삭제·히트맵 계산 → ALL OK
.venv/bin/python tests/test_intervals.py     # 상태 구간: 6시간씩 다시 계산 = 처음부터 계산 → ALL OK
.venv/bin/python tests/test_api_wait.py      # 공공 API 무응답 때 대기 시간 · 중단된 실행 기록 정리 → ALL OK
DATA_GO_KR_SERVICE_KEY=… .venv/bin/python tests/fake_supabase.py info     # 실제 API → 로컬 DB
DATA_GO_KR_SERVICE_KEY=… .venv/bin/python tests/fake_supabase.py status

docker rm -f ev-test-pg
```
