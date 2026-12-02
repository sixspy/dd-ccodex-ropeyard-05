"""裁切发运：正式扣减 vs 影子升正。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend import audit_svc, bay_svc, locks_svc, reel_svc
from backend.db import row_dict, rows_dict
from backend.rules import RuleError, assert_cut_within_residual, assert_proof_grade_ok


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def list_orders(conn: sqlite3.Connection, include_shadow: bool = True) -> list[dict]:
    if include_shadow:
        return rows_dict(conn.execute("SELECT * FROM cut_orders ORDER BY id DESC").fetchall())
    return rows_dict(
        conn.execute("SELECT * FROM cut_orders WHERE is_shadow=0 ORDER BY id DESC").fetchall()
    )


def get_order(conn: sqlite3.Connection, order_id: int) -> dict | None:
    return row_dict(conn.execute("SELECT * FROM cut_orders WHERE id=?", (order_id,)).fetchone())


def _formal_proof_for_reel(conn: sqlite3.Connection, reel_id: int) -> dict | None:
    return row_dict(
        conn.execute(
            "SELECT * FROM proof_tests WHERE reel_id=? AND is_shadow=0",
            (reel_id,),
        ).fetchone()
    )


def _deduct_residual_atomic(
    conn: sqlite3.Connection,
    reel: dict,
    cut_m: float,
) -> float:
    """路径甲唯一扣减口：条件式 UPDATE 把余长闸与扣减压成同一写事务。

    仅当库里当前余长仍 >= 裁切米时才扣减；rowcount=0 说明在本事务拿到
    写锁的瞬间余长已被互斥另一路改小，整笔拒绝（调用方负责回滚）。
    返回扣减后的新余长。
    """
    reel_id = int(reel["id"])
    cur = conn.execute(
        "UPDATE reels SET residual_m = residual_m - ? "
        "WHERE id=? AND residual_m + 1e-9 >= ?",
        (float(cut_m), reel_id, float(cut_m)),
    )
    if cur.rowcount != 1:
        raise RuleError("裁切长度超过卷盘余长")
    fresh = reel_svc.get_reel(conn, reel_id)
    return float(fresh["residual_m"])  # type: ignore[union-attr]


def _apply_reel_post_cut(
    conn: sqlite3.Connection,
    reel: dict,
    left: float,
) -> None:
    """扣减成功后的卷盘状态与货位处理，与扣减同事务。"""
    reel_id = int(reel["id"])
    if left <= 0.01:
        conn.execute("UPDATE reels SET status=? WHERE id=?", ("已发运清空", reel_id))
        bay = reel.get("rack_bay") or ""
        if bay:
            bay_svc.release_one(conn, bay)
            conn.execute("UPDATE reels SET rack_bay='' WHERE id=?", (reel_id,))
    else:
        conn.execute("UPDATE reels SET status=? WHERE id=?", ("部分发运", reel_id))


def create_formal(
    conn: sqlite3.Connection,
    order_code: str,
    reel_id: int,
    cut_m: float,
    dest: str,
    actor: str,
    note: str = "",
) -> dict:
    """路径甲（唯一写路径）：卷盘锁内重读余长闸，同事务扣减并写正式发运单。

    超余长时整笔拒绝：正式发运区一行不增、余长数字不改，由调用方回滚。
    """
    key = locks_svc.reel_lock_key(reel_id)
    locks_svc.acquire(conn, key, actor, "正式裁切发运")
    try:
        # 锁内重读，拒绝锁外陈旧快照
        reel = reel_svc.get_reel(conn, reel_id)
        assert_cut_within_residual(reel, cut_m)
        proof = _formal_proof_for_reel(conn, reel_id)
        if not proof:
            raise RuleError("无正式破断检定，禁止裁切发运")
        assert_proof_grade_ok(proof["grade"])

        left = _deduct_residual_atomic(conn, reel, cut_m)
        _apply_reel_post_cut(conn, reel, left)
        try:
            conn.execute(
                "INSERT INTO cut_orders(order_code,reel_id,cut_m,dest,status,is_shadow,created_at,operator,note) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    order_code.strip(),
                    reel_id,
                    float(cut_m),
                    dest.strip(),
                    "正式",
                    0,
                    _now(),
                    actor,
                    note or "",
                ),
            )
        except sqlite3.IntegrityError as e:
            raise RuleError("发运单号已存在") from e
        oid = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
        audit_svc.write(
            conn,
            actor,
            "cut_formal",
            order_code,
            f"reel={reel_id} cut={cut_m} left={left}",
        )
    finally:
        locks_svc.release(conn, key, actor)
    return get_order(conn, oid)  # type: ignore[return-value]


def create_shadow(
    conn: sqlite3.Connection,
    order_code: str,
    reel_id: int,
    cut_m: float,
    dest: str,
    actor: str,
    note: str = "",
) -> dict:
    """路径乙：只写影子裁切单，不扣余长；升正时再扣。"""
    reel = reel_svc.get_reel(conn, reel_id)
    assert_cut_within_residual(reel, cut_m)
    try:
        conn.execute(
            "INSERT INTO cut_orders(order_code,reel_id,cut_m,dest,status,is_shadow,created_at,operator,note) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                order_code.strip(),
                reel_id,
                float(cut_m),
                dest.strip(),
                "影子",
                1,
                _now(),
                actor,
                note or "",
            ),
        )
    except sqlite3.IntegrityError as e:
        raise RuleError("发运单号已存在") from e
    oid = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
    audit_svc.write(conn, actor, "cut_shadow", order_code, f"reel={reel_id} cut={cut_m}")
    return get_order(conn, oid)  # type: ignore[return-value]


def promote_shadow(conn: sqlite3.Connection, order_id: int, actor: str) -> dict:
    """影子升正：卷盘锁内重读余长闸，原子扣减后同事务转正，超余长整笔拒绝。"""
    order = get_order(conn, order_id)
    if not order or not int(order["is_shadow"]):
        raise RuleError("不是影子发运单")
    reel_id = int(order["reel_id"])
    key = locks_svc.reel_lock_key(reel_id)
    locks_svc.acquire(conn, key, actor, "影子裁切升正")
    try:
        # 锁内重读，拒绝锁外陈旧快照
        reel = reel_svc.get_reel(conn, reel_id)
        assert_cut_within_residual(reel, float(order["cut_m"]))
        proof = _formal_proof_for_reel(conn, reel_id)
        if not proof:
            raise RuleError("升正前须有正式破断检定")
        assert_proof_grade_ok(proof["grade"])

        left = _deduct_residual_atomic(conn, reel, float(order["cut_m"]))
        _apply_reel_post_cut(conn, reel, left)
        conn.execute(
            "UPDATE cut_orders SET is_shadow=0, status=? WHERE id=?",
            ("正式", order_id),
        )
        audit_svc.write(conn, actor, "cut_promote", order["order_code"], f"left={left}")
    finally:
        locks_svc.release(conn, key, actor)
    return get_order(conn, order_id)  # type: ignore[return-value]


def desk(conn: sqlite3.Connection) -> dict[str, Any]:
    orders = list_orders(conn)
    return {
        "formal": [o for o in orders if not int(o["is_shadow"])],
        "shadow": [o for o in orders if int(o["is_shadow"])],
        "total_cut_m": round(
            sum(float(o["cut_m"]) for o in orders if not int(o["is_shadow"])), 2
        ),
    }
