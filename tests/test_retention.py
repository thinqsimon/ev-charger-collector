"""usage_monthly / maintain_usage / complex_heatmap 검증: 합성 데이터로 DB 결과를 파이썬 독립 계산과 대조.

빈 테스트 DB 에 supabase/schema.sql 을 먼저 실행한 뒤:
  TEST_PG_DSN="postgresql://postgres@localhost:5432/ev_test" python tests/test_retention.py
(테스트용 단지 zscode '99999' 를 만들고, 끝나면 지운다. maintain_usage 가 usage_hourly 전체를 정리하므로
 운영 DB 가 아닌 테스트 DB 에서만 실행할 것)
"""
import os, sys, random
from datetime import datetime, timedelta
from collections import defaultdict
import psycopg
from psycopg.rows import dict_row

c = psycopg.connect(os.environ.get("TEST_PG_DSN", "postgresql://postgres@localhost:5432/ev_test"),
                    autocommit=True, row_factory=dict_row)
def cleanup():
    c.execute("delete from status_interval where stat_id = 'T1'"); c.execute("delete from charging_session where stat_id = 'T1'")
    c.execute("delete from usage_monthly where complex_id in (select complex_id from apt_complex where zscode = '99999')")
    c.execute("delete from usage_hourly where complex_id in (select complex_id from apt_complex where zscode = '99999')")
    c.execute("delete from charger where stat_id = 'T1'"); c.execute("delete from station where stat_id = 'T1'")
    c.execute("delete from apt_complex where zscode = '99999'")
cleanup()
c.execute("set timezone='Asia/Seoul'")
c.execute("insert into apt_complex (zscode,name,norm_addr) values ('99999','테스트단지','테스트구 테스트로 1') returning complex_id")
cid = c.execute("select complex_id from apt_complex where zscode='99999'").fetchone()["complex_id"]
c.execute("insert into station (stat_id, complex_id, zscode) values ('T1', %s, '99999')", (cid,))
T0 = datetime(2026, 10, 1)            # KST naive
END = datetime(2026, 12, 16)
for ch in ("01", "02", "03"):
    c.execute("insert into charger (stat_id, chger_id, first_seen_at) values ('T1', %s, %s::timestamp at time zone 'Asia/Seoul')", (ch, T0))

rnd = random.Random(7); sessions = []
d = T0
while d < END:
    sessions.append(("01", d + timedelta(hours=20), d + timedelta(hours=26)))                     # 밤 20시~익일 2시
    if d.isoweekday() <= 5: sessions.append(("02", d + timedelta(hours=8, minutes=15), d + timedelta(hours=9, minutes=45)))
    st = d + timedelta(minutes=rnd.randrange(0, 1440)); sessions.append(("03", st, st + timedelta(minutes=rnd.randrange(10, 300))))
    d += timedelta(days=1)
sessions = [(ch, a, min(b, END)) for ch, a, b in sessions if a < END]
# 같은 충전기의 겹치는 세션 제거 (03 무작위)
clean, last = [], {}
for ch, a, b in sorted(sessions, key=lambda x: (x[0], x[1])):
    if ch in last and a < last[ch]: continue
    clean.append((ch, a, b)); last[ch] = b
sessions = clean
faults = [("03", datetime(2026, 11, 10, 12), datetime(2026, 11, 12, 6, 30))]
with c.cursor() as cur:
    for ch, a, b in sessions:
        cur.execute("insert into charging_session values ('T1', %s, %s::timestamp at time zone 'Asia/Seoul', %s::timestamp at time zone 'Asia/Seoul')", (ch, a, b))
    for ch, a, b in faults:
        cur.execute("insert into status_interval values ('T1', %s, '4', %s::timestamp at time zone 'Asia/Seoul', %s::timestamp at time zone 'Asia/Seoul')", (ch, a, b))

def overlap(a, b, s, e): return max(0.0, (min(b, e) - max(a, s)).total_seconds() / 60)

def py_heatmap(frm, to, step_min):
    num_c, num_f, slots = defaultdict(float), defaultdict(float), defaultdict(int)
    t = frm
    while t + timedelta(minutes=step_min) <= to:
        k = (t.isoweekday(), t.time()); slots[k] += 1
        e = t + timedelta(minutes=step_min)
        num_c[k] += sum(overlap(a, b, t, e) for _, a, b in sessions)
        num_f[k] += sum(overlap(a, b, t, e) for _, a, b in faults)
        t = e
    return {k: (round(100 * num_c[k] / (3 * step_min * n), 1), round(100 * num_f[k] / (3 * step_min * n), 1), n) for k, n in slots.items()}

def py_month(m):
    s = datetime(2026, m, 1); e = min(datetime(2026, m + 1, 1) if m < 12 else datetime(2027, 1, 1), END)
    cap = 3 * (e - s).total_seconds() / 60
    return (round(100 * sum(overlap(a, b, s, e) for _, a, b in sessions) / cap, 1),
            round(100 * sum(overlap(a, b, s, e) for _, a, b in faults) / cap, 1), int((e - s).total_seconds() // 3600))

ok = True
def check(name, cond, detail=""):
    global ok; ok &= cond; print(("OK  " if cond else "FAIL") + " " + name + ("" if cond else "  " + str(detail)))

# 1) 시간 집계 만들기
c.execute("select refresh_usage_hourly(%s::timestamp at time zone 'Asia/Seoul', %s::timestamp at time zone 'Asia/Seoul')", (T0, END))
# 2) 첫 정리 (오늘 = 12-16 15:00 KST)
r = c.execute("select maintain_usage(35, '2026-12-16 15:00+09') as r").fetchone()["r"]; print("maintain #1", r)
mv = {row["month"]: row for row in c.execute("select * from v_complex_monthly where complex_id=%s", (cid,))}
for m in (10, 11, 12):
    exp = py_month(m); got = mv.get(f"2026-{m:02d}")
    check(f"월 {m} 가동률·고장률·시간수", got and (float(got["utilization_pct"]), float(got["fault_pct"]), got["hours_counted"]) == exp, (got, exp))
oldest = c.execute("select min(hour_start) m from usage_hourly where complex_id=%s", (cid,)).fetchone()["m"]
check("35일 지난 시간 집계 삭제", oldest.replace(tzinfo=None) >= datetime(2026, 11, 11, 15), oldest)
# 3) 시간이 흘러 12월도 확정·삭제되는 상황 (1월 20일): 값이 그대로여야 함
before = {k: dict(v) for k, v in mv.items()}
r = c.execute("select maintain_usage(35, '2027-01-20 15:00+09') as r").fetchone()["r"]; print("maintain #2", r)
after = {row["month"]: dict(row) for row in c.execute("select * from v_complex_monthly where complex_id=%s", (cid,))}
check("오래된 달 값 유지", before == after, (before, after))
check("시간 집계 모두 삭제", c.execute("select count(*) n from usage_hourly").fetchone()["n"] == 0)
# 4) 원본에서 기간 히트맵 (60·30·15분) — 시간 집계가 지워진 뒤에도 계산됨
for step in (60, 30, 15):
    got = {(row["dow"], row["slot_start"]): (float(row["usage_pct"]), float(row["fault_pct"]), row["slots_counted"])
           for row in c.execute("select * from complex_heatmap(%s, %s, %s, %s)", (T0, END, step, cid))}
    exp = py_heatmap(T0, END, step)
    bad = [k for k in exp if got.get(k) != exp[k]]
    check(f"히트맵 {step}분: 칸 {len(got)}개 일치", len(got) == len(exp) == 7 * 1440 // step and not bad, bad[:3] and [(k, got.get(k), exp[k]) for k in bad[:3]])
# 5) 1분기(11~12월 일부)처럼 기간을 잘라도 맞는지
got = {(row["dow"], row["slot_start"]): (float(row["usage_pct"]), float(row["fault_pct"]), row["slots_counted"])
       for row in c.execute("select * from complex_heatmap(%s, %s, 30, %s)", (datetime(2026, 11, 1), datetime(2026, 12, 1), cid))}
exp = py_heatmap(datetime(2026, 11, 1), datetime(2026, 12, 1), 30)
check("11월만 30분 히트맵", got == exp, [(k, got.get(k), exp[k]) for k in exp if got.get(k) != exp[k]][:3])
# 6) 잘못된 입력
for args, name in (((T0, END, 7, cid), "7분 거부"), ((END, T0, 60, cid), "기간 역순 거부")):
    try: c.execute("select * from complex_heatmap(%s,%s,%s,%s)", args); check(name, False)
    except psycopg.Error: check(name, True)
try: c.execute("select maintain_usage(20)"); check("보관 20일 거부", False)
except psycopg.Error: check("보관 20일 거부", True)
cleanup()
print("ALL OK" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
