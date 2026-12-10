# -*- coding: utf-8 -*-
"""运行记录存储（SQLite，WAL）。

修掉旧 `alpha.db` 的缺陷：有 schema_version、有 WAL、有幂等唯一键、有 heartbeat、
有 verdict 表。**不改语义地新增**，历史 alpha_run 后续再迁移。

表：
  run          一次运行（含协议/引擎/策略版本、快照、幂等键、状态、产物目录）
  run_input    输入归档清单（路径 + sha256）
  run_artifact 产物清单（路径 + sha256）
  run_metric   指标长表（name/segment/value）
  run_event    事件流（progress/日志，替代 jobman 内存环）
  run_verdict  验收裁决（人工/自动）
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading

from . import util

SCHEMA_VERSION = "wb-store-v0"
_lock = threading.RLock()

DDL = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);

CREATE TABLE IF NOT EXISTS run (
  run_id          TEXT PRIMARY KEY,
  kind            TEXT NOT NULL,
  status          TEXT NOT NULL,          -- running/succeeded/failed/interrupted
  protocol_id     TEXT NOT NULL,
  engine_version  TEXT NOT NULL,
  engine_commit   TEXT,
  strategy_version TEXT NOT NULL,
  snapshot_id     TEXT,
  pool_id         TEXT,
  n_codes         INTEGER,
  initial_cash    REAL,
  slippage_bps    REAL,
  params_json     TEXT,
  run_dir         TEXT,
  archive_sha256  TEXT,
  idempotency_key TEXT UNIQUE,
  parent_run_id   TEXT,
  submitted_by    TEXT,
  error           TEXT,
  created_at      TEXT NOT NULL,
  started_at      TEXT,
  finished_at     TEXT,
  heartbeat_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_run_status ON run(status);
CREATE INDEX IF NOT EXISTS idx_run_created ON run(created_at);

CREATE TABLE IF NOT EXISTS run_input (
  run_id TEXT NOT NULL, name TEXT NOT NULL, path TEXT, sha256 TEXT,
  bytes INTEGER, PRIMARY KEY (run_id, name)
);
CREATE TABLE IF NOT EXISTS run_artifact (
  run_id TEXT NOT NULL, name TEXT NOT NULL, path TEXT, sha256 TEXT,
  bytes INTEGER, PRIMARY KEY (run_id, name)
);
CREATE TABLE IF NOT EXISTS run_metric (
  run_id TEXT NOT NULL, name TEXT NOT NULL, segment TEXT NOT NULL DEFAULT '',
  value REAL, definition_version TEXT, PRIMARY KEY (run_id, name, segment)
);
CREATE TABLE IF NOT EXISTS run_event (
  run_id TEXT NOT NULL, seq INTEGER NOT NULL, ts TEXT NOT NULL,
  level TEXT NOT NULL, message TEXT NOT NULL, PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS run_verdict (
  run_id TEXT PRIMARY KEY, verdict TEXT NOT NULL, by TEXT, at TEXT, basis TEXT
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    con = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def ensure_schema(con: sqlite3.Connection) -> None:
    with _lock:
        con.executescript(DDL)
        cur = con.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
        if cur is None:
            con.execute("INSERT INTO meta(k,v) VALUES('schema_version',?)", (SCHEMA_VERSION,))
            con.commit()
        elif cur["v"] != SCHEMA_VERSION:
            raise RuntimeError(f"workbench.db schema 版本不匹配：{cur['v']} != {SCHEMA_VERSION}")


def idempotency_key(identity: dict) -> str:
    return util.digest_obj(identity)


def create_run(con, run_id: str, *, kind: str, protocol_id: str,
               engine_version: str, engine_commit: str, strategy_version: str,
               snapshot_id: str, pool_id: str, n_codes: int, initial_cash: float,
               slippage_bps: float, params: dict, run_dir: str,
               idem_key: str | None, submitted_by: str,
               parent_run_id: str | None = None) -> None:
    with _lock:
        con.execute(
            "INSERT INTO run(run_id,kind,status,protocol_id,engine_version,engine_commit,"
            "strategy_version,snapshot_id,pool_id,n_codes,initial_cash,slippage_bps,"
            "params_json,run_dir,idempotency_key,parent_run_id,submitted_by,created_at,"
            "started_at,heartbeat_at) "
            "VALUES(?,?,'running',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, kind, protocol_id, engine_version, engine_commit, strategy_version,
             snapshot_id, pool_id, int(n_codes), float(initial_cash), float(slippage_bps),
             util.canonical_json(params or {}), run_dir, idem_key, parent_run_id,
             submitted_by, util.now_str(), util.now_str(), util.now_str()))
        con.commit()


def finish_run(con, run_id: str, status: str, *, error: str | None = None,
               archive_sha256: str | None = None) -> None:
    with _lock:
        con.execute(
            "UPDATE run SET status=?, finished_at=?, error=? , archive_sha256=COALESCE(?,archive_sha256)"
            " WHERE run_id=?", (status, util.now_str(), error, archive_sha256, run_id))
        con.commit()


def heartbeat(con, run_id: str) -> None:
    with _lock:
        con.execute("UPDATE run SET heartbeat_at=? WHERE run_id=?", (util.now_str(), run_id))
        con.commit()


def add_input(con, run_id: str, name: str, path: str, sha256: str, nbytes: int) -> None:
    with _lock:
        con.execute("INSERT OR REPLACE INTO run_input(run_id,name,path,sha256,bytes) "
                    "VALUES(?,?,?,?,?)", (run_id, name, path, sha256, int(nbytes)))
        con.commit()


def add_artifact(con, run_id: str, name: str, path: str, sha256: str, nbytes: int) -> None:
    with _lock:
        con.execute("INSERT OR REPLACE INTO run_artifact(run_id,name,path,sha256,bytes) "
                    "VALUES(?,?,?,?,?)", (run_id, name, path, sha256, int(nbytes)))
        con.commit()


def add_metric(con, run_id: str, name: str, value: float,
               def_version: str = "wb-metrics-v0", segment: str = "") -> None:
    with _lock:
        con.execute("INSERT OR REPLACE INTO run_metric(run_id,name,segment,value,"
                    "definition_version) VALUES(?,?,?,?,?)",
                    (run_id, name, segment, float(value), def_version))
        con.commit()


def add_event(con, run_id: str, level: str, message: str) -> None:
    with _lock:
        seq = con.execute("SELECT COALESCE(MAX(seq),0)+1 FROM run_event WHERE run_id=?",
                          (run_id,)).fetchone()[0]
        con.execute("INSERT INTO run_event(run_id,seq,ts,level,message) VALUES(?,?,?,?,?)",
                    (run_id, seq, util.now_str(), level, message))
        con.commit()


def set_verdict(con, run_id: str, verdict: str, by: str, basis: str) -> None:
    with _lock:
        con.execute("INSERT OR REPLACE INTO run_verdict(run_id,verdict,by,at,basis) "
                    "VALUES(?,?,?,?,?)", (run_id, verdict, by, util.now_str(), basis))
        con.commit()


def find_by_idempotency(con, key: str):
    row = con.execute("SELECT * FROM run WHERE idempotency_key=? AND status!='failed'",
                      (key,)).fetchone()
    return dict(row) if row else None


def get_run(con, run_id: str):
    row = con.execute("SELECT * FROM run WHERE run_id=?", (run_id,)).fetchone()
    if not row:
        return None
    out = dict(row)
    out["inputs"] = [dict(r) for r in con.execute(
        "SELECT * FROM run_input WHERE run_id=? ORDER BY name", (run_id,))]
    out["artifacts"] = [dict(r) for r in con.execute(
        "SELECT * FROM run_artifact WHERE run_id=? ORDER BY name", (run_id,))]
    out["metrics"] = [dict(r) for r in con.execute(
        "SELECT * FROM run_metric WHERE run_id=? ORDER BY name", (run_id,))]
    out["events"] = [dict(r) for r in con.execute(
        "SELECT * FROM run_event WHERE run_id=? ORDER BY seq", (run_id,))]
    v = con.execute("SELECT * FROM run_verdict WHERE run_id=?", (run_id,)).fetchone()
    out["verdict"] = dict(v) if v else None
    if out.get("params_json"):
        try:
            out["params"] = json.loads(out["params_json"])
        except json.JSONDecodeError:
            out["params"] = {}
    return out


def list_runs(con, limit: int = 50, status: str | None = None):
    q = "SELECT run_id,kind,status,protocol_id,strategy_version,snapshot_id,pool_id," \
        "n_codes,initial_cash,slippage_bps,created_at,finished_at,error,submitted_by " \
        "FROM run"
    args = []
    if status:
        q += " WHERE status=?"
        args.append(status)
    q += " ORDER BY created_at DESC LIMIT ?"
    args.append(int(limit))
    return [dict(r) for r in con.execute(q, args)]


def recover_interrupted(con, stale_seconds: int = 6 * 3600) -> list:
    """把超过 stale_seconds 仍 running 的运行标记为 interrupted。

    **只标记、不自动重跑**（协议：不可重入操作禁止自动重试；
    续跑必须由人/上层显式发起，且从 checkpoint 起）。
    """
    import datetime
    cutoff = (datetime.datetime.now() - datetime.timedelta(seconds=stale_seconds)
              ).strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        rows = con.execute(
            "SELECT run_id FROM run WHERE status='running' AND "
            "COALESCE(heartbeat_at,started_at,created_at) < ?", (cutoff,)).fetchall()
        ids = [r["run_id"] for r in rows]
        for rid in ids:
            con.execute("UPDATE run SET status='interrupted', finished_at=?, "
                        "error=COALESCE(error,'stale running → interrupted') WHERE run_id=?",
                        (util.now_str(), rid))
        con.commit()
    return ids
