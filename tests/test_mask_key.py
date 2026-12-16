"""오류 메시지에 공공데이터 인증키가 남지 않는지 검증. 네트워크·DB 불필요.

  python tests/test_mask_key.py
"""
import os
import sys
from urllib.parse import quote, quote_plus
from unittest import mock

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import collect

KEYS = {
    "기호가 섞인 키": "FAKE+key/with=symbols+AND/more==",
    "영문·숫자 키": "0123fake4567key89",
    "이미 인코딩된 키": "FAKE%2Bkey%2Fencoded%3D%3D",
}


def http_500(url, params=None, timeout=None):
    r = requests.Response()
    r.status_code, r.reason = 500, "Server Error"
    r.url = requests.Request("GET", url, params=params).prepare().url
    return r


def conn_error(url, params=None, timeout=None):
    path = requests.Request("GET", url, params=params).prepare().path_url
    raise requests.ConnectionError(f"HTTPSConnectionPool(host='x', port=443): Max retries exceeded with url: {path}")


def echo_raw(url, params=None, timeout=None):
    raise RuntimeError("SERVICE KEY ERROR: " + params["serviceKey"])


ok = True
for kname, key in KEYS.items():
    for fake in (http_500, conn_error, echo_raw):
        with mock.patch.dict(os.environ, {"DATA_GO_KR_SERVICE_KEY": key}), \
             mock.patch.object(collect.requests, "get", fake), mock.patch.object(collect.time, "sleep"):
            try:
                collect.api_page("getChargerStatus", {"zscode": "11500"}, 1)
                msg = None
            except RuntimeError as e:
                msg = str(e)
        forms = {key, quote(key), quote(key, safe=""), quote_plus(key)}
        good = msg is not None and "***" in msg and not any(f in msg for f in forms)
        ok &= good
        print(("OK  " if good else "FAIL") + f" {kname} / {fake.__name__}" + ("" if good else f"  {msg}"))
print("ALL OK" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
