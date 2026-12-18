"""아파트 전기차 충전기 상태 이력 수집기 (한국환경공단 EvCharger API → Supabase)

사용법
  python collect.py status   # 5분마다: 최근 10분 사이 상태가 바뀐 충전기 → status_event, 가공 함수 실행
  python collect.py info     # 하루 1번: 충전소·충전기 목록 동기화 + 전체 상태 스냅샷 → status_event,
                             #           월 집계 갱신 후 35일 지난 시간 집계 삭제

환경변수
  DATA_GO_KR_SERVICE_KEY      공공데이터포털 인증키 (필수)
  SUPABASE_URL                https://xxxx.supabase.co (필수)
  SUPABASE_SERVICE_ROLE_KEY   service_role 키 (필수)
  EV_ZSCODES                  수집할 시군구 코드, 쉼표 구분 (기본 11500,11680 = 강서구, 강남구)
  EV_KIND / EV_KIND_DETAIL    충전소 구분 (기본 H0 / H001 = 아파트)
  EV_KEEP_DAYS                usage_hourly 보관 일수 (기본 35, 최소 33)
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, quote_plus

import requests

API = "https://apis.data.go.kr/B552584/EvCharger/"
ZSCODES = [z.strip() for z in os.environ.get("EV_ZSCODES", "11500,11680").split(",") if z.strip()]
KIND = os.environ.get("EV_KIND", "H0")
KIND_DETAIL = os.environ.get("EV_KIND_DETAIL", "H001")
PERIOD_MIN = 10            # getChargerStatus 최대 조회 범위(분). 실행 간격(5분)보다 넓게 잡아 한 번 빠져도 메운다
ROWS = 9999                # 한 페이지 최대 건수
BATCH = 1000               # Supabase 한 번에 보내는 행 수
KEEP_DAYS = int(os.environ.get("EV_KEEP_DAYS", "35"))   # usage_hourly 보관 일수 (33 이상)
KST = timezone(timedelta(hours=9))

# 공공 API 를 기다리는 방법 (모드별). API 가 가끔 응답 없이 멈춘다.
# status 는 GitHub 작업 제한 8분 안에 두 구를 모두 끝내야 하므로 짧게 둔다
#   (최악 약 2분. 예전에는 90초 × 4번 + 쉬는 시간 = 약 7분 → 다음 구가 제한 시간에 걸려 중단되고 다음 실행들이 밀렸다).
# info 는 한 페이지가 크고(최대 9999건) 작업 제한이 20분이라 넉넉하게 둔다.
API_WAIT = {
    "status": {"timeout": (10, 30), "tries": 3, "pause": 3},
    "info":   {"timeout": (10, 90), "tries": 4, "pause": 5},
}
api_wait = API_WAIT["status"]
STALE_RUN_MIN = 30         # 이보다 오래 끝나지 않은 실행 기록 = 작업이 강제로 끝난 것 (info 작업 제한 20분보다 길게)


# ---------------------------------------------------------------------
# 값 변환
# ---------------------------------------------------------------------
def s(v):
    v = "" if v is None else str(v).strip()
    return v or None


def ts(v):
    """'20261215150251'(KST) → ISO 8601. 형식이 다르면 None."""
    v = s(v)
    if not v or len(v) != 14 or not v.isdigit():
        return None
    try:
        return datetime.strptime(v, "%Y%m%d%H%M%S").replace(tzinfo=KST).isoformat()
    except ValueError:
        return None


def num(v, cast):
    try:
        return cast(s(v)) if s(v) is not None else None
    except ValueError:
        return None


_ROAD = re.compile(r"^(?:\S+(?:특별시|광역시|특별자치시|특별자치도|도)\s+|서울시?\s+)?(?:\S+시\s+)?(\S+[구군])\s+"
                   r"(?:[가-힣0-9]+[동가]\s+)?([가-힣0-9.]+(?:로|길))\s*(\d+)(?:-(\d+))?")
_JIBUN = re.compile(r"^(?:\S+(?:특별시|광역시|특별자치시|특별자치도|도)\s+|서울시?\s+)?(?:\S+시\s+)?(\S+[구군])\s+"
                    r"([가-힣0-9]+[동가리])\s*(?:산\s*)?(\d+)(?:-(\d+))?")


def norm_addr(addr):
    """주소를 '구 + 도로명 + 건물번호'로 정리. 지번만 있으면 '구 + 동 + 번지 (지번)'."""
    a = re.sub(r"\s+", " ", (addr or "").strip())
    for rx, suffix in ((_ROAD, ""), (_JIBUN, " (지번)")):
        m = rx.match(a)
        if m:
            sub = f"-{m[4]}" if m[4] and m[4] != "0" else ""
            return f"{m[1]} {m[2]} {m[3]}{sub}{suffix}"
    return a


# ---------------------------------------------------------------------
# 공공데이터 API
# ---------------------------------------------------------------------
def mask_key(text, key):
    """오류 메시지에서 인증키를 가린다. 공개 저장소는 Actions 로그도 공개된다.

    requests 의 오류 메시지에는 요청 URL 이 들어가고, 거기서는 키의 + / = 가 %2B 등으로 바뀌어 있다.
    """
    for form in sorted({key, quote(key), quote(key, safe=""), quote_plus(key)}, key=len, reverse=True):
        if form:
            text = text.replace(form, "***")
    return re.sub(r"(serviceKey=)[^&\s'\"]+", r"\1***", text, flags=re.I)


def api_page(op, params, page):
    key = os.environ["DATA_GO_KR_SERVICE_KEY"]
    q = {"serviceKey": key, "dataType": "JSON", "pageNo": page, "numOfRows": ROWS, **params}
    last = None
    for attempt in range(api_wait["tries"]):
        try:
            r = requests.get(API + op, params=q, timeout=api_wait["timeout"])
            r.raise_for_status()
            try:
                body = r.json()
            except ValueError:   # 인증키·트래픽 오류는 JSON 요청에도 XML 로 온다
                raise RuntimeError("JSON 이 아닌 응답: " + r.text[:300])
            body = body.get("response", body)
            head = body.get("header", body)
            if str(head.get("resultCode", "")) != "00":
                raise RuntimeError(f"API 오류 {head.get('resultCode')} {head.get('resultMsg')}")
            items = body.get("body", body).get("items") or {}
            items = items.get("item") or [] if isinstance(items, dict) else items
            return int(head.get("totalCount") or 0), [items] if isinstance(items, dict) else items
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt + 1 < api_wait["tries"]:
                time.sleep(api_wait["pause"] * (attempt + 1))
    raise RuntimeError(mask_key(str(last), key))


def api_all(op, params):
    rows, page = [], 1
    while page <= 50:
        total, items = api_page(op, params, page)
        rows.extend(items)
        if not items or len(rows) >= total:
            return total, rows
        page += 1
    return total, rows


# ---------------------------------------------------------------------
# Supabase REST
# ---------------------------------------------------------------------
def sb(method, path, payload=None, prefer="return=minimal", params=None):
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    url = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/" + path
    headers = {"apikey": key, "Authorization": "Bearer " + key, "Content-Type": "application/json", "Prefer": prefer}
    for attempt in range(3):
        r = requests.request(method, url, params=params, timeout=120, headers=headers,
                             data=None if payload is None else json.dumps(payload, ensure_ascii=False))
        if r.status_code < 300:
            wants_body = method == "GET" or "return=representation" in prefer
            return r.json() if wants_body and r.content else None
        if r.status_code < 500 or attempt == 2:
            raise RuntimeError(f"Supabase {method} {path} {r.status_code}: {r.text[:400]}")
        time.sleep(5 * (attempt + 1))


def sb_upsert(table, rows, on_conflict, ignore=False):
    mode = "ignore-duplicates" if ignore else "merge-duplicates"
    for i in range(0, len(rows), BATCH):
        sb("POST", table, rows[i:i + BATCH], f"resolution={mode},return=minimal", {"on_conflict": on_conflict})


def sb_select_all(table, select, order):
    out, offset = [], 0
    while True:   # Supabase 는 한 번에 최대 1000행만 돌려준다
        part = sb("GET", table, params={"select": select, "order": order, "limit": 1000, "offset": offset})
        out.extend(part)
        if len(part) < 1000:
            return out
        offset += 1000


def sb_rpc(fn, **args):
    return sb("POST", "rpc/" + fn, args, "return=representation")


# ---------------------------------------------------------------------
# 수집
# ---------------------------------------------------------------------
def event_rows(items, source, run_id):
    seen, out = set(), []
    for it in items:
        row = {"stat_id": s(it.get("statId")), "chger_id": s(it.get("chgerId")), "stat": s(it.get("stat")),
               "stat_upd_dt": ts(it.get("statUpdDt")), "last_tsdt": ts(it.get("lastTsdt")),
               "last_tedt": ts(it.get("lastTedt")), "now_tsdt": ts(it.get("nowTsdt")),
               "source": source, "run_id": run_id}
        k = (row["stat_id"], row["chger_id"], row["stat_upd_dt"], row["stat"])
        if None in k or k in seen:
            continue
        seen.add(k)
        out.append(row)
    return out


def start_run(api, zscode):
    row = {"api": api, "zscode": zscode, "started_at": datetime.now(timezone.utc).isoformat(),
           "period_min": PERIOD_MIN if api == "status" else None, "ok": False}
    return sb("POST", "collection_run", [row], "return=representation")[0]["run_id"]


def finish_run(run_id, **fields):
    fields["finished_at"] = datetime.now(timezone.utc).isoformat()
    sb("PATCH", "collection_run", fields, params={"run_id": f"eq.{run_id}"})


def mark_abandoned_runs():
    """작업이 제한 시간에 걸려 강제로 끝나면 finish_run 이 불리지 못해 '끝난 시각·오류 없음' 으로 남는다.
    오래된 그런 기록에 이유를 적어 둔다 (ok 는 이미 false, finished_at 은 실제로 모르므로 비워 둔다)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=STALE_RUN_MIN)).isoformat()
    sb("PATCH", "collection_run", {"error": "작업이 제한 시간에 걸려 중단됨 (끝난 시각 모름)"},
       params={"finished_at": "is.null", "error": "is.null", "started_at": f"lt.{cutoff}"})


def collect_status(zscode):
    run_id = start_run("status", zscode)
    try:
        total, items = api_all("getChargerStatus", {"period": PERIOD_MIN, "zcode": zscode[:2], "zscode": zscode,
                                                    "kind": KIND, "kindDetail": KIND_DETAIL})
        ev = event_rows(items, "status", run_id)
        sb_upsert("status_event", ev, "stat_id,chger_id,stat_upd_dt,stat", ignore=True)
        finish_run(run_id, ok=True, total_count=total, fetched=len(items), inserted=len(ev))
        return f"{zscode}: 상태변경 {len(items)}건"
    except Exception as e:
        finish_run(run_id, ok=False, error=str(e)[:500])
        raise


def sync_complexes(items, zscode):
    """새 주소는 단지를 자동으로 만들고 complex_address 에 등록. {norm_addr: complex_id} 반환."""
    amap = {}
    for r in sb_select_all("complex_address", "zscode,norm_addr,complex_id", "zscode,norm_addr"):
        if r["zscode"] == zscode:
            amap[r["norm_addr"]] = r["complex_id"]
    new = {}
    for it in items:
        k = norm_addr(it.get("addr"))
        if k and k not in amap and k not in new:
            nm = re.sub(r"\s+", " ", s(it.get("statNm")) or k)
            new[k] = {"zscode": zscode, "norm_addr": k, "name": nm,
                      "lat": num(it.get("lat"), float), "lng": num(it.get("lng"), float),
                      "building_type": "오피스텔" if "오피스텔" in nm else "아파트",
                      "note": "수집 중 자동 생성"}
    if new:
        made = []
        rows = list(new.values())
        for i in range(0, len(rows), BATCH):
            made += sb("POST", "apt_complex", rows[i:i + BATCH],
                       "resolution=merge-duplicates,return=representation", {"on_conflict": "zscode,norm_addr"})
        ids = {m["norm_addr"]: m["complex_id"] for m in made}
        sb_upsert("complex_address", [{"zscode": zscode, "norm_addr": k, "complex_id": ids[k]} for k in new],
                  "zscode,norm_addr")
        amap.update({k: ids[k] for k in new})
    return amap, len(new)


def collect_info(zscode):
    run_id = start_run("info", zscode)
    try:
        total, items = api_all("getChargerInfo", {"zcode": zscode[:2], "zscode": zscode,
                                                  "kind": KIND, "kindDetail": KIND_DETAIL})
        now = datetime.now(timezone.utc).isoformat()
        amap, created = sync_complexes(items, zscode)

        ops, stations, chargers = {}, {}, {}
        for it in items:
            bid = s(it.get("busiId"))
            if bid:
                ops[bid] = {"busi_id": bid, "bnm": s(it.get("bnm")), "busi_nm": s(it.get("busiNm")),
                            "busi_call": s(it.get("busiCall")), "updated_at": now}
            sid = s(it.get("statId"))
            if not sid:
                continue
            stations[sid] = {
                "stat_id": sid, "complex_id": amap.get(norm_addr(it.get("addr"))), "busi_id": bid,
                "stat_nm": s(it.get("statNm")), "addr": s(it.get("addr")), "addr_detail": s(it.get("addrDetail")),
                "location": s(it.get("location")), "lat": num(it.get("lat"), float), "lng": num(it.get("lng"), float),
                "zcode": s(it.get("zcode")), "zscode": s(it.get("zscode")), "kind": s(it.get("kind")),
                "kind_detail": s(it.get("kindDetail")), "use_time": s(it.get("useTime")),
                "parking_free": s(it.get("parkingFree")), "limit_yn": s(it.get("limitYn")),
                "limit_detail": s(it.get("limitDetail")), "del_yn": s(it.get("delYn")), "last_seen_at": now}
            cid = s(it.get("chgerId"))
            if cid:
                chargers[(sid, cid)] = {
                    "stat_id": sid, "chger_id": cid, "chger_type": s(it.get("chgerType")),
                    "output_kw": num(it.get("output"), int), "method": s(it.get("method")),
                    "power_type": s(it.get("powerType")), "install_year": num(it.get("year"), int),
                    "floor_num": s(it.get("floorNum")), "floor_type": s(it.get("floorType")),
                    "maker": s(it.get("maker")), "del_yn": s(it.get("delYn")), "last_seen_at": now}

        sb_upsert("operator", list(ops.values()), "busi_id")
        sb_upsert("station", list(stations.values()), "stat_id")
        sb_upsert("charger", list(chargers.values()), "stat_id,chger_id")
        ev = event_rows(items, "info", run_id)   # 전체 상태 스냅샷 = 상태 구간의 기준점
        sb_upsert("status_event", ev, "stat_id,chger_id,stat_upd_dt,stat", ignore=True)
        finish_run(run_id, ok=True, total_count=total, fetched=len(items), inserted=len(ev))
        return f"{zscode}: 충전기 {len(chargers)}대, 충전소 {len(stations)}곳, 새 단지 {created}곳"
    except Exception as e:
        finish_run(run_id, ok=False, error=str(e)[:500])
        raise


def refresh(hours_back):
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=hours_back)).isoformat()
    to = now.replace(minute=0, second=0, microsecond=0)          # 끝난 시간대까지만 집계
    frm = to - timedelta(hours=hours_back)
    a = sb_rpc("refresh_charging_sessions", p_since=since)
    b = sb_rpc("refresh_status_intervals", p_since=since)
    c = sb_rpc("refresh_usage_hourly", p_from=frm.isoformat(), p_to=to.isoformat())
    return f"가공: 세션 {a}, 상태구간 {b}, 시간집계 {c}"


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "status"
    if mode not in ("status", "info"):
        print("사용법: python collect.py [status|info]")
        return 2
    global api_wait
    api_wait = API_WAIT[mode]
    ok = True
    try:
        mark_abandoned_runs()
    except Exception as e:  # noqa: BLE001  기록 정리가 실패해도 수집은 한다
        print(f"중단된 실행 기록 정리 실패 - {e}", file=sys.stderr)
    for z in ZSCODES:
        try:
            print(collect_status(z) if mode == "status" else collect_info(z))
        except Exception as e:  # noqa: BLE001  한 구가 실패해도 다른 구는 계속
            ok = False
            print(f"{z}: 실패 - {e}", file=sys.stderr)
    try:   # 실행이 몇 번 빠져도 메워지도록 넉넉한 구간을 다시 계산
        print(refresh(6 if mode == "status" else 48))
        if mode == "info":   # 하루 1번: 월 집계로 옮기고 35일 지난 시간 집계 삭제
            print("정리:", sb_rpc("maintain_usage", p_keep_days=KEEP_DAYS))
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"가공 실패 - {e}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
