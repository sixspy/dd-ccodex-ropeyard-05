"""ry_f05 乙册：卷盘仓页不得把超切映成成功假绿。

盯点：余长数字与裁切米同屏对账，超切不得截成成功；
禁止只改裁切页数字颜色——卷盘仓页（账）与裁切发运页（实）必须两处联改，
后端台账在超切后必须如实回传未改余长与未增正式单。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["ROPEYARD_DB"] = _tmp.name

from app import app  # noqa: E402
from backend import reel_svc  # noqa: E402
from backend.db import bootstrap  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
VIEWS = ROOT / "frontend" / "js" / "views"


@pytest.fixture(scope="module")
def client():
    bootstrap()
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_reel3():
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


def test_reel_bay_api_reports_truth_after_blocked_overcut(client):
    """卷盘仓页数据源：超切被拒后 /api/reels 余长一字不改、状态不转绿。"""
    h = _login(client)
    conn = bootstrap()
    before = reel_svc.get_reel(conn, 3)
    before_residual = float(before["residual_m"])
    before_status = before["status"]

    r = client.post(
        "/api/cut/orders",
        headers=h,
        json={
            "order_code": "CUT-F05-MIRAGE-01",
            "reel_id": 3,
            "cut_m": before_residual + 800,
            "dest": "假绿诱导仓",
            "mode": "formal",
        },
    )
    assert r.status_code == 400

    r = client.get("/api/reels", headers=h)
    assert r.status_code == 200
    reel3 = next(x for x in r.json()["items"] if x["id"] == 3)
    assert float(reel3["residual_m"]) == before_residual, "卷盘仓页余长不得被超切改写"
    assert reel3["status"] == before_status, "超切失败不得把卷盘状态刷成发运成功色"

    r = client.get("/api/cut/desk", headers=h)
    formal_codes = [o["order_code"] for o in r.json()["data"]["formal"]]
    assert "CUT-F05-MIRAGE-01" not in formal_codes, "正式发运区零新增"


def test_cut_ship_page_blocks_overcut_before_submit():
    """裁切发运页：提交前用同屏余长比对裁切米，超切拦截并明确报错，不许假成功。"""
    src = (VIEWS / "cut_ship.js").read_text(encoding="utf-8")
    # 必须取得所选卷盘的余长并与裁切米做数值比较
    assert "residual_m" in src, "裁切页必须同屏读取卷盘余长"
    assert "selectedReel" in src or "pickedReel" in src or "currentReel" in src, (
        "裁切页必须持有当前所选卷盘对象用于余长比对"
    )
    assert "overcut" in src or "超过余长" in src or "超切" in src, (
        "超切必须有显式拦截分支，而不是只换数字颜色"
    )


def test_reel_bay_page_marks_residual_truthfully():
    """卷盘仓页：余长字段需按真实台账值渲染并带账实状态样式，禁止静态假绿。"""
    src = (VIEWS / "reel_bay.js").read_text(encoding="utf-8")
    assert "residual_m" in src
    assert "residualClass" in src or "residual_state" in src or "residualState" in src, (
        "卷盘仓页必须依据后端真实余长/状态计算展示态，不得写死成功绿色"
    )
    # 样式钩子必须真实绑定到模板中的余长单元格
    assert "class=" in src


def test_two_pages_share_one_write_path_message():
    """两页文案口径一致：唯一写路径是余长充足才落正式单，禁止双轨暗示。"""
    cut_src = (VIEWS / "cut_ship.js").read_text(encoding="utf-8")
    reel_src = (VIEWS / "reel_bay.js").read_text(encoding="utf-8")
    assert "余长" in cut_src and "余长" in reel_src
    # 裁切页不得在超切后仍提示“提交成功/已提交”
    assert "发运单已提交" not in cut_src or "超过余长" in cut_src or "超切" in cut_src
