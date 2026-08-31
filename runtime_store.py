"""WeMai 跨进程运行时状态存储（WebUI 与核心进程共用）。

三张表都位于 ``wemai_id_map.sqlite3``（WAL 模式），WebUI 进程与核心进程
跨进程读写：

- ``control_commands``：WebUI 触发核心进程动作的命令队列（补拉、热更新等）。
- ``runtime_events``：核心进程写关键事件（发送失败、sidecar 重启等），
  监督器/托盘轮询后弹出通知。
- ``runtime_status``：核心进程周期性写入的运行指标，WebUI 健康面板读取。

所有函数对连接都设置 busy_timeout，避免跨进程写竞争直接抛锁错误。
"""

from __future__ import annotations

import json
import sqlite3
import time

_EVENT_RETENTION_SECONDS = 7 * 86400


def _connect(db_path) -> sqlite3.Connection:
    db = sqlite3.connect(str(db_path), timeout=10)
    db.execute("PRAGMA busy_timeout=10000")
    return db


def _init_tables(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS control_commands ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "command TEXT NOT NULL, "
        "payload TEXT NOT NULL DEFAULT '{}', "
        "status TEXT NOT NULL DEFAULT 'pending', "
        "requested_at REAL NOT NULL, "
        "executed_at REAL, "
        "result TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS runtime_events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "level TEXT NOT NULL DEFAULT 'info', "
        "message TEXT NOT NULL, "
        "created REAL NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS runtime_status ("
        "key TEXT PRIMARY KEY, "
        "value TEXT NOT NULL, "
        "updated REAL NOT NULL)"
    )


def ensure_tables(db_path) -> None:
    """幂等建表；核心进程启动时调用。"""
    with _connect(db_path) as db:
        _init_tables(db)


# ---------- runtime_events ----------

def record_event(db_path, level: str, message: str) -> None:
    """写入一条运行时事件；失败静默（事件记录不能拖垮主流程）。"""
    try:
        with _connect(db_path) as db:
            db.execute(
                "INSERT INTO runtime_events(level,message,created) VALUES(?,?,?)",
                (level, message[:2000], time.time()),
            )
    except sqlite3.Error:
        pass


def read_events(db_path, after_id: int = 0, limit: int = 50) -> list[dict]:
    """读取 after_id 之后的事件；监督器/托盘用于增量通知。"""
    try:
        with _connect(db_path) as db:
            rows = db.execute(
                "SELECT id,level,message,created FROM runtime_events "
                "WHERE id>? ORDER BY id ASC LIMIT ?",
                (int(after_id), int(limit)),
            ).fetchall()
            return [
                {
                    "id": row[0],
                    "level": row[1],
                    "message": row[2],
                    "created": row[3],
                }
                for row in rows
            ]
    except sqlite3.Error:
        return []


def purge_events(db_path) -> None:
    """清理过期事件，防止无界增长。"""
    try:
        with _connect(db_path) as db:
            db.execute(
                "DELETE FROM runtime_events WHERE created<?",
                (time.time() - _EVENT_RETENTION_SECONDS,),
            )
    except sqlite3.Error:
        pass


# ---------- runtime_status ----------

def upsert_status(db_path, values: dict) -> None:
    """批量写入运行指标；失败静默。"""
    if not values:
        return
    now = time.time()
    try:
        with _connect(db_path) as db:
            db.executemany(
                "INSERT INTO runtime_status(key,value,updated) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
                [(key, json.dumps(value, ensure_ascii=False, default=str), now)
                 for key, value in values.items()],
            )
    except sqlite3.Error:
        pass


def read_status(db_path) -> dict:
    try:
        with _connect(db_path) as db:
            rows = db.execute(
                "SELECT key,value FROM runtime_status"
            ).fetchall()
            result = {}
            for key, value in rows:
                try:
                    result[key] = json.loads(value)
                except (TypeError, json.JSONDecodeError):
                    result[key] = value
            return result
    except sqlite3.Error:
        return {}


# ---------- control_commands ----------

def submit_command(db_path, command: str, payload: dict | None = None) -> int:
    """WebUI 侧入队一条命令，返回命令 id。"""
    with _connect(db_path) as db:
        cursor = db.execute(
            "INSERT INTO control_commands(command,payload,status,requested_at) "
            "VALUES(?,?,'pending',?)",
            (command, json.dumps(payload or {}, ensure_ascii=False), time.time()),
        )
        return int(cursor.lastrowid)


def claim_commands(db_path, limit: int = 10) -> list[dict]:
    """核心进程侧认领 pending 命令（pending -> executing）。"""
    with _connect(db_path) as db:
        rows = db.execute(
            "SELECT id,command,payload FROM control_commands "
            "WHERE status='pending' ORDER BY id ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
        claimed = []
        for row in rows:
            cursor = db.execute(
                "UPDATE control_commands SET status='executing' WHERE id=? AND status='pending'",
                (row[0],),
            )
            if cursor.rowcount:
                claimed.append({
                    "id": row[0],
                    "command": row[1],
                    "payload": json.loads(row[2] or "{}"),
                })
        return claimed


def finish_command(db_path, command_id: int, ok: bool, result: object = None) -> None:
    with _connect(db_path) as db:
        db.execute(
            "UPDATE control_commands SET status=?, executed_at=?, result=? WHERE id=?",
            ("done" if ok else "failed", time.time(),
             json.dumps(result, ensure_ascii=False, default=str)[:2000] if result is not None else None,
             int(command_id)),
        )


def read_commands(db_path, limit: int = 30) -> list[dict]:
    """WebUI 查看命令历史。"""
    try:
        with _connect(db_path) as db:
            rows = db.execute(
                "SELECT id,command,payload,status,requested_at,executed_at,result "
                "FROM control_commands ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [
                {
                    "id": row[0],
                    "command": row[1],
                    "payload": json.loads(row[2] or "{}"),
                    "status": row[3],
                    "requestedAt": row[4],
                    "executedAt": row[5],
                    "result": row[6],
                }
                for row in rows
            ]
    except sqlite3.Error:
        return []
