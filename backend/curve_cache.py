"""gridclear-bugfix-10：申报曲线版本 ↔ 出清缓存世代 缓存链与互斥原语。

修复主题「曲线回退必须清出清缓存」。本模块是缓存链的唯一入口，被两侧复用：

* 申报曲线服务（``curve_svc`` / ``market_svc`` 链路）：发布新版本、回退时
  在**同一个数据库事务**里调用 :func:`invalidate_curve_cache_state` 推进缓存
  世代并驱逐进程内热缓存 —— 失效失败则事务整体回滚，正式曲线不会留下脏回退
  （落库写法甲：回退与缓存失效同提交）。
* 出清演算服务（``clearing_svc``）：正式/试算跑次只能经
  :func:`load_curve_for_clearing` 读曲线，缓存按
  ``(cache_generation, curve_version, 内容指纹)`` 三元组校验；世代/版本/指纹
  任一错位即判定为「假通/双影」，正式出清闸门拒绝静默读旧点。

互斥键规范名：``回退清缓存互斥``，落库键形 ``回退清缓存互斥:period-<id>``，
复用 ``row_locks`` 主键体系做跨请求抢键；进程内另有热缓存与按时段的辅助锁。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from db import now_iso

#: 「回退清缓存互斥」规范键名（任务锚点，测试与脚本都按此断言）。
MUTEX_NAME = "回退清缓存互斥"

#: 互斥租约默认秒数（TTL 接管僵死占位）。
DEFAULT_TTL_SECONDS = 300

#: 缓存状态机
STATUS_COLD = "cold"                # 台账已建，从未暖过
STATUS_WARM = "warm"                # 热缓存与正式版本/世代对齐
STATUS_INVALIDATED = "invalidated"  # 回退/发布已同事务失效，待重建或读穿

#: 进程内热缓存：key = "<db_path>::<period_id>"。仅作读穿加速，
#: 正确性一律以 DB 世代台账 + 内容指纹为准（跨进程/跨测试可重建）。
_HOT_CACHE: dict[str, dict[str, Any]] = {}

#: 按时段的进程内辅助锁（让同进程并发请求在抢 DB 互斥前少做无用阻塞）。
_PERIOD_THREAD_LOCKS: dict[int, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class CurveCacheError(RuntimeError):
    """曲线缓存链基础异常。"""


class CacheInvalidationFailed(CurveCacheError):
    """缓存世代失效落库失败 —— 调用方必须让回退事务整体回滚（甲写法）。"""


class MutexBusy(CurveCacheError):
    """「回退清缓存互斥」已被占用。"""

    def __init__(self, lock_key: str, holder: str | None = None):
        self.lock_key = lock_key
        self.holder = holder or "unknown"
        super().__init__(f"回退清缓存互斥被占用：{lock_key} holder={self.holder}")


class CurveGateBlocked(CurveCacheError):
    """曲线版本号与出清缓存世代未对齐 / 缓存内容与正式版本指纹矛盾，禁出清。"""


# --------------------------------------------------------------------------- #
# 键与进程内锁
# --------------------------------------------------------------------------- #


def mutex_key(period_id: int) -> str:
    """返回某时段的回退清缓存互斥键。"""
    return f"{MUTEX_NAME}:period-{int(period_id)}"


def period_thread_lock(period_id: int) -> threading.Lock:
    """同进程内按时段串行化回退临界区的辅助锁。"""
    with _LOCKS_GUARD:
        lock = _PERIOD_THREAD_LOCKS.get(int(period_id))
        if lock is None:
            lock = threading.Lock()
            _PERIOD_THREAD_LOCKS[int(period_id)] = lock
        return lock


# --------------------------------------------------------------------------- #
# 内容指纹与热缓存（测试/核对可见）
# --------------------------------------------------------------------------- #


def curve_fingerprint(points: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> str:
    """对曲线点做规范化指纹：单元/段号/价格/电量排序后 sha256 截 16 位。"""
    canon: list[tuple[Any, ...]] = []
    for p in points:
        canon.append(
            (
                str(p["unit_code"]),
                int(p.get("segment_no", 1)),
                round(float(p["price_yuan_mwh"]), 4),
                round(float(p["quantity_mwh"]), 4),
            )
        )
    canon.sort()
    raw = json.dumps(canon, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _hot_key(period_id: int) -> str:
    # 延迟导入避免循环；DB_PATH 在测试中被 monkeypatch 到临时库。
    import db

    return f"{str(db.DB_PATH)}::{int(period_id)}"


def reset_hot_cache() -> None:
    """清空进程内热缓存（测试夹具用）。"""
    _HOT_CACHE.clear()


def evict_hot_cache(period_id: int | None = None) -> None:
    """驱逐一个时段（或全部）的热缓存条目。"""
    if period_id is None:
        _HOT_CACHE.clear()
        return
    _HOT_CACHE.pop(_hot_key(period_id), None)


def hot_peek(period_id: int) -> dict[str, Any] | None:
    """查看热缓存条目（测试/核对用，不做任何重建）。"""
    return _HOT_CACHE.get(_hot_key(period_id))


def seed_hot_entry_for_test(
    period_id: int,
    points: list[dict[str, Any]],
    *,
    generation: int,
    curve_version: int,
    fingerprint: str | None = None,
) -> dict[str, Any]:
    """测试辅助：直接往热缓存塞条目（用于构造「假通/幻影」场景）。"""
    entry = {
        "points": list(points),
        "generation": int(generation),
        "curve_version": int(curve_version),
        "fingerprint": fingerprint or curve_fingerprint(points),
        "built_at": now_iso(),
    }
    _HOT_CACHE[_hot_key(period_id)] = entry
    return entry


# --------------------------------------------------------------------------- #
# 世代台账
# --------------------------------------------------------------------------- #


def ensure_state(conn: sqlite3.Connection, period_id: int) -> sqlite3.Row:
    """确保 curve_cache_state 行存在并返回；缺失时按当前活跃版本初始化（冷态）。"""
    row = conn.execute(
        "SELECT * FROM curve_cache_state WHERE period_id=?", (period_id,)
    ).fetchone()
    if row is not None:
        return row
    active = conn.execute(
        "SELECT version_no FROM curve_versions WHERE period_id=? AND status='active' "
        "ORDER BY version_no DESC LIMIT 1",
        (period_id,),
    ).fetchone()
    version_no = int(active["version_no"]) if active else 0
    ts = now_iso()
    conn.execute(
        """INSERT INTO curve_cache_state(period_id,official_curve_version,cache_generation,
               served_generation,served_curve_version,cache_status,cache_points_count,
               fingerprint,last_invalidated_at,last_invalidated_by,last_aligned_at,updated_at)
           VALUES (?,?,?,0,0,?,?,NULL,NULL,NULL,NULL,?)""",
        (period_id, version_no, version_no, STATUS_COLD, 0, ts),
    )
    return conn.execute(
        "SELECT * FROM curve_cache_state WHERE period_id=?", (period_id,)
    ).fetchone()


def invalidate_curve_cache_state(
    conn: sqlite3.Connection,
    period_id: int,
    *,
    official_version: int,
    actor: str,
    reason: str = "",
) -> dict[str, Any]:
    """在回退/发布事务内推进缓存世代并标记失效（甲写法的缓存失效半边）。

    必须与曲线版本/正式点回写在同一事务里调用；任何落库异常向上抛出，
    由调用方回滚整段事务。本函数只做台账写入与热缓存驱逐，不自行 commit。
    """
    try:
        state = ensure_state(conn, period_id)
        generation = int(state["cache_generation"]) + 1
        ts = now_iso()
        conn.execute(
            """UPDATE curve_cache_state
                  SET official_curve_version=?, cache_generation=?, cache_status=?,
                      last_invalidated_at=?, last_invalidated_by=?, updated_at=?
                WHERE period_id=?""",
            (int(official_version), generation, STATUS_INVALIDATED, ts, actor, ts, period_id),
        )
        evict_hot_cache(period_id)
    except Exception as exc:  # 统一翻译成可识别的失效失败，供事务回滚路径捕获
        if isinstance(exc, CacheInvalidationFailed):
            raise
        raise CacheInvalidationFailed(f"缓存世代失效失败 period={period_id}: {exc}") from exc
    return {
        "period_id": int(period_id),
        "cache_generation": generation,
        "official_curve_version": int(official_version),
        "cache_status": STATUS_INVALIDATED,
        "invalidated_at": ts,
        "invalidated_by": actor,
        "reason": reason,
    }


def _active_version(conn: sqlite3.Connection, period_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM curve_versions WHERE period_id=? AND status='active' "
        "ORDER BY version_no DESC LIMIT 1",
        (period_id,),
    ).fetchone()


def _official_points(conn: sqlite3.Connection, period_id: int) -> list[dict[str, Any]]:
    """正式曲线点：申报曲线服务的 bid_segments 正式表（出清演算的读取源）。"""
    rows = conn.execute(
        """SELECT unit_code, segment_no, price_yuan_mwh, quantity_mwh
             FROM bid_segments
            WHERE period_id=? AND bid_status='submitted'
            ORDER BY unit_code, segment_no""",
        (period_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _cache_block(conn: sqlite3.Connection, period_id: int) -> dict[str, Any]:
    """组装申报曲线页使用的缓存状态块（真假由台账+热缓存实时推导）。"""
    state = ensure_state(conn, period_id)
    hot = hot_peek(period_id)
    official = _official_points(conn, period_id)
    official_fp = curve_fingerprint(official) if official else None
    active = _active_version(conn, period_id)
    version_fp = None
    if active is not None:
        try:
            version_fp = curve_fingerprint(json.loads(active["points_json"]))
        except (json.JSONDecodeError, TypeError):
            version_fp = None

    generation = int(state["cache_generation"])
    official_version = int(state["official_curve_version"]) or (
        int(active["version_no"]) if active else 0
    )
    served_generation = int(state["served_generation"])
    served_version = int(state["served_curve_version"])

    hot_fresh = bool(
        hot
        and hot.get("generation") == generation
        and hot.get("curve_version") == official_version
        and hot.get("fingerprint") == official_fp
    )
    aligned = (
        state["cache_status"] == STATUS_WARM
        and served_generation == generation
        and served_version == official_version
        and hot_fresh
    )
    # cleared 是「失效已真实提交」的推导值：世代台账处于 invalidated 且旧热条目已不在。
    cleared = state["cache_status"] == STATUS_INVALIDATED and not hot_fresh
    return {
        "mutex_key": mutex_key(period_id),
        "cache_status": state["cache_status"],
        "official_curve_version": official_version,
        "cache_generation": generation,
        "served_generation": served_generation,
        "served_curve_version": served_version,
        "aligned": aligned,
        "cleared": cleared,
        "hot_cached": hot is not None,
        "hot_fresh": hot_fresh,
        "fingerprint": official_fp,
        "version_fingerprint": version_fp,
        "content_matches_version": bool(
            official_fp is None and version_fp is None or official_fp == version_fp
        ),
        "last_invalidated_at": state["last_invalidated_at"],
        "last_invalidated_by": state["last_invalidated_by"],
        "last_aligned_at": state["last_aligned_at"],
        "updated_at": state["updated_at"],
    }


def curve_status_payload(conn: sqlite3.Connection, period_id: int) -> dict[str, Any]:
    """申报曲线页状态：活跃版本 + 版本史 + 真实缓存世代块。"""
    active = _active_version(conn, period_id)
    versions = [
        dict(r)
        for r in conn.execute(
            "SELECT id,period_id,version_no,kind,based_on_version,status,point_count,"
            "change_reason,created_by,created_at FROM curve_versions "
            "WHERE period_id=? ORDER BY version_no DESC",
            (period_id,),
        ).fetchall()
    ]
    active_payload = None
    if active is not None:
        active_payload = {
            "id": active["id"],
            "version_no": active["version_no"],
            "kind": active["kind"],
            "based_on_version": active["based_on_version"],
            "status": active["status"],
            "point_count": active["point_count"],
            "change_reason": active["change_reason"],
            "created_by": active["created_by"],
            "created_at": active["created_at"],
        }
    return {
        "period_id": int(period_id),
        "active_version": active_payload,
        "versions": versions,
        "cache": _cache_block(conn, period_id),
    }


def verify_curve_cache(conn: sqlite3.Connection, period_id: int) -> dict[str, Any]:
    """独立核对：版本号 / 缓存世代 / 热缓存指纹 / 正式表与版本快照一致性。

    只读，不重建。任何一项不一致都返回 ``ok=False`` 与逐项 checks，
    专门盯「缓存已清假通」。
    """
    block = _cache_block(conn, period_id)
    state = ensure_state(conn, period_id)
    active = _active_version(conn, period_id)
    checks = {
        "version_present": active is not None,
        "generation_aligned": (
            state["cache_status"] == STATUS_WARM
            and int(state["served_generation"]) == int(state["cache_generation"])
        ),
        "version_aligned": int(state["served_curve_version"])
        == block["official_curve_version"]
        and state["cache_status"] == STATUS_WARM,
        "hot_fresh": bool(block["hot_fresh"]),
        "content_matches_version": bool(block["content_matches_version"]),
    }
    ok = all(checks.values())
    if ok:
        verdict = "aligned"
    elif state["cache_status"] == STATUS_INVALIDATED:
        verdict = "cache_invalidated"
    elif not checks["content_matches_version"]:
        verdict = "content_drift_or_mirage"
    else:
        verdict = "stale_or_mirage"
    return {
        "ok": ok,
        "verdict": verdict,
        "checks": checks,
        "period_id": int(period_id),
        "official": {
            "curve_version": block["official_curve_version"],
            "fingerprint": block["fingerprint"],
        },
        "cache_generation": block["cache_generation"],
        "cache": block,
    }


def rebuild_curve_cache(conn: sqlite3.Connection, period_id: int) -> dict[str, Any]:
    """按正式曲线强制重建热缓存并把世代台账对齐到当前版本（同调用事务，不 commit）。"""
    points, meta = load_curve_for_clearing(conn, period_id, force_rebuild=True)
    return {
        "rebuilt": True,
        "period_id": int(period_id),
        "points_count": len(points),
        "cache_status": STATUS_WARM,
        "aligned": meta["aligned"],
        "served_generation": meta["cache_generation"],
        "served_curve_version": meta["curve_version"],
        "cache_generation": meta["cache_generation"],
        "curve_version": meta["curve_version"],
        "fingerprint": meta["fingerprint"],
    }


# --------------------------------------------------------------------------- #
# 缓存链读入口（出清演算服务唯一曲线读取通道）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CurveRead:
    points: list[dict[str, Any]]
    meta: dict[str, Any]


def load_curve_for_clearing(
    conn: sqlite3.Connection,
    period_id: int,
    *,
    force_rebuild: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """出清演算读取申报曲线的缓存链入口。

    校验顺序：热条目三元组（世代/版本/指纹）→ 命中直接返回；未命中则从
    申报曲线正式表 ``bid_segments`` 读穿重建，并在当前事务内把台账对齐为
    warm。若正式表点与活跃版本快照指纹矛盾（旁路改曲线 / 伪缓存假通），
    置 ``stale_contradiction=True`` 且 ``aligned=False``，由正式出清闸门拒绝。
    """
    state = ensure_state(conn, period_id)
    generation = int(state["cache_generation"])
    active = _active_version(conn, period_id)
    official_version = int(active["version_no"]) if active else int(
        state["official_curve_version"]
    )

    # 正式曲线点与版本快照指纹（权威内容）
    official_points = _official_points(conn, period_id)
    official_fp = curve_fingerprint(official_points) if official_points else None
    version_fp = None
    if active is not None:
        try:
            version_fp = curve_fingerprint(json.loads(active["points_json"]))
        except (json.JSONDecodeError, TypeError):
            version_fp = None
    official_matches_version = (
        active is None or version_fp is None or official_fp == version_fp
    )

    hot = None if force_rebuild else _HOT_CACHE.get(_hot_key(period_id))
    if hot is not None and hot.get("generation") == generation and hot.get(
        "curve_version"
    ) == official_version:
        hot_fp = curve_fingerprint(hot["points"])
        label_self_consistent = hot_fp == hot.get("fingerprint")
        content_fresh = hot_fp == official_fp and (
            version_fp is None or hot_fp == version_fp
        )
        if label_self_consistent and content_fresh:
            return list(hot["points"]), {
                "curve_version": official_version,
                "cache_generation": generation,
                "served_curve_version": official_version,
                "cache_status": STATUS_WARM,
                "aligned": True,
                "cache_hit": True,
                "fingerprint": hot_fp,
                "stale_contradiction": False,
            }
        # 假通/幻影：世代与版本标签都对，热缓存内容却与正式曲线指纹不符。
        # 正式出清闸门必须 fail-closed（409），不得静默读旧点，也不在跑次里偷偷自愈。
        return list(official_points), {
            "curve_version": official_version,
            "cache_generation": generation,
            "served_curve_version": int(state["served_curve_version"]),
            "cache_status": state["cache_status"],
            "aligned": False,
            "cache_hit": False,
            "fingerprint": official_fp,
            "version_fingerprint": version_fp,
            "stale_contradiction": True,
            "mirage": True,
        }

    # 缓存未命中（冷启动 / 回退发布已失效 / 世代推进）：读穿正式曲线重建
    points = official_points
    fp = official_fp
    contradiction = not official_matches_version

    ts = now_iso()
    if not contradiction:
        # 读穿重建：台账对齐到当前世代/版本（随出清事务一起提交）
        conn.execute(
            """UPDATE curve_cache_state
                  SET cache_status=?, served_generation=?, served_curve_version=?,
                      cache_points_count=?, fingerprint=?, last_aligned_at=?, updated_at=?
                WHERE period_id=?""",
            (STATUS_WARM, generation, official_version, len(points), fp, ts, ts, period_id),
        )
        _HOT_CACHE[_hot_key(period_id)] = {
            "points": list(points),
            "generation": generation,
            "curve_version": official_version,
            "fingerprint": fp,
            "built_at": ts,
        }
        aligned = True
    else:
        # 正式表与活跃版本快照矛盾（旁路改曲线）：不标对齐，交闸门拦截
        conn.execute(
            "UPDATE curve_cache_state SET fingerprint=?, updated_at=? WHERE period_id=?",
            (fp, ts, period_id),
        )
        aligned = False

    meta = {
        "curve_version": official_version,
        "cache_generation": generation,
        "served_curve_version": official_version if not contradiction else int(
            state["served_curve_version"]
        ),
        "cache_status": STATUS_WARM if not contradiction else state["cache_status"],
        "aligned": aligned,
        "cache_hit": False,
        "fingerprint": fp,
        "version_fingerprint": version_fp,
        "stale_contradiction": contradiction,
    }
    return points, meta


def formal_run_gate(meta: dict[str, Any]) -> None:
    """正式出清缓存闸门：版本号与缓存世代未对齐 / 指纹矛盾时禁止出清。"""
    if meta.get("stale_contradiction") or not meta.get("aligned"):
        raise CurveGateBlocked(
            "曲线版本号与出清缓存世代未对齐（或缓存内容与正式版本指纹矛盾），"
            "禁止正式出清；请先核对/重建曲线缓存后再跑次"
        )


# --------------------------------------------------------------------------- #
# 「回退清缓存互斥」DB 抢键（复用 row_locks）
# --------------------------------------------------------------------------- #


def _iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def acquire_mutex(
    conn: sqlite3.Connection,
    lock_key: str,
    holder: str,
    *,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> None:
    """非重入抢互斥键；成功返回，失败抛 :class:`MutexBusy`。

    先用主键 INSERT 仲裁（并发下唯一约束决定胜负），并对过期租约做接管。
    调用方应在独立短事务里 commit 抢键结果，使互斥在回退工作事务期间对
    其他请求可见。
    """
    row = conn.execute(
        "SELECT holder, acquired_at, ttl_seconds FROM row_locks WHERE lock_key=?",
        (lock_key,),
    ).fetchone()
    if row is not None:
        acquired = _iso_dt(row["acquired_at"])
        ttl = int(row["ttl_seconds"] or ttl_seconds)
        expired = acquired is not None and (
            datetime.now() - acquired
        ).total_seconds() > ttl
        if not expired:
            raise MutexBusy(lock_key, row["holder"])
        conn.execute("DELETE FROM row_locks WHERE lock_key=?", (lock_key,))
    try:
        conn.execute(
            """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)""",
            (lock_key, holder, now_iso(), int(ttl_seconds)),
        )
    except sqlite3.IntegrityError as exc:  # 并发抢键落败
        holder_row = conn.execute(
            "SELECT holder FROM row_locks WHERE lock_key=?", (lock_key,)
        ).fetchone()
        raise MutexBusy(lock_key, holder_row["holder"] if holder_row else "unknown") from exc


def release_mutex(conn: sqlite3.Connection, lock_key: str) -> None:
    """释放互斥键（幂等；调用方自行 commit）。"""
    conn.execute("DELETE FROM row_locks WHERE lock_key=?", (lock_key,))
