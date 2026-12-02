"""gridclear-bugfix-10：申报曲线版本化、回退与出清缓存世代接口。

落库写法甲（本模块采用）：**回退与缓存失效捆在同一个数据库提交**。
回退事务内依次完成：正式曲线点回写 ``bid_segments`` → 新增 rollback 版本 →
推进 ``curve_cache_state`` 缓存世代并驱逐热缓存 → 写回退单与审计；
任一步失败（含缓存失效失败）整段事务回滚，正式曲线无脏回退。

并发安全：进入工作事务前先抢「回退清缓存互斥」键
（``回退清缓存互斥:period-<id>``，落 ``row_locks``，独立短事务提交），
抢键失败返回 409 并写「回退互斥争用」审计；工作结束（含失败路径）释放键。
"""
from __future__ import annotations

import json
import sqlite3
import uuid

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import curve_cache
from auth import AuthHeader, require_trader_or_dispatcher, require_user
from db import connect, now_iso, write_audit

router = APIRouter(prefix="/api/market/curves", tags=["curve-rollback-gc-b10"])


class CurvePublishIn(BaseModel):
    reason: str | None = None


class CurveRollbackIn(BaseModel):
    target_version: int | None = Field(default=None, ge=1)
    reason: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


class CacheRebuildIn(BaseModel):
    reason: str | None = None


class RollbackConflict(RuntimeError):
    """回退意图与当前正式状态冲突（重复回退/无历史版本/幂等冲突）。"""


# --------------------------------------------------------------------------- #
# 查询：申报曲线页版本 + 缓存世代真实状态
# --------------------------------------------------------------------------- #


@router.get("/{period_id}")
def curve_status(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        return curve_cache.curve_status_payload(conn, period_id)


@router.post("/{period_id}/cache/verify")
def verify_curve_cache(period_id: int, authorization: AuthHeader):
    actor = require_user(authorization)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        report = curve_cache.verify_curve_cache(conn, period_id)
        write_audit(
            conn,
            actor,
            "曲线缓存核对",
            f"period:{period_id}",
            {"ok": report["ok"], "verdict": report["verdict"], "checks": report["checks"]},
        )
        conn.commit()
        return report


@router.post("/{period_id}/cache/rebuild")
def rebuild_curve_cache(
    period_id: int,
    body: CacheRebuildIn | None = None,
    authorization: AuthHeader = None,
):
    user = require_trader_or_dispatcher(authorization)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        result = curve_cache.rebuild_curve_cache(conn, period_id)
        write_audit(
            conn,
            user,
            "曲线缓存重建",
            f"period:{period_id}",
            {
                "curve_version": result["curve_version"],
                "cache_generation": result["cache_generation"],
                "reason": (body.reason if body else None) or "手动重建",
            },
        )
        conn.commit()
        return result


# --------------------------------------------------------------------------- #
# 发布新版本（把当前正式报价段快照为新曲线版本，并同事务失效缓存）
# --------------------------------------------------------------------------- #


@router.post("/{period_id}/publish")
def publish_curve_version(period_id: int, body: CurvePublishIn, authorization: AuthHeader):
    user = require_trader_or_dispatcher(authorization)
    with connect() as conn:
        period = conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (period_id,)
        ).fetchone()
        if not period:
            raise HTTPException(404, "交割时段不存在")
        gate = conn.execute(
            "SELECT state FROM gate_states WHERE period_id=?", (period_id,)
        ).fetchone()
        if gate and gate["state"] == "closed":
            raise HTTPException(409, "申报闸已关，曲线已封存，不可发布新版本；如需更正请走回退")

        rows = conn.execute(
            """SELECT unit_code, segment_no, price_yuan_mwh, quantity_mwh
                 FROM bid_segments WHERE period_id=? AND bid_status='submitted'
                ORDER BY unit_code, segment_no""",
            (period_id,),
        ).fetchall()
        points = [dict(r) for r in rows]
        if not points:
            raise HTTPException(400, "当前时段无有效报价段，不能发布曲线版本")

        from clearing_engine import validate_segment_curve

        issues = validate_segment_curve(points)
        if issues:
            raise HTTPException(400, "报价段校验失败: " + "; ".join(issues[:3]))

        new_no = conn.execute(
            "SELECT COALESCE(MAX(version_no),0)+1 n FROM curve_versions WHERE period_id=?",
            (period_id,),
        ).fetchone()["n"]
        ts = now_iso()
        cur = conn.execute(
            """INSERT INTO curve_versions(period_id,version_no,kind,based_on_version,status,
                   point_count,points_json,change_reason,created_by,created_at)
               VALUES (?,?,'amend',NULL,'active',?,?,?,?,?)""",
            (
                period_id,
                new_no,
                len(points),
                json.dumps(points, ensure_ascii=False),
                body.reason or "申报曲线发布新版本",
                user,
                ts,
            ),
        )
        new_id = cur.lastrowid
        conn.execute(
            "UPDATE curve_versions SET status='superseded' WHERE period_id=? AND id<>?",
            (period_id, new_id),
        )
        invalidation = curve_cache.invalidate_curve_cache_state(
            conn, period_id, official_version=new_no, actor=user, reason=body.reason or ""
        )
        write_audit(
            conn,
            user,
            "发布曲线版本",
            f"period:{period_id}",
            {
                "version_no": new_no,
                "point_count": len(points),
                "cache_generation": invalidation["cache_generation"],
            },
        )
        conn.commit()

    return {
        "published": True,
        "period_id": period_id,
        "version_no": new_no,
        "kind": "amend",
        "point_count": len(points),
        "cache": invalidation,
    }


# --------------------------------------------------------------------------- #
# 回退（甲写法核心）
# --------------------------------------------------------------------------- #


def _perform_rollback_in_tx(
    conn: sqlite3.Connection,
    period_id: int,
    body: CurveRollbackIn,
    user: str,
) -> dict:
    """在已开启的工作事务内执行回退 + 缓存失效（不 commit）。"""
    active = conn.execute(
        "SELECT * FROM curve_versions WHERE period_id=? AND status='active' "
        "ORDER BY version_no DESC LIMIT 1",
        (period_id,),
    ).fetchone()
    if active is None:
        raise RollbackConflict("正式曲线尚无版本记录，不可回退")

    if body.target_version is None:
        target = conn.execute(
            "SELECT * FROM curve_versions WHERE period_id=? AND version_no<? "
            "ORDER BY version_no DESC LIMIT 1",
            (period_id, active["version_no"]),
        ).fetchone()
        if target is None:
            raise RollbackConflict("没有更早的历史曲线版本可回退")
    else:
        target = conn.execute(
            "SELECT * FROM curve_versions WHERE period_id=? AND version_no=?",
            (period_id, body.target_version),
        ).fetchone()
        if target is None:
            raise HTTPException(404, f"目标曲线版本 v{body.target_version} 不存在")

    # 状态守卫：同一回退目标已在正式区生效（并发错开 / 重复双请求的兜底）
    if active["kind"] == "rollback" and active["based_on_version"] == target["version_no"]:
        raise RollbackConflict(
            f"回退目标 v{target['version_no']} 已在正式曲线生效，请勿重复回退"
        )

    target_points = json.loads(target["points_json"])
    if not target_points:
        raise RollbackConflict("目标版本曲线点为空，拒绝回退")

    ts = now_iso()

    # 1) 正式曲线点回写（bid_segments 是出清演算的读取源）
    conn.execute("DELETE FROM bid_segments WHERE period_id=?", (period_id,))
    for p in target_points:
        conn.execute(
            """INSERT INTO bid_segments(period_id,unit_code,segment_no,price_yuan_mwh,
                   quantity_mwh,bid_status,submitted_by,submitted_at)
               VALUES (?,?,?,?,?,'submitted',?,?)""",
            (
                period_id,
                str(p["unit_code"]),
                int(p["segment_no"]),
                float(p["price_yuan_mwh"]),
                float(p["quantity_mwh"]),
                user,
                ts,
            ),
        )

    # 2) 回退生成新的正式版本（版本号只进不退，内容回到目标版）
    new_no = conn.execute(
        "SELECT COALESCE(MAX(version_no),0)+1 n FROM curve_versions WHERE period_id=?",
        (period_id,),
    ).fetchone()["n"]
    reason = body.reason or f"回退至 v{target['version_no']}"
    cur = conn.execute(
        """INSERT INTO curve_versions(period_id,version_no,kind,based_on_version,status,
               point_count,points_json,change_reason,created_by,created_at)
           VALUES (?,?,'rollback',?,'active',?,?,?,?,?)""",
        (
            period_id,
            new_no,
            target["version_no"],
            len(target_points),
            json.dumps(target_points, ensure_ascii=False),
            reason,
            user,
            ts,
        ),
    )
    new_version_id = cur.lastrowid
    conn.execute(
        "UPDATE curve_versions SET status='superseded' WHERE period_id=? AND id<>?",
        (period_id, new_version_id),
    )

    # 3) 缓存失效 —— 与回退同事务；失败抛 CacheInvalidationFailed → 整段回滚
    state_row = conn.execute(
        "SELECT cache_generation g FROM curve_cache_state WHERE period_id=?",
        (period_id,),
    ).fetchone()
    generation_before = int(state_row["g"]) if state_row else 0
    invalidation = curve_cache.invalidate_curve_cache_state(
        conn, period_id, official_version=new_no, actor=user, reason=reason
    )
    generation_after = invalidation["cache_generation"]

    # 4) 回退单（幂等键唯一，重复提交兜底）
    idem_key = body.idempotency_key or f"rb-p{period_id}-v{new_no}-{uuid.uuid4().hex[:12]}"
    try:
        conn.execute(
            """INSERT INTO curve_rollback_orders(period_id,idempotency_key,target_version,
                   from_version,new_version,cache_generation,actor,reason,status,created_at)
               VALUES (?,?,?,?,?,?,?,?,'committed',?)""",
            (
                period_id,
                idem_key,
                target["version_no"],
                active["version_no"],
                new_no,
                generation_after,
                user,
                reason,
                ts,
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise RollbackConflict(f"相同幂等键的回退请求已处理：{idem_key}") from exc

    # 5) 审计：回退与缓存失效成对留痕（审计服务/操作审计页可核对）
    write_audit(
        conn,
        user,
        "曲线回退",
        f"period:{period_id}",
        {
            "mutex": curve_cache.MUTEX_NAME,
            "mutex_key": curve_cache.mutex_key(period_id),
            "from_version": active["version_no"],
            "target_version": target["version_no"],
            "new_version": new_no,
            "generation_before": generation_before,
            "cache_generation": generation_after,
            "idempotency_key": idem_key,
            "reason": reason,
        },
    )
    write_audit(
        conn,
        user,
        "曲线缓存失效",
        f"period:{period_id}",
        {
            "mutex": curve_cache.MUTEX_NAME,
            "mutex_key": curve_cache.mutex_key(period_id),
            "generation_before": generation_before,
            "generation_after": generation_after,
            "official_curve_version": new_no,
            "evicted_hot_cache": True,
            "same_transaction_as_rollback": True,
        },
    )

    return {
        "rolled_back": True,
        "period_id": period_id,
        "from_version": active["version_no"],
        "target_version": target["version_no"],
        "new_version": new_no,
        "point_count": len(target_points),
        "reason": reason,
        "idempotency_key": idem_key,
        "mutex_key": curve_cache.mutex_key(period_id),
        "cache": {
            "cache_status": invalidation["cache_status"],
            "cache_generation": generation_after,
            "generation_before": generation_before,
            "official_curve_version": new_no,
            "aligned": False,
            "cleared": True,
            "same_transaction": True,
        },
    }


@router.post("/{period_id}/rollback")
def rollback_curve(
    period_id: int,
    body: CurveRollbackIn,
    authorization: AuthHeader,
):
    user = require_trader_or_dispatcher(authorization)
    lock_key = curve_cache.mutex_key(period_id)

    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")

        # —— 互斥抢键：独立短事务，抢键结果立即对并发请求可见 ——
        try:
            curve_cache.acquire_mutex(conn, lock_key, user)
            write_audit(
                conn,
                user,
                "获取锁",
                lock_key,
                {"mutex": curve_cache.MUTEX_NAME, "period_id": period_id},
            )
            conn.commit()
        except curve_cache.MutexBusy as busy:
            try:
                write_audit(
                    conn,
                    user,
                    "回退互斥争用",
                    lock_key,
                    {
                        "mutex": curve_cache.MUTEX_NAME,
                        "period_id": period_id,
                        "holder": busy.holder,
                        "reason": "并发回退抢「回退清缓存互斥」落败",
                    },
                )
                conn.commit()
            except Exception:
                conn.rollback()
            raise HTTPException(409, f"回退清缓存互斥被占用（holder={busy.holder}），本次回退未执行") from busy

        # —— 工作事务：回退 + 缓存失效同提交（甲写法）——
        try:
            result = _perform_rollback_in_tx(conn, period_id, body, user)
            conn.commit()
        except curve_cache.CacheInvalidationFailed as exc:
            conn.rollback()
            curve_cache.release_mutex(conn, lock_key)
            conn.commit()
            raise HTTPException(
                500,
                "回退与缓存失效必须同提交：缓存失效失败，整段回退已撤销，正式曲线无脏回退",
            ) from exc
        except RollbackConflict as exc:
            conn.rollback()
            curve_cache.release_mutex(conn, lock_key)
            write_audit(
                conn,
                user,
                "回退重复拦截",
                lock_key,
                {
                    "mutex": curve_cache.MUTEX_NAME,
                    "period_id": period_id,
                    "reason": str(exc),
                },
            )
            conn.commit()
            raise HTTPException(409, str(exc)) from exc
        except HTTPException:
            conn.rollback()
            curve_cache.release_mutex(conn, lock_key)
            conn.commit()
            raise
        except Exception as exc:
            conn.rollback()
            curve_cache.release_mutex(conn, lock_key)
            conn.commit()
            raise HTTPException(500, f"曲线回退失败，事务已回滚：{exc}") from exc
        finally:
            # 成功路径释放互斥（失败路径已释放；幂等删除）
            curve_cache.release_mutex(conn, lock_key)
            conn.commit()

    return result
