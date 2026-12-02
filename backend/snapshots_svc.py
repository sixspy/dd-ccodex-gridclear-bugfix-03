"""出清快照封存：封存后方许正式结算回写；封存戳回拨禁改边际价（甲案）。

甲案约束：
- 封存戳单向核验（seal_epoch 只增不减）与价栏改写必须同事务；
- 封存戳被回拨后，正式价栏 marginal_price 冻结，任何改价事务整笔失败；
- 不许「只改价文字」：detail_json 与正式价栏同批落库，禁止口径分叉；
- 回拨改价须先抢「卡位」（row_locks），双会话争用只许一路成。
"""
from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from auth import AuthHeader, require_dispatcher
from db import connect, now_iso, seal_board_state, write_audit, write_history

router = APIRouter(tags=["snapshots"])

# 回拨改价卡位：同一快照（或显式卡位键）串行，双路抢位只允许一路成。
SNAP_SLOT_PREFIX = "snap_seal_slot"
RACE_SLOT_KEY = "race_gc_b03_seal_price"


def slot_key(snapshot_id: int, override: str | None = None) -> str:
    return override or f"{SNAP_SLOT_PREFIX}:{snapshot_id}"


class SealStampIn(BaseModel):
    expected_epoch: int = Field(ge=0)


class RollbackSealIn(BaseModel):
    expected_epoch: int = Field(ge=0)
    reason: str = ""


class AmendMarginalIn(BaseModel):
    price_yuan_mwh: float
    expected_epoch: int = Field(ge=0)


def _holder(user: str, session: str | None) -> str:
    return f"{user}@{session}" if session else user


def _fetch(conn: sqlite3.Connection, snapshot_id: int) -> sqlite3.Row:
    snap = conn.execute(
        "SELECT * FROM clearing_snapshots WHERE id=?", (snapshot_id,)
    ).fetchone()
    if not snap:
        raise HTTPException(404, "出清快照不存在")
    return snap


def _claim_slot(
    conn: sqlite3.Connection, key: str, holder: str
) -> None:
    """抢回拨改价卡位；抢不到则记争用痕并拒。"""
    busy = conn.execute(
        "SELECT holder FROM row_locks WHERE lock_key=?", (key,)
    ).fetchone()
    if busy and busy["holder"] != holder:
        write_audit(conn, holder, "争用失败", key, {"holder": busy["holder"]})
        conn.commit()
        raise HTTPException(409, f"回拨改价卡位已被 {busy['holder']} 占用")
    conn.execute(
        """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
           VALUES (?,?,?,?)
           ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
             acquired_at=excluded.acquired_at, ttl_seconds=excluded.ttl_seconds""",
        (key, holder, now_iso(), 300),
    )


def _release_slot(conn: sqlite3.Connection, key: str, holder: str) -> None:
    conn.execute(
        "DELETE FROM row_locks WHERE lock_key=? AND holder=?", (key, holder)
    )


def _verify_sealed_stamp(
    conn: sqlite3.Connection, snap: sqlite3.Row, expected_epoch: int
) -> None:
    """封存戳单向核验：须为 sealed 且纪元与调用方持有的一致。"""
    state = snap["snapshot_status"]
    current_epoch = int(snap["seal_epoch"] or 0)
    if state == "seal_rolled_back":
        raise HTTPException(409, "封存戳已回拨，正式价栏冻结，禁止改边际价")
    if state != "sealed":
        raise HTTPException(409, f"快照未封存（{state}），禁止改边际价")
    if expected_epoch != current_epoch:
        raise HTTPException(
            409, f"封存戳核验失败：期望纪元 {expected_epoch}，当前 {current_epoch}"
        )


def _sync_detail_price(detail_json: str, price: float) -> str:
    """正式价栏与明细口径同批改写，禁只改价文字。"""
    try:
        detail = json.loads(detail_json)
    except (TypeError, ValueError):
        return detail_json
    outcome = detail.get("outcome")
    if isinstance(outcome, dict):
        outcome["marginal_price_yuan_mwh"] = price
    return json.dumps(detail, ensure_ascii=False)


@router.get("/api/snapshots")
def list_snapshots(authorization: AuthHeader):
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT cs.*, dp.period_code, md.trade_date, cr.run_mode
               FROM clearing_snapshots cs
               JOIN delivery_periods dp ON dp.id=cs.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               JOIN clearing_runs cr ON cr.id=cs.run_id
               ORDER BY cs.id DESC"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/snapshots/{snapshot_id}/seal")
def seal_snapshot(snapshot_id: int, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        snap = _fetch(conn, snapshot_id)
        state = snap["snapshot_status"]
        if state == "trial":
            raise HTTPException(409, "试算快照不可封存")
        if state == "sealed":
            raise HTTPException(409, "快照已封存")
        if state == "seal_rolled_back":
            raise HTTPException(409, "封存戳已回拨，旧戳不可复用；须重新出清后再封存")
        new_epoch = int(snap["seal_epoch"] or 0) + 1
        conn.execute(
            """UPDATE clearing_snapshots
               SET snapshot_status='sealed', sealed_at=?, sealed_by=?, seal_epoch=?
               WHERE id=?""",
            (now_iso(), user, new_epoch, snapshot_id),
        )
        write_history(
            conn,
            "clearing_snapshots",
            snapshot_id,
            "snapshot_status",
            state,
            "sealed",
            user,
        )
        write_audit(
            conn,
            user,
            "封存出清快照",
            f"snapshot:{snapshot_id}",
            {"seal_epoch": new_epoch},
        )
        conn.commit()
    return {
        "id": snapshot_id,
        "snapshot_status": "sealed",
        "seal_epoch": new_epoch,
    }


@router.post("/api/snapshots/{snapshot_id}/rollback_seal")
def rollback_seal(
    snapshot_id: int,
    body: RollbackSealIn,
    authorization: AuthHeader,
    x_seal_session: str | None = Header(default=None, alias="X-Seal-Session"),
    x_seal_slot: str | None = Header(default=None, alias="X-Seal-Slot"),
):
    """回拨封存戳：状态与纪元同事务推进；回拨后正式价栏冻结。"""
    user = require_dispatcher(authorization)
    holder = _holder(user, x_seal_session)
    key = slot_key(snapshot_id, x_seal_slot)
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _claim_slot(conn, key, holder)
        snap = _fetch(conn, snapshot_id)
        if snap["snapshot_status"] != "sealed":
            raise HTTPException(
                409, f"仅已封存快照可回拨（当前 {snap['snapshot_status']}）"
            )
        current_epoch = int(snap["seal_epoch"] or 0)
        if body.expected_epoch != current_epoch:
            raise HTTPException(
                409,
                f"封存戳核验失败：期望纪元 {body.expected_epoch}，当前 {current_epoch}",
            )
        new_epoch = current_epoch + 1
        conn.execute(
            """UPDATE clearing_snapshots
               SET snapshot_status='seal_rolled_back', seal_epoch=?,
                   seal_rolled_back_at=?, seal_rolled_back_by=?, seal_rollback_reason=?
               WHERE id=?""",
            (new_epoch, now_iso(), user, body.reason, snapshot_id),
        )
        write_history(
            conn,
            "clearing_snapshots",
            snapshot_id,
            "snapshot_status",
            "sealed",
            "seal_rolled_back",
            user,
        )
        write_audit(
            conn,
            user,
            "回拨封存戳",
            f"snapshot:{snapshot_id}",
            {"seal_epoch": new_epoch, "reason": body.reason},
        )
        conn.commit()
    return {
        "id": snapshot_id,
        "snapshot_status": "seal_rolled_back",
        "seal_epoch": new_epoch,
        "official_marginal_price": snap["marginal_price"],
    }


@router.post("/api/snapshots/{snapshot_id}/amend_marginal_price")
def amend_marginal_price(
    snapshot_id: int,
    body: AmendMarginalIn,
    authorization: AuthHeader,
    x_seal_session: str | None = Header(default=None, alias="X-Seal-Session"),
    x_seal_slot: str | None = Header(default=None, alias="X-Seal-Slot"),
):
    """改边际价：封存戳核验、正式价栏、明细口径与价栏修订同事务。"""
    user = require_dispatcher(authorization)
    holder = _holder(user, x_seal_session)
    key = slot_key(snapshot_id, x_seal_slot)
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _claim_slot(conn, key, holder)
        snap = _fetch(conn, snapshot_id)
        try:
            _verify_sealed_stamp(conn, snap, body.expected_epoch)
        except HTTPException:
            write_audit(
                conn,
                holder,
                "封存价栏改价被拒",
                f"snapshot:{snapshot_id}",
                {
                    "snapshot_status": snap["snapshot_status"],
                    "seal_epoch": int(snap["seal_epoch"] or 0),
                    "expected_epoch": body.expected_epoch,
                },
            )
            # 拒写痕须落库；卡位仍由本会话持有，便于复核。
            conn.commit()
            raise
        price = round(float(body.price_yuan_mwh), 4)
        old_price = float(snap["marginal_price"])
        new_revision = int(snap["price_revision"] or 0) + 1
        new_detail = _sync_detail_price(snap["detail_json"], price)
        conn.execute(
            """UPDATE clearing_snapshots
               SET marginal_price=?, price_revision=?, detail_json=?
               WHERE id=? AND snapshot_status='sealed' AND seal_epoch=?""",
            (price, new_revision, new_detail, snapshot_id, body.expected_epoch),
        )
        write_history(
            conn,
            "clearing_snapshots",
            snapshot_id,
            "marginal_price",
            old_price,
            price,
            holder,
        )
        write_audit(
            conn,
            holder,
            "封存价栏改价",
            f"snapshot:{snapshot_id}",
            {
                "old": old_price,
                "new": price,
                "price_revision": new_revision,
                "seal_epoch": body.expected_epoch,
            },
        )
        conn.commit()
    return {
        "id": snapshot_id,
        "marginal_price": price,
        "price_revision": new_revision,
        "seal_epoch": body.expected_epoch,
    }


@router.post("/api/snapshots/{snapshot_id}/release_slot")
def release_slot(
    snapshot_id: int,
    authorization: AuthHeader,
    x_seal_session: str | None = Header(default=None, alias="X-Seal-Session"),
    x_seal_slot: str | None = Header(default=None, alias="X-Seal-Slot"),
):
    user = require_dispatcher(authorization)
    holder = _holder(user, x_seal_session)
    key = slot_key(snapshot_id, x_seal_slot)
    with connect() as conn:
        row = conn.execute(
            "SELECT holder FROM row_locks WHERE lock_key=?", (key,)
        ).fetchone()
        if not row:
            return {"released": False}
        if row["holder"] != holder:
            raise HTTPException(403, "非卡位持有人不可释放")
        _release_slot(conn, key, holder)
        conn.commit()
    return {"released": True}


@router.get("/api/snapshots/{snapshot_id}/seal_board")
def snapshot_seal_board(snapshot_id: int, authorization: AuthHeader):
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        snap = _fetch(conn, snapshot_id)
    return {"id": snapshot_id, **seal_board_state(snap)}
