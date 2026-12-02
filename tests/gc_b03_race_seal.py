"""BUGFIX-03 争用：双会话抢「回拨改价卡位」，只许一路成。

失败测（争用）盯：回拨改价双成。甲案要求同一卡位下
回拨/改价串行，第二路必须 409 并留「争用失败」痕，正式价栏
不得出现两笔叠加改写。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import db
from app import app

RACE_SLOT = "race_gc_b03_seal_price"


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "t.db")
    db.init_db()
    yield


def _login(c: TestClient, user: str = "dispatcher", password: str = "grid123") -> dict:
    tok = c.post(
        "/api/login", json={"username": user, "password": password}
    ).json()["token"]
    return {"Authorization": "Bearer " + tok}


def _first_period(c: TestClient, h: dict) -> int:
    return c.get("/api/market/periods", headers=h).json()["items"][0]["id"]


def _detail(price: float) -> dict:
    return {
        "outcome": {
            "marginal_price_yuan_mwh": price,
            "total_cleared_mwh": 9.0,
            "uncleared_demand_mwh": 0.0,
            "unit_totals": {"U-TH-01": 9.0},
            "segment_count": 1,
            "notes": [],
        },
        "slices": [
            {
                "unit_code": "U-TH-01",
                "segment_no": 1,
                "cleared_mwh": 9.0,
                "offer_price": 285.0,
            }
        ],
        "supply_stack": [],
    }


def _seed_sealed(period_id: int, price: float = 310.0) -> int:
    with db.connect() as conn:
        cur = conn.execute(
            """INSERT INTO clearing_runs(period_id,run_mode,marginal_price,
               total_cleared_mwh,runner,created_at,payload_json)
               VALUES (?,?,?,?,?,?,?)""",
            (period_id, "formal", price, 9.0, "dispatcher", db.now_iso(), "{}"),
        )
        run_id = cur.lastrowid
        cur = conn.execute(
            """INSERT INTO clearing_snapshots(run_id,period_id,snapshot_status,
               sealed_at,sealed_by,marginal_price,total_cleared_mwh,detail_json,created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                run_id,
                period_id,
                "sealed",
                db.now_iso(),
                "dispatcher",
                price,
                9.0,
                json.dumps(_detail(price), ensure_ascii=False),
                db.now_iso(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def _row(snapshot_id: int) -> dict:
    with db.connect() as conn:
        found = conn.execute(
            "SELECT * FROM clearing_snapshots WHERE id=?", (snapshot_id,)
        ).fetchone()
    return dict(found)


def _actions() -> list[str]:
    with db.connect() as conn:
        return [
            r["action"]
            for r in conn.execute("SELECT action FROM audit_logs ORDER BY id").fetchall()
        ]


def _headers(h: dict, session: str) -> dict:
    return {**h, "X-Seal-Session": session, "X-Seal-Slot": RACE_SLOT}


def test_two_sessions_race_only_one_amend_wins():
    c = TestClient(app)
    h = _login(c)
    sid = _seed_sealed(_first_period(c, h))
    before = _row(sid)["marginal_price"]

    a = _headers(h, "session-A")
    b = _headers(h, "session-B")

    # A 先抢到卡位并持有（不释放）；B 同卡位改价必须被拒。
    ra = c.post(
        f"/api/snapshots/{sid}/amend_marginal_price",
        headers=a,
        json={"price_yuan_mwh": 411.0, "expected_epoch": 0},
    )
    assert ra.status_code == 200, ra.text

    rb = c.post(
        f"/api/snapshots/{sid}/amend_marginal_price",
        headers=b,
        json={"price_yuan_mwh": 522.0, "expected_epoch": 0},
    )
    assert rb.status_code == 409, rb.text
    assert "卡位" in rb.json()["detail"]

    row = _row(sid)
    assert row["marginal_price"] == 411.0
    assert row["price_revision"] == 1
    assert row["marginal_price"] != 522.0
    assert row["marginal_price"] != before
    assert "争用失败" in _actions()


def test_race_rollback_and_amend_not_both_win():
    c = TestClient(app)
    h = _login(c)
    sid = _seed_sealed(_first_period(c, h))
    price_before = _row(sid)["marginal_price"]

    a = _headers(h, "session-A")
    b = _headers(h, "session-B")

    rb = c.post(
        f"/api/snapshots/{sid}/rollback_seal",
        headers=a,
        json={"expected_epoch": 0, "reason": "回拨占位"},
    )
    assert rb.status_code == 200, rb.text
    epoch_after = rb.json()["seal_epoch"]

    # A 让出卡位后，B 仍不得改用回拨后的纪元改价：回拨后价栏冻结。
    assert c.post(f"/api/snapshots/{sid}/release_slot", headers=a).status_code == 200

    am = c.post(
        f"/api/snapshots/{sid}/amend_marginal_price",
        headers=b,
        json={"price_yuan_mwh": 999.0, "expected_epoch": epoch_after},
    )
    assert am.status_code == 409, am.text
    assert "回拨" in am.json()["detail"]

    row = _row(sid)
    assert row["snapshot_status"] == "seal_rolled_back"
    assert row["marginal_price"] == price_before
    assert row["price_revision"] == 0
    assert "回拨封存戳" in _actions()
    assert "封存价栏改价被拒" in _actions()


def test_stale_epoch_second_writer_rejected_after_first_amend():
    c = TestClient(app)
    h = _login(c)
    sid = _seed_sealed(_first_period(c, h))

    a = _headers(h, "session-A")
    b = _headers(h, "session-B")

    first = c.post(
        f"/api/snapshots/{sid}/amend_marginal_price",
        headers=a,
        json={"price_yuan_mwh": 420.0, "expected_epoch": 0},
    )
    assert first.status_code == 200
    # A 释放卡位后，B 持过期/伪造封存戳抢入，须被单向核验拒绝。
    rel = c.post(f"/api/snapshots/{sid}/release_slot", headers=a)
    assert rel.status_code == 200

    second = c.post(
        f"/api/snapshots/{sid}/amend_marginal_price",
        headers=b,
        json={"price_yuan_mwh": 530.0, "expected_epoch": 7},
    )
    assert second.status_code == 409
    assert "核验失败" in second.json()["detail"]
    row = _row(sid)
    assert row["marginal_price"] == 420.0
    assert row["price_revision"] == 1
