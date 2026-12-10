# -*- coding: utf-8 -*-
"""Alpha Lab · 研究注册表（SQLite: data/alpha_lab.db）。

四张表：
    study       研究课题（预注册规格 + 冻结清单 + 状态 + 结论）
    study_run   每次执行（GA / 随机基线 / 滚动验证），可关联 alpha.db 的 alpha_run
    study_audit 每次审计（A1..A8 检查明细 + 判定）
    study_note  研究日志（人写的、agent 写的都在这；append-only）

状态机：
    proposed --freeze--> frozen --run--> running --run完成--> audited
                                          └─出错--> failed
    任何状态都可 --archive--> archived（归档但不删除，结论历史不可抹掉）
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional

from ..api.paths import DATA_DIR

DB_PATH = os.path.join(str(DATA_DIR), "alpha_lab.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS study(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT UNIQUE,
    title TEXT NOT NULL DEFAULT '',
    hypothesis TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'proposed',
    spec_json TEXT NOT NULL DEFAULT '{}',
    spec_sha256 TEXT NOT NULL DEFAULT '',
    manifest_json TEXT DEFAULT '{}',
    verdict TEXT DEFAULT 'pending',
    verdict_reason TEXT DEFAULT '',
    created_by TEXT DEFAULT 'human',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    frozen_at TEXT,
    finished_at TEXT,
    meta_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS study_run(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    study_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    job_id TEXT,
    alpha_run_id INTEGER,
    status TEXT NOT NULL DEFAULT 'running',
    result_json TEXT DEFAULT '{}',
    error TEXT,
    started_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS study_audit(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    study_id INTEGER NOT NULL,
    audit_json TEXT NOT NULL DEFAULT '{}',
    verdict TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS study_note(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    study_id INTEGER NOT NULL,
    author TEXT NOT NULL DEFAULT 'system',
    kind TEXT NOT NULL DEFAULT 'note',
    text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_run_study ON study_run(study_id);
CREATE INDEX IF NOT EXISTS idx_audit_study ON study_audit(study_id);
CREATE INDEX IF NOT EXISTS idx_note_study ON study_note(study_id);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _con() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def ensure_schema() -> None:
    con = _con()
    try:
        con.executescript(_SCHEMA)
        con.commit()
    finally:
        con.close()


def _loads(v, default):
    try:
        return json.loads(v) if isinstance(v, str) and v else default
    except Exception:
        return default


def _row_study(row: sqlite3.Row, with_spec: bool = True) -> Dict[str, Any]:
    d = {
        "id": row["id"],
        "slug": row["slug"],
        "title": row["title"],
        "state": row["state"],
        "spec_sha256": row["spec_sha256"],
        "verdict": row["verdict"],
        "verdict_reason": row["verdict_reason"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "frozen_at": row["frozen_at"],
        "finished_at": row["finished_at"],
        "meta": _loads(row["meta_json"], {}),
    }
    if with_spec:
        d["spec"] = _loads(row["spec_json"], {})
        d["hypothesis"] = row["hypothesis"]
        d["manifest"] = _loads(row["manifest_json"], {})
    return d


# ─────────────────────────── 写 ───────────────────────────

def create_study(spec: Dict[str, Any], created_by: str = "human") -> Dict[str, Any]:
    ensure_schema()
    con = _con()
    try:
        cur = con.execute(
            "INSERT INTO study(title, hypothesis, state, spec_json, created_by) VALUES (?,?,?,?,?)",
            (spec.get("title", ""), spec.get("hypothesis", ""), "proposed",
             json.dumps(spec, ensure_ascii=False), created_by),
        )
        sid = int(cur.lastrowid)
        con.execute("UPDATE study SET slug=? WHERE id=?", (f"study-{sid:04d}", sid))
        con.commit()
    finally:
        con.close()
    return get_study(sid)  # type: ignore[return-value]


def freeze_study(study_id: int, manifest: Dict[str, Any], spec_sha256: str) -> None:
    con = _con()
    try:
        con.execute(
            "UPDATE study SET state='frozen', manifest_json=?, spec_sha256=?, frozen_at=? WHERE id=?",
            (json.dumps(manifest, ensure_ascii=False), spec_sha256, _now(), study_id),
        )
        con.commit()
    finally:
        con.close()


def set_state(study_id: int, state: str, *, verdict: Optional[str] = None,
              reason: Optional[str] = None, finished: bool = False) -> None:
    con = _con()
    try:
        sets, args = ["state=?"], [state]
        if verdict is not None:
            sets.append("verdict=?")
            args.append(verdict)
        if reason is not None:
            sets.append("verdict_reason=?")
            args.append(reason[:800])
        if finished:
            sets.append("finished_at=?")
            args.append(_now())
        args.append(study_id)
        con.execute(f"UPDATE study SET {', '.join(sets)} WHERE id=?", args)
        con.commit()
    finally:
        con.close()


def add_run(study_id: int, kind: str, job_id: Optional[str] = None,
            alpha_run_id: Optional[int] = None) -> int:
    con = _con()
    try:
        cur = con.execute(
            "INSERT INTO study_run(study_id, kind, job_id, alpha_run_id, status) VALUES (?,?,?,?, 'running')",
            (study_id, kind, job_id, alpha_run_id),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def finish_run(run_id: int, status: str, result: Optional[Dict] = None,
               error: Optional[str] = None) -> None:
    con = _con()
    try:
        con.execute(
            "UPDATE study_run SET status=?, result_json=?, error=?, finished_at=? WHERE id=?",
            (status, json.dumps(result or {}, ensure_ascii=False, default=str),
             (error or "")[:800] or None, _now(), run_id),
        )
        con.commit()
    finally:
        con.close()


def save_audit(study_id: int, audit: Dict[str, Any], verdict: str) -> int:
    con = _con()
    try:
        cur = con.execute(
            "INSERT INTO study_audit(study_id, audit_json, verdict) VALUES (?,?,?)",
            (study_id, json.dumps(audit, ensure_ascii=False, default=str), verdict),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def add_note(study_id: int, text: str, author: str = "system", kind: str = "note") -> int:
    con = _con()
    try:
        cur = con.execute(
            "INSERT INTO study_note(study_id, author, kind, text) VALUES (?,?,?,?)",
            (study_id, author, kind, text[:4000]),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


# ─────────────────────────── 读 ───────────────────────────

def list_studies(limit: int = 50, state: Optional[str] = None,
                 offset: int = 0) -> List[Dict[str, Any]]:
    ensure_schema()
    con = _con()
    try:
        sql = "SELECT * FROM study"
        args: List[Any] = []
        if state:
            sql += " WHERE state=?"
            args.append(state)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        args += [max(1, min(200, limit)), max(0, offset)]
        rows = con.execute(sql, args).fetchall()
        return [_row_study(r, with_spec=False) for r in rows]
    finally:
        con.close()


def get_study(study_id: int, with_children: bool = True) -> Optional[Dict[str, Any]]:
    ensure_schema()
    con = _con()
    try:
        row = con.execute("SELECT * FROM study WHERE id=?", (study_id,)).fetchone()
        if row is None:
            return None
        d = _row_study(row)
        if with_children:
            d["runs"] = [_loads(r["result_json"], {}) | {
                "id": r["id"], "kind": r["kind"], "job_id": r["job_id"],
                "alpha_run_id": r["alpha_run_id"], "status": r["status"],
                "error": r["error"], "started_at": r["started_at"],
                "finished_at": r["finished_at"]}
                for r in con.execute(
                    "SELECT * FROM study_run WHERE study_id=? ORDER BY id", (study_id,))]
            audits = []
            for a in con.execute(
                    "SELECT * FROM study_audit WHERE study_id=? ORDER BY id DESC", (study_id,)):
                audits.append({"id": a["id"], "verdict": a["verdict"],
                               "created_at": a["created_at"],
                               "audit": _loads(a["audit_json"], {})})
            d["audits"] = audits
            d["notes"] = [{"id": n["id"], "author": n["author"], "kind": n["kind"],
                           "text": n["text"], "created_at": n["created_at"]}
                          for n in con.execute(
                              "SELECT * FROM study_note WHERE study_id=? ORDER BY id", (study_id,))]
        return d
    finally:
        con.close()


def latest_result(study_id: int) -> Optional[Dict[str, Any]]:
    """该课题最近一次成功 run 的 result（审计与前端都用它）。"""
    con = _con()
    try:
        row = con.execute(
            "SELECT * FROM study_run WHERE study_id=? AND status='done' ORDER BY id DESC LIMIT 1",
            (study_id,)).fetchone()
        if row is None:
            return None
        return _loads(row["result_json"], {})
    finally:
        con.close()


def recent_for_context(n: int = 6) -> List[Dict[str, Any]]:
    """给 agent 的上下文：最近 n 个课题的标题/假设/结论/关键指标（不含大 JSON）。"""
    ensure_schema()
    out = []
    for s in list_studies(limit=n):
        full = get_study(s["id"], with_children=False) or {}
        res = latest_result(s["id"]) or {}
        agg = res.get("aggregate") or {}
        out.append({
            "id": s["id"], "title": s["title"], "state": s["state"],
            "verdict": s["verdict"], "reason": (s.get("verdict_reason") or "")[:200],
            "created_by": s["created_by"],
            "hypothesis": (full.get("hypothesis") or "")[:300],
            "ga_vs_random": agg.get("ga_minus_random_mean"),
            "oos_days": agg.get("oos_days"),
        })
    return out


def stats() -> Dict[str, Any]:
    ensure_schema()
    con = _con()
    try:
        rows = con.execute(
            "SELECT state, verdict, COUNT(*) AS n FROM study GROUP BY state, verdict").fetchall()
        by_state: Dict[str, int] = {}
        by_verdict: Dict[str, int] = {}
        for r in rows:
            by_state[r["state"]] = by_state.get(r["state"], 0) + int(r["n"])
            by_verdict[r["verdict"]] = by_verdict.get(r["verdict"], 0) + int(r["n"])
        total = con.execute("SELECT COUNT(*) AS n FROM study").fetchone()["n"]
        return {"total": int(total), "by_state": by_state, "by_verdict": by_verdict}
    finally:
        con.close()
