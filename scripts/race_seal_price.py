"""BUGFIX-03 双会话脚本：两个会话同时抢「回拨改价卡位」打封存价栏。

用法（须先起后端，或本脚本自带 uvicorn）：
    python scripts/race_seal_price.py [--base-url http://127.0.0.1:8000]

判据：同一 race_gc_b03_seal_price 卡位下，恰好一路 200、另一路 409，
正式价栏只出现一路改价（单修订、单价格）。
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import urllib.error
import urllib.request

RACE_SLOT = "race_gc_b03_seal_price"


def _call(base: str, method: str, path: str, token: str | None, body: dict | None, session: str | None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if session:
        req.add_header("X-Seal-Session", session)
        req.add_header("X-Seal-Slot", RACE_SLOT)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") or "{}"
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return exc.code, payload


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    base = args.base_url.rstrip("/")

    status, login = _call(
        base, "POST", "/api/login", None,
        {"username": "dispatcher", "password": "grid123"}, None,
    )
    if status != 200:
        print(f"登录失败 {status}: {login}", file=sys.stderr)
        return 2
    token = login["token"]

    _, periods = _call(base, "GET", "/api/market/periods", token, None, None)
    period_id = periods["items"][0]["id"]

    # 直接取一条已封存快照；缺则走完整出清→封存链。
    _, snaps = _call(base, "GET", "/api/snapshots", token, None, None)
    sealed = [s for s in snaps["items"] if s["period_id"] == period_id and s["snapshot_status"] == "sealed"]
    if not sealed:
        _call(base, "POST", f"/api/gates/{period_id}/close", token, None, None)
        st, run = _call(
            base, "POST", "/api/clearings/run", token,
            {"period_id": period_id, "run_mode": "formal"}, None,
        )
        if st != 200:
            print(f"正式出清失败 {st}: {run}", file=sys.stderr)
            return 2
        sid = run["snapshot_id"]
        st, _ = _call(base, "POST", f"/api/snapshots/{sid}/seal", token, None, None)
        if st != 200:
            print(f"封存失败 {st}", file=sys.stderr)
            return 2
        _, snaps = _call(base, "GET", "/api/snapshots", token, None, None)
        sealed = [s for s in snaps["items"] if s["id"] == sid]
    target = sealed[0]
    sid = target["id"]
    epoch = target["seal_epoch"]
    before = target["marginal_price"]

    results = {}

    def worker(name: str, price: float):
        results[name] = _call(
            base, "POST", f"/api/snapshots/{sid}/amend_marginal_price", token,
            {"price_yuan_mwh": price, "expected_epoch": epoch}, name,
        )

    threads = [
        threading.Thread(target=worker, args=("session-A", before + 11.0)),
        threading.Thread(target=worker, args=("session-B", before + 22.0)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = [n for n, (st, _) in results.items() if st == 200]
    denied = [n for n, (st, _) in results.items() if st == 409]
    print("争用结果:", {n: st for n, (st, _) in results.items()})

    _, after = _call(base, "GET", "/api/snapshots", token, None, None)
    row = next(s for s in after["items"] if s["id"] == sid)
    print(
        f"正式价栏 before={before} after={row['marginal_price']} "
        f"revision={row['price_revision']} epoch={row['seal_epoch']}"
    )

    if len(ok) != 1 or len(denied) != 1:
        print("FAIL: 回拨改价双成或双败，卡位未起到互斥", file=sys.stderr)
        return 1
    if row["price_revision"] != 1:
        print("FAIL: 价栏修订数不为 1，出现叠加改写", file=sys.stderr)
        return 1
    winner_price = before + (11.0 if ok[0] == "session-A" else 22.0)
    if abs(row["marginal_price"] - winner_price) > 1e-9:
        print("FAIL: 正式价栏值非胜方改价", file=sys.stderr)
        return 1
    print(f"PASS: 卡位互斥成立，胜方 {ok[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
