"""collect.py 의 Supabase REST 호출을 로컬 PostgreSQL 로 돌려 실행하는 테스트 하네스.
공공데이터 API 호출은 실제로 나간다 (DATA_GO_KR_SERVICE_KEY 필요).

  TEST_PG_DSN="postgresql://postgres@localhost:5432/ev_test" python tests/fake_supabase.py info
  TEST_PG_DSN=... python tests/fake_supabase.py status
"""
import json, os, sys, decimal, datetime
import psycopg
from psycopg.rows import dict_row
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import collect

conn = psycopg.connect(os.environ.get("TEST_PG_DSN", "postgresql://postgres@localhost:5432/ev_test"),
                       autocommit=True, row_factory=dict_row)
calls = []

def enc(o):
    if isinstance(o, (datetime.datetime, datetime.date)): return o.isoformat()
    if isinstance(o, decimal.Decimal): return float(o)
    raise TypeError(type(o))

class Resp:
    def __init__(s, code, body): s.status_code = code; s.text = json.dumps(body, default=enc, ensure_ascii=False) if body is not None else ""; s.content = s.text.encode()
    def json(s): return json.loads(s.text)

ident = lambda n: '"' + n + '"'
def fake_request(method, url, params=None, timeout=None, headers=None, data=None):
    path = url.split("/rest/v1/")[1]; params = params or {}; prefer = headers.get("Prefer", "")
    payload = json.loads(data) if data else None
    calls.append((method, path))
    try:
        if path.startswith("rpc/"):
            fn = path[4:]
            args = ", ".join(f"{k} => %({k})s" for k in payload)
            r = conn.execute(f"select public.{fn}({args}) as v", payload).fetchone()
            return Resp(200, r["v"])
        if method == "GET":
            cols = ", ".join(ident(c) for c in params["select"].split(","))
            order = ", ".join(ident(c) for c in params["order"].split(","))
            rows = conn.execute(f"select {cols} from public.{path} order by {order} limit %s offset %s",
                                (params["limit"], params["offset"])).fetchall()
            return Resp(200, rows)
        if method == "PATCH":
            conds, vals = [], {}
            for i, (k, v) in enumerate(params.items()):      # PostgREST 필터: eq. / lt. / is.null
                op, _, arg = v.partition(".")
                if op == "is" and arg == "null": conds.append(f"{ident(k)} is null"); continue
                sql_op = {"eq": "=", "lt": "<"}[op]
                conds.append(f"{ident(k)} {sql_op} %(__w{i})s"); vals[f"__w{i}"] = arg
            sets = ", ".join(f"{ident(k)} = %({k})s" for k in payload)
            conn.execute(f"update public.{path} set {sets} where {' and '.join(conds)}", {**payload, **vals})
            return Resp(204, None)
        if method == "POST":
            rows = payload if isinstance(payload, list) else [payload]
            if not rows: return Resp(201, [])
            cols = list(rows[0]); assert all(list(r) == cols for r in rows), "PostgREST: 모든 행의 키가 같아야 함"
            ph = "(" + ", ".join(f"%({c})s" for c in cols) + ")"
            sql = f"insert into public.{path} ({', '.join(ident(c) for c in cols)}) values "
            out = []
            conf = params.get("on_conflict")
            tail = ""
            if conf:
                cc = conf.split(",")
                if "ignore-duplicates" in prefer: tail = f" on conflict ({conf}) do nothing"
                else:
                    upd = [c for c in cols if c not in cc]
                    tail = f" on conflict ({conf}) do update set " + ", ".join(f"{ident(c)} = excluded.{ident(c)}" for c in upd)
            if "return=representation" in prefer: tail += " returning *"
            with conn.cursor() as cur:
                for r in rows:
                    cur.execute(sql + ph + tail, r)
                    if "return=representation" in prefer and cur.description: out += cur.fetchall()
            return Resp(201, out if "return=representation" in prefer else None)
    except Exception as e:
        return Resp(400, {"message": str(e)})
    raise NotImplementedError(method + path)

if __name__ == "__main__":   # 다른 테스트가 fake_request 만 쓰도록 불러올 수 있게
    collect.requests.request = fake_request
    os.environ.setdefault("SUPABASE_URL", "https://fake.supabase.co"); os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "x")
    sys.argv = ["collect.py", sys.argv[1] if len(sys.argv) > 1 else "status"]
    rc = collect.main()
    from collections import Counter
    print("exit", rc, "calls", dict(Counter(m + " " + p.split("?")[0] for m, p in calls)))
