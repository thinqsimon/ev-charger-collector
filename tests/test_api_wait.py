"""공공 API 가 응답하지 않을 때의 대기 시간과, 강제로 끝난 실행 기록 정리를 검증.

공공 API 는 가짜로 막는다(네트워크 불필요). 기록 정리는 빈 테스트 DB 에 schema.sql 을 실행한 뒤:
  TEST_PG_DSN="postgresql://postgres@localhost:55439/ev_test" python tests/test_api_wait.py
"""
import os, sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.setdefault("DATA_GO_KR_SERVICE_KEY", "FAKEKEY123")
import collect

fails = 0
def check(name, ok, detail=""):
    global fails
    fails += not ok
    print(("OK  " if ok else "FAIL"), name, "" if ok else detail)

# 1. 응답 없음: 모드별 시도 횟수·타임아웃·쉬는 시간, 그리고 최악의 경우 걸리는 시간
for mode, budget in (("status", 150), ("info", 600)):
    collect.api_wait = collect.API_WAIT[mode]
    gets, sleeps = [], []
    def hang(url, params=None, timeout=None):
        gets.append(timeout); raise requests.exceptions.ReadTimeout("응답 없음")
    with mock.patch.object(collect.requests, "get", hang), mock.patch.object(collect.time, "sleep", sleeps.append):
        try:
            collect.api_page("getChargerStatus", {}, 1); raised = False
        except RuntimeError as e:
            raised = "FAKEKEY123" not in str(e)
    w = collect.API_WAIT[mode]
    worst = len(gets) * sum(w["timeout"]) + sum(sleeps)
    check(f"{mode}: {w['tries']}번 시도 후 실패, 키는 가림", raised and len(gets) == w["tries"], (gets, raised))
    check(f"{mode}: 마지막 시도 뒤에는 쉬지 않음", len(sleeps) == w["tries"] - 1, sleeps)
    check(f"{mode}: 최악 {worst}초 ≤ {budget}초", worst <= budget, worst)
check("status 두 구가 모두 실패해도 작업 제한 8분 안", 2 * (3 * 40 + 3 + 6) < 8 * 60 - 60)

# 2. 강제로 끝난 실행 기록 정리 (테스트 DB 필요)
dsn = os.environ.get("TEST_PG_DSN")
if not dsn:
    print("SKIP 기록 정리 (TEST_PG_DSN 없음)")
else:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import fake_supabase as fs        # Supabase REST 를 로컬 DB 로 돌리는 가짜
    c = fs.conn
    c.execute("delete from collection_run where zscode = '99998'")
    now = datetime.now(timezone.utc)
    rows = {"old_open": now - timedelta(minutes=45), "new_open": now - timedelta(minutes=3), "old_done": now - timedelta(minutes=50)}
    ids = {}
    for k, t in rows.items():
        ids[k] = c.execute("insert into collection_run (api, zscode, started_at, ok, finished_at) values ('status','99998',%s,false,%s) returning run_id",
                           (t, t + timedelta(minutes=1) if k == "old_done" else None)).fetchone()["run_id"]
    with mock.patch.object(collect.requests, "request", fs.fake_request):
        os.environ.setdefault("SUPABASE_URL", "http://fake"); os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "x")
        collect.mark_abandoned_runs(); collect.mark_abandoned_runs()   # 두 번 불러도 같다
    got = {k: c.execute("select error from collection_run where run_id = %s", (i,)).fetchone()["error"] for k, i in ids.items()}
    check("30분 넘게 안 끝난 기록에 이유를 적음", got["old_open"] and "중단" in got["old_open"], got)
    check("진행 중일 수 있는 최근 기록은 그대로", got["new_open"] is None, got)
    check("정상으로 끝난 기록은 그대로", got["old_done"] is None, got)
    c.execute("delete from collection_run where zscode = '99998'")

print("ALL OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
