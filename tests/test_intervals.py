"""refresh_status_intervals 검증: 5분마다 '최근 6시간'만 다시 계산해도, 처음부터 한 번에 계산한 것과 같아야 한다.

빈 테스트 DB 에 supabase/schema.sql 을 먼저 실행한 뒤:
  TEST_PG_DSN="postgresql://postgres@localhost:55439/ev_test" python tests/test_intervals.py
(테스트용 충전소 'TI*' 를 만들고 끝나면 지운다. 운영 DB 가 아닌 테스트 DB 에서만 실행할 것)

잡으려는 버그: p_since 직전 이벤트가 '상태는 그대로, 시각만 바뀐' 것이면 같은 상태의 구간이 하나 더 열리고
앞 구간이 끝나지 않은 채 남아, 한 충전기에 '현재 상태' 가 둘 이상 생겼다.
"""
import os, random
from datetime import datetime, timedelta, timezone
import psycopg
from psycopg.rows import dict_row

c = psycopg.connect(os.environ.get("TEST_PG_DSN", "postgresql://postgres@localhost:55439/ev_test"),
                    autocommit=True, row_factory=dict_row)
STATIONS = ("TI1", "TI2")
def cleanup():
    for t in ("status_interval", "status_event", "charger", "station"):
        c.execute(f"delete from {t} where stat_id like 'TI%'")
cleanup()
for s in STATIONS:
    c.execute("insert into station (stat_id) values (%s)", (s,))

KST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 1, tzinfo=KST)
fails = 0
def check(name, ok, detail=""):
    global fails
    fails += not ok
    print(("OK  " if ok else "FAIL"), name, detail if not ok else "")

def add_charger(s, ch):
    c.execute("insert into charger (stat_id, chger_id, first_seen_at) values (%s, %s, %s)", (s, ch, T0 - timedelta(days=400)))
def add_event(s, ch, stat, at):
    c.execute("insert into status_event (stat_id, chger_id, stat, stat_upd_dt, source) values (%s, %s, %s, %s, 'status')"
              " on conflict do nothing", (s, ch, stat, at))
def refresh(since):
    c.execute("select public.refresh_status_intervals(%s)", (since,))
def intervals(s, ch):
    return [(r["stat"], r["start_at"], r["end_at"]) for r in c.execute(
        "select stat, start_at, end_at from status_interval where stat_id = %s and chger_id = %s order by start_at", (s, ch))]
def open_count(s, ch):
    return c.execute("select count(*) n from status_interval where stat_id = %s and chger_id = %s and end_at is null",
                     (s, ch)).fetchone()["n"]
def h(x): return T0 + timedelta(hours=x)

# 1. 운영에서 본 경우: 07:30 충전 중 → 12:28 충전 중(시각만 갱신) → 18:30 이 지나 6시간 창 밖으로
add_charger("TI1", "01")
add_event("TI1", "01", "3", h(7.5)); refresh(h(7.5) - timedelta(hours=6))
add_event("TI1", "01", "3", h(12.5)); refresh(h(12.5) - timedelta(hours=6))
refresh(h(19) - timedelta(hours=6))            # 12:30 이벤트가 p_since 보다 과거가 된 실행
check("같은 상태가 이어지면 열린 구간은 하나", open_count("TI1", "01") == 1, intervals("TI1", "01"))
check("구간 시작은 처음 07:30 그대로", intervals("TI1", "01") == [("3", h(7.5), None)], intervals("TI1", "01"))

# 2. 그 뒤 상태가 바뀌면 앞 구간이 그 시각에 닫힌다
add_event("TI1", "01", "2", h(21)); refresh(h(21) - timedelta(hours=6))
check("상태가 바뀌면 앞 구간이 닫힌다", intervals("TI1", "01") == [("3", h(7.5), h(21)), ("2", h(21), None)], intervals("TI1", "01"))

# 3. 구간이 아직 없는 충전기: p_since 보다 오래된 마지막 이벤트(예: 2024년 상태)에서 시작한다
add_charger("TI1", "02")
add_event("TI1", "02", "2", datetime(2024, 5, 1, tzinfo=KST)); refresh(h(30))
check("처음 보는 충전기는 직전 이벤트에서 시작", intervals("TI1", "02") == [("2", datetime(2024, 5, 1, tzinfo=KST), None)],
      intervals("TI1", "02"))

# 4. 무작위: 5분마다 수집하고 최근 6시간만 다시 계산 → 이벤트만 보고 파이썬으로 계산한 구간과 같아야 한다
rnd = random.Random(17)
chargers = [("TI2", f"{i:02d}") for i in range(1, 9)]
for s, ch in chargers:
    add_charger(s, ch)
events = {k: [] for k in chargers}
t = h(0)
while t < h(24 * 4):
    for k in chargers:
        if rnd.random() < 0.03:                    # 가끔 이벤트. 같은 상태가 다시 오는 경우를 많이 만든다
            stat = rnd.choice(["2", "2", "3", "3", "4"])
            at = t - timedelta(minutes=rnd.randrange(0, 5))
            events[k].append((at, stat)); add_event(*k, stat, at)
    hours_back = 48 if t.hour == 4 and t.minute == 35 else 6   # 하루 한 번(info 수집)은 48시간
    refresh(t - timedelta(hours=hours_back))
    t += timedelta(minutes=5)

def expected(evs):
    first = {}                                     # 같은 시각에 두 상태면 SQL 과 같이 stat 순으로 앞의 것
    for at, stat in evs:
        first[at] = min(stat, first.get(at, stat))
    out = []
    for at, stat in sorted(first.items()):
        if not out or out[-1][0] != stat:
            out.append([stat, at, None])
    for a, b in zip(out, out[1:]):
        a[2] = b[1]
    return [tuple(x) for x in out]

bad = [k for k in chargers if intervals(*k) != expected(events[k])]
check("무작위 5분 수집 · 6시간 재계산 = 이벤트로 직접 계산", not bad, [(k, intervals(*k), expected(events[k])) for k in bad[:1]])
check("모든 충전기의 열린 구간은 하나 이하", all(open_count(*k) <= 1 for k in chargers + [("TI1", "01"), ("TI1", "02")]))

# 5. 처음부터 다시 계산해도 같다
before = {k: intervals(*k) for k in chargers}
refresh(datetime(1970, 1, 1, tzinfo=timezone.utc))
check("전체 재계산 결과가 같다", all(intervals(*k) == before[k] for k in chargers))

cleanup()
print("ALL OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
