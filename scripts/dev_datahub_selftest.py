# -*- coding: utf-8 -*-
"""DataHub 蓝图自检：不启动整个服务，直接建最小 Flask app 打接口。"""
import json
import os
import sys
import time

ROOT = r"D:\小光工作区\projects\stock-classroom"
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from backend.api.blueprints import datahub  # noqa: E402

app = Flask(__name__)
app.register_blueprint(datahub.bp)
c = app.test_client()

t0 = time.time()
r = c.get("/api/datahub/inventory")
print(f"[inventory] {r.status_code} {len(r.data)/1024:.1f} KB  {time.time()-t0:.1f}s")
if r.status_code != 200:
    print(r.data[:600])
    raise SystemExit(1)
d = r.get_json()["data"]
print("  summary:", json.dumps(d["summary"], ensure_ascii=False))
print("  最新交易日:", d["last_trade_date"], "| 缓存年龄:", d.get("cache_age_s"), "s")
for db in d["databases"]:
    print(f"    {db['name']:<18} {db['size_mb']:>9.1f} MB  {len(db['tables']):>3} 表  rows={db['rows']:,}")
print("  表样例:", [(t["db"], t["name"], t["rows"], t["latest"], t["freshness"]["status"]) for t in d["tables"][:5]])

for name, path in (("sources", "/api/datahub/sources"), ("pipeline", "/api/datahub/pipeline")):
    t0 = time.time()
    r = c.get(path)
    print(f"\n[{name}] {r.status_code} {len(r.data)/1024:.1f} KB  {time.time()-t0:.2f}s")
    if r.status_code != 200:
        print(r.data[:800])
        continue
    body = r.get_json()["data"]
    if name == "sources":
        print("  sources:", [(s["key"], s["name"], len(s["data_types"])) for s in body["sources"]])
        print("  data_types:", len(body["data_types"]))
        for dt in body["data_types"][:4]:
            print("   ", dt["key"], dt["label"], "| routes:", [(x["source"], x["role"]) for x in dt["routes"]],
                  "| fresh:", dt["freshness"])
    else:
        print("  steps:", len(body["steps"]), "| summary:", body["summary"])
        print("  run:", {k: body["run"].get(k) for k in ("started", "finished", "state", "ok", "pid")})
        for st in body["steps"][:5]:
            print("   ", st["order"], st["label"], "| sources:", [s["key"] for s in st["sources"]],
                  "| fresh:", st["freshness"], "| last_run:", st.get("last_run"))
        print("  schedules:", [(s["id"], s["time"]) for s in body["schedules"]])
        print("  history tail:", body["history"][-2:])

t0 = time.time()
r = c.get("/api/datahub/table/kline.db/kline_2026")
print(f"\n[table detail] {r.status_code} {time.time()-t0:.2f}s")
if r.status_code == 200:
    d = r.get_json()["data"]
    print("  cols:", [x["name"] for x in d["columns"]], "| rows:", d["rows"], "| latest:", d["latest"])
    print("  sample[0]:", d["sample"][0] if d["sample"] else None)
else:
    print(r.data[:400])
