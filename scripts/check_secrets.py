# -*- coding: utf-8 -*-
"""仓库密钥自检：扫描已跟踪文件中的疑似真实凭据。

用法：
    python scripts/check_secrets.py            # 扫描 git 跟踪文件
    python scripts/check_secrets.py --staged   # 只扫描暂存区

退出码：0=未发现；1=发现疑似凭据（需人工确认/移除）。
说明：测试夹具里的 sk-abc123 / sk-file 等短占位会跳过；真实 Key 不打印全文。
"""
from __future__ import annotations

import re
import subprocess
import sys

# 疑似真实凭据（长度/形态接近真实 Key）
PATTERNS = [
    ("openai/deepseek-like key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b")),
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("aws access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("api_key assignment", re.compile(r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token)\b\s*[=:]\s*[\"'][A-Za-z0-9_\-]{16,}[\"']")),
    ("password assignment", re.compile(r"(?i)\b(password|passwd|pwd)\b\s*[=:]\s*[\"'][^\"'\s]{8,}[\"']")),
]
# 明显是测试占位/文档示例的值，跳过
ALLOW = re.compile(r"(?i)sk-(abc|file|keep|legacy|other|project|builtin|secret|test|demo|example|placeholder|xxxx)")
SKIP_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".db", ".sqlite", ".woff", ".woff2", ".ttf"}


def files() -> list[str]:
    staged = "--staged" in sys.argv
    cmd = ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"] if staged else ["git", "ls-files"]
    out = subprocess.run([*cmd, "-z"], capture_output=True, check=True).stdout.decode("utf-8")
    return [p for p in out.split("\0") if p]


def main() -> int:
    hits = []
    for path in files():
        if any(path.lower().endswith(ext) for ext in SKIP_EXT):
            continue
        try:
            data = open(path, "rb").read()
        except OSError:
            continue
        if b"\x00" in data[:4096]:
            continue
        text = data.decode("utf-8", errors="replace")
        for name, pat in PATTERNS:
            for m in pat.finditer(text):
                snippet = m.group(0)
                if ALLOW.search(snippet):
                    continue
                line = text.count("\n", 0, m.start()) + 1
                masked = snippet[:8] + "***" + snippet[-4:] if len(snippet) > 14 else snippet[:4] + "***"
                hits.append((path, line, name, masked))
    if not hits:
        print("check_secrets: OK（未发现疑似真实凭据）")
        return 0
    print(f"check_secrets: 发现 {len(hits)} 处疑似凭据（请人工确认后移除/改为环境变量）：")
    for path, line, name, masked in hits:
        print(f"  {path}:{line}  [{name}]  {masked}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
