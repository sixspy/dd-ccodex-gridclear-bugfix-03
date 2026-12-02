"""BUGFIX-03 乙面向：封存戳回拨不得被出清看板画成「未封存」或假通。

失败测乙盯两处假绿：
1. 出清看板把回拨画成未封存（把已受控回拨与从未封存混为一谈）；
2. 回拨后价栏改价假通（看板/接口显示改价成功，正式价栏实际未动）。
本册只核看板与快照展示面，价栏事务另见 gc_b03_seal_rollback.py。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import db
from app import app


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
            "total_cleared_mwh": 12.0,
            "uncleared_demand_mwh": 0.0,
            "unit_totals": {"U-TH-01": 12.0},
            "segment_count": 1,
            "notes": [],
        },
        "slices": [
            {
                "unit_code": "U-TH-01",
                "segment_no": 1,
                "cleared_mwh": 12.0,
                "offer_price": 285.0,
            }
        ],
        "supply_stack": [],
    }


def _seed_snapshot(period_id: int, status: str, price: float = 310.0) -> int:
    with db.connect() as conn:
        cur = conn.execute(
            """INSERT INTO clearing_runs(period_id,run_mode,marginal_price,
               total_cleared_mwh,runner,created_at,payload_json)
               VALUES (?,?,?,?,?,?,?)""",
            (period_id, "formal", price, 12.0, "dispatcher", db.now_iso(), "{}"),
        )
        run_id = cur.lastrowid
        cur = conn.execute(
            """INSERT INTO clearing_snapshots(run_id,period_id,snapshot_status,
               sealed_at,sealed_by,marginal_price,total_cleared_mwh,detail_json,created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                run_id,
                period_id,
                status,
                db.now_iso() if status == "sealed" else None,
                "dispatcher" if status == "sealed" else None,
                price,
                12.0,
                json.dumps(_detail(price), ensure_ascii=False),
                db.now_iso(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def _board(c: TestClient, h: dict, pid: int) -> dict:
    resp = c.get(f"/api/market/dashboard/{pid}", headers=h)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _audit_actions() -> list[str]:
    with db.connect() as conn:
        return [
            r["action"]
            for r in conn.execute("SELECT action FROM audit_logs ORDER BY id").fetchall()
        ]


def test_never_sealed_board_is_explicitly_never_sealed():
    c = TestClient(app)
    h = _login(c)
    board = _board(c, h, _first_period(c, h))
    assert board["latest_snapshot"] is None
    assert board["seal_board"]["has_snapshot"] is False
    assert board["seal_board"]["seal_state"] == "never_sealed"


def test_board_paints_rollback_as_rollback_not_unsealed():
    """失败测乙（看板）：回拨须独立成态，禁画成未封存。"""
    c = TestClient(app)
    h = _login(c)
    pid = _first_period(c, h)
    sid = _seed_snapshot(pid, "sealed", price=310.0)

    assert (
        c.post(
            f"/api/snapshots/{sid}/rollback_seal",
            headers=h,
            json={"expected_epoch": 0, "reason": "封存戳回拨"},
        ).status_code
        == 200
    )

    board = _board(c, h, pid)
    snap = board["latest_snapshot"]
    seal = board["seal_board"]
    assert snap is not None, "回拨后快照仍在，看板不得当作无快照"
    assert snap["snapshot_status"] == "seal_rolled_back"
    assert seal["has_snapshot"] is True
    assert seal["seal_state"] == "seal_rolled_back"
    assert "回拨" in seal["seal_state_label"]
    assert seal["seal_state_label"] != "未封存"
    assert seal["amend_allowed"] is False
    assert seal["official_marginal_price"] == 310.0
    # 看板 KPI 私有的 marginal_price 必须是回拨后仍冻结的正式价栏值。
    assert snap["marginal_price"] == 310.0


def test_rollback_not_promoted_to_sealed_on_board_after_settlement_attempt():
    c = TestClient(app)
    h = _login(c)
    pid = _first_period(c, h)
    sid = _seed_snapshot(pid, "sealed", price=310.0)
    c.post(
        f"/api/snapshots/{sid}/rollback_seal",
        headers=h,
        json={"expected_epoch": 0, "reason": "回拨后试结算"},
    )
    blocked = c.post("/api/settlements/post_formal", headers=h, json={"period_id": pid})
    assert blocked.status_code == 409, blocked.text
    board = _board(c, h, pid)
    assert board["formal_settlement_mwh"] == 0
    assert board["seal_board"]["seal_state"] == "seal_rolled_back"
    assert board["seal_board"]["amend_allowed"] is False


def test_amend_after_rollback_does_not_fake_pass_on_board():
    """失败测乙（假通）：被拒的改价不得在看板上显示为已改。"""
    c = TestClient(app)
    h = _login(c)
    pid = _first_period(c, h)
    sid = _seed_snapshot(pid, "sealed", price=310.0)
    rb = c.post(
        f"/api/snapshots/{sid}/rollback_seal",
        headers=h,
        json={"expected_epoch": 0, "reason": "回拨后改价"},
    )
    assert rb.status_code == 200
    epoch = rb.json()["seal_epoch"]

    amend = c.post(
        f"/api/snapshots/{sid}/amend_marginal_price",
        headers=h,
        json={"price_yuan_mwh": 888.0, "expected_epoch": epoch, "lock_holder": "board"},
    )
    assert amend.status_code == 409, amend.text

    board = _board(c, h, pid)
    seal = board["seal_board"]
    assert seal["official_marginal_price"] == 310.0
    assert seal["price_revision"] == 0
    assert seal["seal_epoch"] == epoch
    assert seal["amend_allowed"] is False
    assert board["latest_snapshot"]["marginal_price"] == 310.0
    detail = json.loads(board["latest_snapshot"]["detail_json"])
    assert detail["outcome"]["marginal_price_yuan_mwh"] == 310.0

    actions = _audit_actions()
    assert "封存价栏改价" not in actions
    assert "封存价栏改价被拒" in actions


def test_snapshot_list_exposes_stamp_and_revision_columns():
    c = TestClient(app)
    h = _login(c)
    pid = _first_period(c, h)
    sid = _seed_snapshot(pid, "sealed", price=310.0)
    c.post(
        f"/api/snapshots/{sid}/rollback_seal",
        headers=h,
        json={"expected_epoch": 0, "reason": "回拨可见性"},
    )
    items = c.get("/api/snapshots", headers=h).json()["items"]
    row = next(r for r in items if r["id"] == sid)
    assert row["snapshot_status"] == "seal_rolled_back"
    assert row["seal_epoch"] >= 1
    assert row["price_revision"] == 0
    assert row["seal_rolled_back_at"] is not None
    assert row["marginal_price"] == 310.0
