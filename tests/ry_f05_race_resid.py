"""ry_f05 争用册：余长与裁切互斥，第二路未拦仍落库即红。

场景：卷盘余长 2700，两路并发各裁切 2000（合计 4000 > 2700）。
正确口径（路径甲）：一路成功扣减，另一路在同一写事务内重读到新余长后
整笔拒绝；正式发运区只增一行，余长不穿仓、不为负、可回放。
"""
from __future__ import annotations

import os
import tempfile
import threading

import pytest

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["ROPEYARD_DB"] = _tmp.name

from backend import cutship_svc, locks_svc, reel_svc  # noqa: E402
from backend.db import bootstrap  # noqa: E402
from backend.rules import RuleError  # noqa: E402

REEL_ID = 3
CUT_M = 2000.0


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


class _Interleave:
    """钉死交错：两路都过预闸后再放行；首路拿锁后睡一拍，逼次路在写事务上排队。"""

    def __init__(self) -> None:
        self.ready = threading.Event()      # 两路预闸都读完后放行
        self.inside = threading.Event()     # 首路已进入卷盘锁临界区
        self._arrivals = 0
        self._lock = threading.Lock()

    def arrive(self) -> None:
        with self._lock:
            self._arrivals += 1
            if self._arrivals == 2:
                self.ready.set()
        self.ready.wait(2.0)


def _run_concurrent_formal(interleave: _Interleave, monkeypatch) -> list[str]:
    results: list[str] = []
    worker_threads: set[int] = set()
    arrived_threads: set[int] = set()
    tw = threading.Lock()

    real_acquire = locks_svc.acquire
    real_get_reel = reel_svc.get_reel

    def patched_acquire(conn, lock_key, holder, reason):  # noqa: ANN001
        got = real_acquire(conn, lock_key, holder, reason)
        if lock_key == locks_svc.reel_lock_key(REEL_ID) and holder == "actor-A":
            interleave.inside.set()
            interleave.inside.wait(2.0)
            threading.Event().wait(0.35)
        return got

    def patched_get_reel(conn, reel_id):  # noqa: ANN001
        row = real_get_reel(conn, reel_id)
        # 仅 worker 线程的首次预闸读参与会合；锁内重读、主线程读直通
        if int(reel_id) == REEL_ID and threading.get_ident() in worker_threads:
            with tw:
                first_time = threading.get_ident() not in arrived_threads
                if first_time:
                    arrived_threads.add(threading.get_ident())
            if first_time:
                interleave.arrive()
        return row

    monkeypatch.setattr(cutship_svc.locks_svc, "acquire", patched_acquire)
    monkeypatch.setattr(cutship_svc.reel_svc, "get_reel", patched_get_reel)

    def worker(actor: str, code: str) -> None:
        with tw:
            worker_threads.add(threading.get_ident())
        c = bootstrap()
        try:
            cutship_svc.create_formal(c, code, REEL_ID, CUT_M, "争用仓", actor)
            c.commit()
            results.append(f"{actor}:OK")
        except RuleError:
            c.rollback()
            results.append(f"{actor}:REJECT")
        except Exception as e:  # noqa: BLE001
            c.rollback()
            results.append(f"{actor}:ERR:{type(e).__name__}")

    t1 = threading.Thread(target=worker, args=("actor-A", "CUT-F05-RACE-A"))
    t2 = threading.Thread(target=worker, args=("actor-B", "CUT-F05-RACE-B"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    return sorted(results)


def test_concurrent_cuts_mutual_exclusion(monkeypatch):
    conn = bootstrap()
    before = reel_svc.get_reel(conn, REEL_ID)
    before_residual = float(before["residual_m"])
    before_formal = conn.execute(
        "SELECT COUNT(*) AS c FROM cut_orders WHERE reel_id=? AND is_shadow=0",
        (REEL_ID,),
    ).fetchone()["c"]
    assert before_residual >= CUT_M  # 单路都合法，合计超余长

    results = _run_concurrent_formal(_Interleave(), monkeypatch)

    ok = [r for r in results if r.endswith(":OK")]
    rejected = [r for r in results if r.endswith(":REJECT")]
    assert len(ok) == 1, f"互斥失败，落库路数={results}"
    assert len(rejected) == 1, f"第二路必须被余长闸拦下，实际={results}"
    assert not [r for r in results if ":ERR:" in r], f"不得抛锁/数据库异常，实际={results}"

    conn = bootstrap()
    after = reel_svc.get_reel(conn, REEL_ID)
    after_formal = conn.execute(
        "SELECT COUNT(*) AS c FROM cut_orders WHERE reel_id=? AND is_shadow=0",
        (REEL_ID,),
    ).fetchone()["c"]
    assert after_formal - before_formal == 1, "正式发运区只许新增一行"
    assert float(after["residual_m"]) == pytest.approx(before_residual - CUT_M), (
        "余长只能被扣一次，禁止两路陈旧快照互相覆盖"
    )
    assert float(after["residual_m"]) >= 0


def test_concurrent_shadow_promote_mutual_exclusion(monkeypatch):
    """影子升正走同一互斥口径：两笔各 2000 的影子并发升正，只许一笔转正。"""
    conn = bootstrap()
    before_residual = float(reel_svc.get_reel(conn, REEL_ID)["residual_m"])
    s1 = cutship_svc.create_shadow(conn, "CUT-F05-RS-A", REEL_ID, CUT_M, "影仓", "foreman")
    s2 = cutship_svc.create_shadow(conn, "CUT-F05-RS-B", REEL_ID, CUT_M, "影仓", "foreman")
    conn.commit()

    ready = threading.Event()
    arrivals = {"n": 0}
    guard = threading.Lock()
    worker_threads: set[int] = set()
    arrived_threads: set[int] = set()
    real_get_reel = reel_svc.get_reel
    real_acquire = locks_svc.acquire

    def patched_get_reel(c, reel_id):  # noqa: ANN001
        row = real_get_reel(c, reel_id)
        if int(reel_id) == REEL_ID and threading.get_ident() in worker_threads:
            with guard:
                first_time = threading.get_ident() not in arrived_threads
                if first_time:
                    arrived_threads.add(threading.get_ident())
                    arrivals["n"] += 1
                    if arrivals["n"] == 2:
                        ready.set()
            if first_time:
                ready.wait(2.0)
        return row

    def patched_acquire(c, lock_key, holder, reason):  # noqa: ANN001
        got = real_acquire(c, lock_key, holder, reason)
        if lock_key == locks_svc.reel_lock_key(REEL_ID) and holder == "actor-A":
            threading.Event().wait(0.3)
        return got

    monkeypatch.setattr(cutship_svc.reel_svc, "get_reel", patched_get_reel)
    monkeypatch.setattr(cutship_svc.locks_svc, "acquire", patched_acquire)

    outcomes: list[str] = []

    def promote(oid: int, actor: str) -> None:
        with guard:
            worker_threads.add(threading.get_ident())
        c = bootstrap()
        try:
            cutship_svc.promote_shadow(c, oid, actor)
            c.commit()
            outcomes.append(f"{actor}:OK")
        except RuleError:
            c.rollback()
            outcomes.append(f"{actor}:REJECT")
        except Exception as e:  # noqa: BLE001
            c.rollback()
            outcomes.append(f"{actor}:ERR:{type(e).__name__}")

    t1 = threading.Thread(target=promote, args=(s1["id"], "actor-A"))
    t2 = threading.Thread(target=promote, args=(s2["id"], "actor-B"))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert len([o for o in outcomes if o.endswith(":OK")]) == 1, outcomes
    assert len([o for o in outcomes if o.endswith(":REJECT")]) == 1, outcomes
    conn = bootstrap()
    after_residual = float(reel_svc.get_reel(conn, REEL_ID)["residual_m"])
    assert after_residual == pytest.approx(before_residual - CUT_M)
    formal_n = conn.execute(
        "SELECT COUNT(*) AS c FROM cut_orders WHERE reel_id=? AND is_shadow=0",
        (REEL_ID,),
    ).fetchone()["c"]
    assert formal_n == 1
