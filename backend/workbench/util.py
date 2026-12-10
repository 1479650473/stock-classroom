# -*- coding: utf-8 -*-
"""工作台公共工具：run_id、哈希、JSON 落盘/读回。

设计：哈希一律"内容哈希"，不依赖 mtime（协议 §3.1）。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import datetime

RUN_ID_PREFIX = "wb"


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def new_run_id() -> str:
    """排序友好的 run_id：wb-YYYYMMDD-HHMMSS-<8hex>。"""
    return f"{RUN_ID_PREFIX}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(path: str, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(chunk), b""):
            h.update(blk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def canonical_json(obj) -> str:
    """确定性 JSON 序列化（键排序、无多余空格）——用于对比与哈希。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest_obj(obj) -> str:
    return sha256_text(canonical_json(obj))


def write_json(path: str, obj) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text + "\n")
    return sha256_text(text + "\n")


def read_json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_jsonl(path: str, rows) -> str:
    """写 JSONL，返回内容哈希。空列表也写空文件（保证产物齐全）。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = [canonical_json(r) for r in rows]
    text = "\n".join(lines) + ("\n" if lines else "")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return sha256_text(text)


def read_jsonl(path: str) -> list:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def write_csv(path: str, rows: list, columns: list) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    buf = [",".join(columns)]
    for r in rows:
        buf.append(",".join(_csv_cell(r.get(c)) for c in columns))
    text = "\n".join(buf) + "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return sha256_text(text)


def _csv_cell(x) -> str:
    if x is None:
        return ""
    if isinstance(x, float):
        return f"{x:.10g}"
    s = str(x)
    return f'"{s}"' if ("," in s or '"' in s) else s


def read_csv(path: str) -> list:
    import csv
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def archive_digest(files: dict) -> str:
    """对 {相对路径: sha256} 求整体摘要（排序后拼接），保证同内容同摘要。"""
    parts = [f"{k}:{files[k]}" for k in sorted(files)]
    return sha256_text("\n".join(parts))

def write_text(path: str, text: str) -> str:
    """写纯文本（统一 LF 结尾），返回内容哈希。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not text.endswith("\n"):
        text += "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return sha256_text(text)
