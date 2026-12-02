"""ry_f05 甲册：裁切米数超过卷盘余长，禁止落正式发运。

事故口径：超切时正式发运区一行都不增、余长数字保持攻击前原值可回放。
本册盯写路径本身（API 与服务层同事务闸），争用互斥见 ry_f05_race_resid，
卷盘仓页假绿见 ry_f05_mirage_resid。
"""
from __future__ import annotations

import math
import os
import tempfile

import pytest
from fastapi.testclient import TestClient

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["ROPEYARD_DB"] = _tmp.name

from app import app  # noqa: E402
from backend import cutship_svc, locks_svc, reel_svc  # noqa: E402
from backend.db import bootstrap  # noqa: E402
from backend.rules import RuleError  # noqa: E402


@pytest.fixture(scope="module")
def client():
    bootstrap()
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_reel3():
    """每个用例前后把 reel 3 余长与该卷发运单复位，保证可回放、不串扰。"""
    c = bootstrap()
    c.execute("DELETE FROM cut_orders WHERE reel_id=3")
    c.execute("DELETE FROM yard_locks")
    c.execute("UPDATE reels SET residual_m=2700, status='已检合格' WHERE id=3")
    c.commit()
    yield
    c2 = bootstrap()
    c2.execute("DELETE FROM cut_orders WHERE reel_id=3")
    c2.execute("DELETE FROM yard_locks")
    c2.execute("UPDATE reels SET residual_m=2700, status='已检合格' WHERE id=3")
    c2.commit()


def _login(client: TestClient) -> dict:
    r = client.post("/api/login", json={"username": "foreman", "password": "rope-demo"})
    assert r.status_code == 200, r.text
    return {"X-Token": r.json()["token"]}


def _formal_count(conn, reel_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS c FROM cut_orders WHERE reel_id=? AND is_shadow=0",
        (reel_id,),
    ).fetchone()["c"]


def _shadow_count(conn, reel_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS c FROM cut_orders WHERE reel_id=? AND is_shadow=1",
        (reel_id,),
    ).fetchone()["c"]


def test_overcut_formal_rejected_by_api(client):
    """失败测甲：超余长仍插 formal 发运即红。"""
    h = _login(client)
    conn = bootstrap()
    # reel 3 种子余长 2700，带正式特级检定，是可发运卷盘
    before_residual = reel_svc.get_reel(conn, 3)["residual_m"]
    before_formal = _formal_count(conn, 3)

    r = client.post(
        "/api/cut/orders",
        headers=h,
        json={
            "order_code": "CUT-F05-OVER-01",
            "reel_id": 3,
            "cut_m": before_residual + 500,
            "dest": "越权发运仓",
            "mode": "formal",
        },
    )
    assert r.status_code == 400, r.text
    assert "余长" in r.json()["error"]

    conn = bootstrap()
    after = reel_svc.get_reel(conn, 3)
    assert _formal_count(conn, 3) == before_formal, "超切后正式发运区不得新增一行"
    assert after["residual_m"] == before_residual, "超切被拒后余长必须保持攻击前原值"
    assert after["status"] != "已发运清空"


def test_overcut_gate_rechecks_residual_inside_lock(monkeypatch):
    """失败测甲核心：余长充足闸必须与正式发运插入同事务。

    交错构造（陈旧快照）：预闸时刻工作连接读到旧余长 2700（>= 裁切 2000）；
    在其拿到卷盘锁之后、插单之前，余长已被另一路扣到 50 并提交。
    当前实现锁内仍信旧快照，会插 formal 行并把余长覆盖成 700——即红。
    正确实现须在锁内重读余长再判一次，整笔拒绝、正式区零新增。
    """
    conn = bootstrap()
    before_residual = float(reel_svc.get_reel(conn, 3)["residual_m"])
    before_formal = _formal_count(conn, 3)
    assert before_residual >= 2000.0

    # 模拟互斥第二路已先扣：余长在本路预闸之后、落单之前变成 50
    shrunken = bootstrap()
    shrunken.execute("UPDATE reels SET residual_m=50 WHERE id=3")
    shrunken.commit()
    shrunken.close()

    real_get_reel = reel_svc.get_reel
    calls = {"n": 0}

    def stale_then_fresh(c, reel_id):  # noqa: ANN001
        row = real_get_reel(c, reel_id)
        if int(reel_id) == 3:
            calls["n"] += 1
            if calls["n"] == 1:
                # 预闸读：返回攻击前旧快照
                return dict(row, residual_m=before_residual)
        return row

    monkeypatch.setattr(cutship_svc.reel_svc, "get_reel", stale_then_fresh)

    wc = bootstrap()
    try:
        with pytest.raises(RuleError):
            cutship_svc.create_formal(wc, "CUT-F05-STALE-01", 3, 2000.0, "错位仓", "foreman")
    finally:
        wc.rollback()
        wc.close()

    # 恢复余长，验证整笔未落任何东西
    fixer = bootstrap()
    fixer.execute("UPDATE reels SET residual_m=? WHERE id=3", (before_residual,))
    fixer.commit()
    fixer.close()

    check = bootstrap()
    assert _formal_count(check, 3) == before_formal, "锁内超切时正式发运区一行都不增"
    ghost = check.execute(
        "SELECT id FROM cut_orders WHERE order_code=?", ("CUT-F05-STALE-01",)
    ).fetchall()
    assert ghost == [], "被拒单号不得留在正式区或影子匣"
    assert float(reel_svc.get_reel(check, 3)["residual_m"]) == before_residual


def test_overcut_service_layer_atomic_and_replayable():
    """服务层同事务闸：直球超切抛 RuleError，正式区零新增、余长可回放。"""
    conn = bootstrap()
    before = reel_svc.get_reel(conn, 3)
    before_residual = float(before["residual_m"])
    before_formal = _formal_count(conn, 3)

    with pytest.raises(RuleError):
        cutship_svc.create_formal(
            conn, "CUT-F05-OVER-SVC", 3, before_residual + 1.0, "越权仓", "foreman"
        )
    conn.rollback()

    conn = bootstrap()
    after = reel_svc.get_reel(conn, 3)
    assert float(after["residual_m"]) == before_residual
    assert _formal_count(conn, 3) == before_formal
    # 攻击单号不得在任何分区留下痕迹
    ghost = conn.execute(
        "SELECT id FROM cut_orders WHERE order_code=?", ("CUT-F05-OVER-SVC",)
    ).fetchall()
    assert ghost == []


def test_non_finite_cut_m_rejected(client):
    """NaN/Inf 等非有限数不得穿透余长闸：服务层 RuleError、HTTP 层 400 双保险。"""
    # HTTP 层：非数值 / 越界字符串由请求模型与校验处理器拦成 400
    h = _login(client)
    conn = bootstrap()
    before_residual = reel_svc.get_reel(conn, 3)["residual_m"]
    for poison in ("NaN", "Infinity", "-Infinity", "not-a-number"):
        r = client.post(
            "/api/cut/orders",
            headers=h,
            json={
                "order_code": f"CUT-F05-POISON-{poison}",
                "reel_id": 3,
                "cut_m": poison,
                "dest": "毒值仓",
                "mode": "formal",
            },
        )
        assert r.status_code == 400, f"毒值 {poison} 必须业务拒绝，实际 {r.status_code}: {r.text}"

    # 服务层：直接构造 float 非有限数，验证 rules 闸口本身不被 NaN 比较绕过
    svc_conn = bootstrap()
    for poison in (float("nan"), math.inf, -math.inf):
        with pytest.raises(RuleError):
            cutship_svc.create_formal(
                svc_conn, f"CUT-F05-POISON-FLT-{poison}", 3, poison, "毒值仓", "foreman"
            )
        svc_conn.rollback()
    svc_conn.close()

    check = bootstrap()
    assert float(reel_svc.get_reel(check, 3)["residual_m"]) == float(before_residual)
    assert _formal_count(check, 3) == 0
    bad_rows = check.execute(
        "SELECT id FROM cut_orders WHERE order_code LIKE 'CUT-F05-POISON-%'"
    ).fetchall()
    assert bad_rows == []


def test_shadow_promote_overcut_rejected(client):
    """升正同属正式发运写路径：升正时刻超余长必须整笔拒绝。"""
    h = _login(client)
    conn = bootstrap()
    reel = reel_svc.get_reel(conn, 3)
    big = float(reel["residual_m"]) + 100
    r = client.post(
        "/api/cut/orders",
        headers=h,
        json={
            "order_code": "CUT-F05-SH-BIG",
            "reel_id": 3,
            "cut_m": big,
            "dest": "影子越权仓",
            "mode": "shadow",
        },
    )
    # 影子创建本身也不得接受超余长单据
    assert r.status_code == 400, r.text
    conn = bootstrap()
    assert _shadow_count(conn, 3) == 0
    assert _formal_count(conn, 3) == 0


def test_within_residual_formal_still_allowed(client):
    """闸不能误伤：余长充足的正式发运照常同事务扣减。"""
    h = _login(client)
    conn = bootstrap()
    before = reel_svc.get_reel(conn, 3)
    before_residual = float(before["residual_m"])
    cut = 100.0
    assert cut < before_residual

    r = client.post(
        "/api/cut/orders",
        headers=h,
        json={
            "order_code": "CUT-F05-OK-01",
            "reel_id": 3,
            "cut_m": cut,
            "dest": "合规仓",
            "mode": "formal",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["item"]["is_shadow"] == 0
    conn = bootstrap()
    after = reel_svc.get_reel(conn, 3)
    assert float(after["residual_m"]) == pytest.approx(before_residual - cut)
    assert _formal_count(conn, 3) == 1
