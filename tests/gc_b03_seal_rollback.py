"""BUGFIX-03 甲案：封存戳回拨后正式价栏禁改。

失败测甲：封存戳回拨后，正式价栏（clearing_snapshots.marginal_price）
仍被改。正确行为是回拨后的价栏改写整笔事务失败，正式价栏零脏改。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import db
import snapshots_svc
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
            "total_cleared_mwh": 10.0,
            "uncleared_demand_mwh": 0.0,
            "unit_totals": {"U-TH-01": 10.0},
            "segment_count": 1,
            "notes": [],
        },
        "slices": [
            {
                "unit_code": "U-TH-01",
                "segment_no": 1,
                "cleared_mwh": 10.0,
                "offer_price": 285.0,
            }
        ],
        "supply_stack": [],
    }


def _seed_sealed(period_id: int, price: float = 310.0) -> int:
    """直接落一条已封存快照，隔离闸门/出清链，单盯封存价栏。"""
    with db.connect() as conn:
        cur = conn.execute(
            """INSERT INTO clearing_runs(period_id,run_mode,marginal_price,
               total_cleared_mwh,runner,created_at,payload_json)
               VALUES (?,?,?,?,?,?,?)""",
            (period_id, "formal", price, 10.0, "dispatcher", db.now_iso(), "{}"),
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
                10.0,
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


def _audit_actions() -> list[str]:
    with db.connect() as conn:
        rows = conn.execute("SELECT action FROM audit_logs ORDER BY id").fetchall()
    return [r["action"] for r in rows]


def test_amend_while_sealed_writes_price_and_revision_together():
    c = TestClient(app)
    h = _login(c)
    sid = _seed_sealed(_first_period(c, h))

    resp = c.post(
        f"/api/snapshots/{sid}/amend_marginal_price",
        headers=h,
        json={"price_yuan_mwh": 455.5, "expected_epoch": 0},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["price_revision"] == 1

    row = _row(sid)
    assert row["marginal_price"] == 455.5
    assert row["price_revision"] == 1
    assert row["snapshot_status"] == "sealed"
    assert json.loads(row["detail_json"])["outcome"]["marginal_price_yuan_mwh"] == 455.5
    assert "封存价栏改价" in _audit_actions()


def test_rollback_then_amend_is_forbidden_and_price_column_stays_clean():
    """失败测甲：回拨后正式价栏仍被改。"""
    c = TestClient(app)
    h = _login(c)
    sid = _seed_sealed(_first_period(c, h))
    price_before = _row(sid)["marginal_price"]

    rb = c.post(
        f"/api/snapshots/{sid}/rollback_seal",
        headers=h,
        json={"expected_epoch": 0, "reason": "封存戳误录"},
    )
    assert rb.status_code == 200, rb.text
    body = rb.json()
    assert body["snapshot_status"] == "seal_rolled_back"
    new_epoch = body["seal_epoch"]
    assert new_epoch > 0

    # 旧戳与新戳都必须被单向核验拒绝，不能有任一路径改写正式价栏。
    for epoch in (0, new_epoch):
        resp = c.post(
            f"/api/snapshots/{sid}/amend_marginal_price",
            headers=h,
            json={"price_yuan_mwh": 999.0, "expected_epoch": epoch},
        )
        assert resp.status_code == 409, resp.text
        assert "回拨" in resp.json()["detail"] or "封存" in resp.json()["detail"]

    row = _row(sid)
    assert row["snapshot_status"] == "seal_rolled_back"
    assert row["marginal_price"] == price_before
    assert row["price_revision"] == 0
    assert json.loads(row["detail_json"])["outcome"]["marginal_price_yuan_mwh"] == price_before
    assert "回拨封存戳" in _audit_actions()


def test_rolled_back_snapshot_cannot_be_resealed_under_old_stamp():
    c = TestClient(app)
    h = _login(c)
    sid = _seed_sealed(_first_period(c, h))
    assert (
        c.post(
            f"/api/snapshots/{sid}/rollback_seal",
            headers=h,
            json={"expected_epoch": 0, "reason": "重跑前回拨"},
        ).status_code
        == 200
    )
    again = c.post(f"/api/snapshots/{sid}/seal", headers=h)
    assert again.status_code == 409, again.text
    assert _row(sid)["snapshot_status"] == "seal_rolled_back"


def test_price_write_and_history_share_one_transaction(monkeypatch):
    """封存戳与价栏须同事务：中途失败则价栏与价栏修订一起回滚。"""
    c = TestClient(app)
    h = _login(c)
    sid = _seed_sealed(_first_period(c, h))
    before = _row(sid)

    def boom(*args, **kwargs):
        raise RuntimeError("变更留痕落库失败")

    monkeypatch.setattr(snapshots_svc, "write_history", boom)
    with pytest.raises(RuntimeError):
        c.post(
            f"/api/snapshots/{sid}/amend_marginal_price",
            headers=h,
            json={"price_yuan_mwh": 777.0, "expected_epoch": 0},
        )

    after = _row(sid)
    assert after["marginal_price"] == before["marginal_price"]
    assert after["price_revision"] == before["price_revision"]
    assert after["seal_epoch"] == before["seal_epoch"]
    assert after["snapshot_status"] == "sealed"


def test_rollback_stamp_and_status_share_one_transaction(monkeypatch):
    c = TestClient(app)
    h = _login(c)
    sid = _seed_sealed(_first_period(c, h))
    before = _row(sid)
    assert before["seal_epoch"] == 0

    def boom(*args, **kwargs):
        raise RuntimeError("变更留痕落库失败")

    monkeypatch.setattr(snapshots_svc, "write_history", boom)
    with pytest.raises(RuntimeError):
        c.post(
            f"/api/snapshots/{sid}/rollback_seal",
            headers=h,
            json={"expected_epoch": 0, "reason": "回拨失败注入"},
        )

    after = _row(sid)
    assert after["snapshot_status"] == "sealed"
    assert after["seal_epoch"] == before["seal_epoch"]
    assert after["sealed_at"] == before["sealed_at"]
    assert after["seal_rolled_back_at"] is None


def test_rollback_freezes_formal_settlement_despite_older_sealed_snapshot():
    """回拨后正式口径冻结：不得回退到更早的已封存快照继续结算。"""
    c = TestClient(app)
    h = _login(c)
    pid = _first_period(c, h)
    older = _seed_sealed(pid, price=300.0)
    newer = _seed_sealed(pid, price=330.0)
    assert (
        c.post(
            f"/api/snapshots/{newer}/rollback_seal",
            headers=h,
            json={"expected_epoch": 0, "reason": "最新封存戳回拨"},
        ).status_code
        == 200
    )
    post = c.post("/api/settlements/post_formal", headers=h, json={"period_id": pid})
    assert post.status_code == 409, post.text
    # 两份快照均未被封存链以外的动作改写。
    assert _row(older)["marginal_price"] == 300.0
    assert _row(newer)["marginal_price"] == 330.0


def test_full_formal_flow_rollback_freezes_official_price_column():
    c = TestClient(app)
    h = _login(c)
    pid = _first_period(c, h)
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    )
    assert run.status_code == 200, run.text
    sid = run.json()["snapshot_id"]

    seal = c.post(f"/api/snapshots/{sid}/seal", headers=h)
    assert seal.status_code == 200, seal.text
    epoch = seal.json()["seal_epoch"]
    assert epoch == 1
    before = _row(sid)["marginal_price"]

    rb = c.post(
        f"/api/snapshots/{sid}/rollback_seal",
        headers=h,
        json={"expected_epoch": epoch, "reason": "封存戳回拨"},
    )
    assert rb.status_code == 200, rb.text

    amend = c.post(
        f"/api/snapshots/{sid}/amend_marginal_price",
        headers=h,
        json={"price_yuan_mwh": before + 100.0, "expected_epoch": rb.json()["seal_epoch"]},
    )
    assert amend.status_code == 409, amend.text
    assert _row(sid)["marginal_price"] == before
