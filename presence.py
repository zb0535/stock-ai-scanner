"""🟢 실시간 접속 중 표시 — 마지막 활동 시각(`user_presence.last_seen_at`)과 접속자 목록.

설계 원칙
---------
- **DB에 남긴다**: Render는 워커가 여럿이고 재시작도 잦다. 프로세스 메모리에만 두면
  다른 워커가 띄운 접속자가 안 보이므로, 마지막 활동 시각은 저장소(PostgreSQL/SQLite)에 쓴다.
- **쓰기는 가볍게**: 인증 요청마다 쓰지 않고, 같은 유저의 마지막 기록에서 `TOUCH_THROTTLE_SEC`
  (15초)가 지났을 때만 UPDATE 한다. 하트비트(`POST /api/presence/ping`)는 `force=True`로
  항상 쓴다 — 45초 주기라 초당 부하가 아니다.
- **접속 중 기준**: `now - last_seen_at <= WINDOW_SEC`(120초). 앱·웹이 45초마다 하트비트를
  보내므로, 두 번 연속 놓치면(90초) 아직 접속 중으로 보고 세 번 놓치면(135초) 오프라인이다.
  탭을 닫거나 로그아웃하면 `leave`로 즉시 지운다.
- **응답에는 닉네임·관리자 여부·마지막 접속만**: PIN·토큰·계좌는 절대 담지 않는다.
- 저장소 오류는 **인증·화면을 막지 않는다**: `touch`/`leave`는 예외를 삼키고, 목록 조회가
  실패하면 "아무도 접속 중이 아님"으로 그린다(접속 표시는 부가 정보라서).
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any

import paper_auth
import paper_store

logger = logging.getLogger("presence")

TABLE_PRESENCE = "user_presence"

# 접속 중으로 볼 최근 활동 창(초)과, 같은 유저의 중복 쓰기를 건너뛰는 간격(초).
WINDOW_SEC = 120
TOUCH_THROTTLE_SEC = 15

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE_PRESENCE} (
    user_id      INTEGER PRIMARY KEY,
    last_seen_at DOUBLE PRECISION NOT NULL,
    updated_at   TEXT
);
"""

_READY: set[str] = set()
_READY_LOCK = threading.Lock()
_TOUCHED: dict[tuple[str, int], float] = {}
_TOUCH_LOCK = threading.Lock()


def _ensure_schema(conn, key: str) -> None:
    if key in _READY:
        return
    with _READY_LOCK:
        if key in _READY:
            return
        for statement in paper_store._split_statements(_SCHEMA):
            conn.execute(statement)
        conn.commit()
        _READY.add(key)


def _connection(db_path: str | None = None, write: bool = False):
    """`paper_users`까지 준비된 연결 — 닉네임을 붙여 읽으려면 사용자 표가 있어야 한다."""
    return paper_auth._connection(db_path, write=write)


def _iso(epoch: float) -> str:
    """epoch(UTC 초) → KST ISO 문자열(`2026-12-02T12:27:21+09:00`)."""
    return datetime.fromtimestamp(float(epoch), paper_store.KST).isoformat(timespec="seconds")


def _label(db_path: str | None = None) -> str:
    try:
        return paper_store.database_label(db_path)
    except Exception:  # 저장소 이름을 못 만들어도 스로틀 키는 필요하다
        return str(db_path or "default")


def touch(user_id: Any, db_path: str | None = None, force: bool = False,
          at: float | None = None) -> float | None:
    """그 유저의 마지막 활동 시각을 지금으로 쓴다. 실패해도 조용히 넘어간다.

    `force=False`(기본)면 이 프로세스에서 `TOUCH_THROTTLE_SEC` 안에 이미 쓴 유저는 건너뛴다.
    `at`은 테스트용 — 그 epoch 초를 마지막 활동으로 남긴다.
    """
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return None
    now = float(at if at is not None else time.time())
    key = (_label(db_path), uid)
    with _TOUCH_LOCK:
        last = _TOUCHED.get(key)
        if not force and last is not None and 0 <= now - last < TOUCH_THROTTLE_SEC:
            return last
        _TOUCHED[key] = now
    try:
        with _connection(db_path, write=True) as (conn, backend):
            _ensure_schema(conn, _label(db_path))
            stamp = _iso(now)
            # UPSERT — SQLite(3.24+)와 PostgreSQL 모두 같은 문법이다.
            # (`UPDATE` 뒤 `rowcount`로 INSERT를 가르면 백엔드마다 값이 달라 위험하다.)
            conn.execute(paper_store._sql(
                f"INSERT INTO {TABLE_PRESENCE} (user_id, last_seen_at, updated_at)"
                " VALUES (?, ?, ?) ON CONFLICT (user_id) DO UPDATE SET"
                " last_seen_at = excluded.last_seen_at, updated_at = excluded.updated_at",
                backend), (uid, now, stamp))
    except Exception as exc:  # 접속 표시 때문에 로그인·조회가 막히면 안 된다
        with _TOUCH_LOCK:
            _TOUCHED.pop(key, None)
        logger.warning("접속 시각 기록 실패(user %s): %s: %s", uid, type(exc).__name__,
                       str(exc)[:150])
        return None
    return now


def last_activity() -> float | None:
    """이 프로세스가 마지막으로 접속 활동을 기록한 시각(epoch 초). 없으면 `None`.

    **DB를 보지 않는다** — 백그라운드 루프(상태 스냅샷 예열)가 '지금 앱을 보는 사람이 있나'를
    확인할 때 쓴다. 인증된 요청마다 `touch()`가 15초 스로틀로 이 값을 갱신한다.
    """
    with _TOUCH_LOCK:
        stamps = [float(stamp) for stamp in _TOUCHED.values() if stamp]
    return max(stamps) if stamps else None


def leave(user_id: Any, db_path: str | None = None) -> bool:
    """오프라인 처리 — 그 유저의 접속 기록을 지운다(탭 닫기·로그아웃). 실패해도 조용히."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    with _TOUCH_LOCK:
        _TOUCHED.pop((_label(db_path), uid), None)
    try:
        with _connection(db_path, write=True) as (conn, backend):
            _ensure_schema(conn, _label(db_path))
            conn.execute(paper_store._sql(
                f"DELETE FROM {TABLE_PRESENCE} WHERE user_id = ?", backend), (uid,))
    except Exception as exc:
        logger.warning("오프라인 처리 실패(user %s): %s: %s", uid, type(exc).__name__,
                       str(exc)[:150])
        return False
    return True


def snapshot(db_path: str | None = None, now: float | None = None) -> dict:
    """접속 현황 한 벌 — 접속 중인 유저 목록 + 모든 유저의 마지막 접속.

    반환::

        {
          "now": 1764..., "window_sec": 120, "count": 2,
          "users": [{"user_id", "nickname", "is_admin", "last_seen_at", "seconds_ago"}, ...],
          "last_seen": {user_id: {"last_seen_at": ISO, "seconds_ago": 3.2, "is_online": True}},
        }
    """
    current = float(now if now is not None else time.time())
    out = {"now": current, "window_sec": WINDOW_SEC, "count": 0, "users": [],
           "last_seen": {}}
    try:
        with _connection(db_path) as (conn, backend):
            _ensure_schema(conn, _label(db_path))
            seen = paper_store._rows(conn.execute(paper_store._sql(
                f"SELECT user_id, last_seen_at FROM {TABLE_PRESENCE}", backend)))
            users = paper_store._rows(conn.execute(paper_store._sql(
                f"SELECT id, nickname, is_admin FROM {paper_auth.TABLE_USERS}", backend)))
    except Exception as exc:
        logger.warning("접속 현황 조회 실패: %s: %s", type(exc).__name__, str(exc)[:150])
        return out
    names = {int(row.get("id") or 0): row for row in users}
    last_seen: dict[int, dict] = {}
    for row in seen:
        try:
            uid = int(row.get("user_id") or 0)
            stamp = float(row.get("last_seen_at") or 0.0)
        except (TypeError, ValueError):
            continue
        if not uid or not stamp:
            continue
        age = max(0.0, current - stamp)
        last_seen[uid] = {"last_seen_at": _iso(stamp), "seconds_ago": round(age, 1),
                          "is_online": age <= WINDOW_SEC}
    online = []
    for uid, info in last_seen.items():
        if not info["is_online"]:
            continue
        user = names.get(uid) or {}
        online.append({
            "user_id": uid,
            "nickname": str(user.get("nickname") or "").strip() or f"#{uid}",
            "is_admin": bool(user.get("is_admin")),
            **info,
        })
    online.sort(key=lambda row: (row["seconds_ago"], row["user_id"]))
    out["users"] = online
    out["count"] = len(online)
    out["last_seen"] = last_seen
    return out


def is_online(snap: dict | None, user_id: Any) -> bool:
    try:
        return bool(((snap or {}).get("last_seen") or {}).get(int(user_id), {}).get("is_online"))
    except (TypeError, ValueError):
        return False


def decorate_rows(rows: list[dict] | None, snap: dict | None) -> list[dict]:
    """랭킹 행들에 `is_online`(그리고 마지막 접속)을 붙인다 — 캐시된 랭킹에도 매번 새로 칠한다."""
    last_seen = (snap or {}).get("last_seen") or {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            info = last_seen.get(int(row.get("user_id") or 0)) or {}
        except (TypeError, ValueError):
            info = {}
        row["is_online"] = bool(info.get("is_online"))
        row["last_seen_at"] = info.get("last_seen_at")
    return rows or []


def decorate_body(body: dict, snap: dict | None = None, db_path: str | None = None,
                  rows_key: str = "rows") -> dict:
    """랭킹 응답에 `online_users`·`online_count`와 행별 `is_online`을 더한다."""
    current = snap or snapshot(db_path)
    body["online_users"] = current.get("users") or []
    body["online_count"] = int(current.get("count") or 0)
    decorate_rows(body.get(rows_key) or [], current)
    return body


def decorate_admin_users(body: dict, snap: dict | None = None,
                         db_path: str | None = None) -> dict:
    """관리자 유저 목록에 `is_online`·`last_seen_at`(없으면 null)과 접속 수를 더한다."""
    current = snap or snapshot(db_path)
    body["online_users"] = current.get("users") or []
    body["online_count"] = int(current.get("count") or 0)
    decorate_rows(body.get("users") or [], current)
    return body


def ping_payload(user: dict, db_path: str | None = None) -> dict:
    """`POST /api/presence/ping` 응답 — 내 접속 시각과 지금 접속 중인 수."""
    at = touch(user.get("id"), db_path, force=True)
    snap = snapshot(db_path)
    return {
        "ok": True,
        "user_id": int(user.get("id") or 0),
        "last_seen_at": _iso(at or time.time()),
        "online_count": int(snap.get("count") or 0),
        "window_sec": WINDOW_SEC,
        "heartbeat_sec": 45,
    }
