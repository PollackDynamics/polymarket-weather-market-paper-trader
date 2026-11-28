"""Read-only inspect of the paper bot state and paper.db. No writes."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "paper.db"
HB = ROOT / "data" / "heartbeat.json"
CFG = ROOT / "config.toml"
STOP = ROOT / "data" / "STOP"


def et(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=ET).strftime("%Y-%m-%d %H:%M:%S ET")


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, shell=False)
    return p.returncode, p.stdout, p.stderr


print("=== TIME ===")
print(datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S ET"))

print("\n=== CONFIG sleeves (config.toml only; no .env) ===")
text = CFG.read_text(encoding="utf-8")
for i, line in enumerate(text.splitlines(), 1):
    if line.strip().startswith("name = ") and i < 90:
        print(f"{i}: {line}")

print("\n=== STOP FLAG ===")
print("present" if STOP.exists() else "absent")

print("\n=== HEARTBEAT ===")
if HB.exists():
    hb = json.loads(HB.read_text(encoding="utf-8"))
    age = datetime.now(ET).timestamp() - float(hb.get("ts") or 0)
    print(f"ts={et(hb.get('ts'))} age_sec={age:.1f} pid={hb.get('pid')}")
    print(f"rain_enabled={hb.get('rain_enabled')} ws_connected={hb.get('ws_connected')} markets={hb.get('markets_tracked')}")
    books = hb.get("books") or {}
    for bid, v in books.items():
        print(f" book {bid}: name={v.get('name')}")
        print(f"  equity={v.get('equity')} cash={v.get('cash')} withdrawn={v.get('withdrawn')} open={v.get('open_positions')} halted={v.get('halted')}")
        print(f"  split={v.get('split')}")
    print(" ws_subscribed:")
    for s in hb.get("ws_subscribed") or []:
        print(f"  {s}")
else:
    print("missing")

print("\n=== PYTHON PROCESSES (tasklist / wmic) ===")
code, out, err = run(["tasklist", "/FI", "IMAGENAME eq pythonw.exe", "/V", "/FO", "CSV"])
print(out or err)
ps = (
    "Get-CimInstance Win32_Process | "
    "Where-Object { $_.Name -match 'python' } | "
    "Select-Object ProcessId,ParentProcessId,Name,CreationDate,CommandLine | "
    "Format-List | Out-String -Width 4096"
)
code, out, err = run(["powershell", "-NoProfile", "-Command", ps])
redacted = []
for line in (out or err).splitlines():
    low = line.lower()
    if "api_secret" in low or "webhook" in low or ".env" in low:
        if line.strip().lower().startswith("commandline"):
            redacted.append("CommandLine=<redacted>")
            continue
    redacted.append(line)
print("\n".join(redacted))

print("\n=== SCHEDULED TASKS ===")
# Use schtasks to avoid PowerShell $ interpolation issues
code, out, err = run(["schtasks", "/Query", "/TN", "PolymarketPaperBot", "/V", "/FO", "LIST"])
print(out or err)
code, out, err = run(["schtasks", "/Query", "/TN", "PolymarketPaperBotWatchdog", "/V", "/FO", "LIST"])
print(out or err)

print("\n=== DB FILE SIZES ===")
for p in sorted((ROOT / "data").glob("paper.db*")):
    print(f"{p}  {p.stat().st_size} bytes  mtime={datetime.fromtimestamp(p.stat().st_mtime, tz=ET).strftime('%Y-%m-%d %H:%M:%S ET')}")

print("\n=== DATABASE (read-only, WAL) ===")
con = sqlite3.connect(f"{DB.as_uri()}?mode=ro", uri=True)
con.row_factory = sqlite3.Row

print("-- tables --")
for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1"):
    n = con.execute(f"SELECT COUNT(*) c FROM {r['name']}").fetchone()["c"]
    print(f"  {r['name']}: {n} rows")

print("\n-- state --")
for r in con.execute("SELECT key, value FROM state ORDER BY key"):
    print(f"  {r['key']} = {r['value']}")

print("\n-- trades --")
cols = [d[0] for d in con.execute("SELECT * FROM trades LIMIT 0").description]
print("columns:", cols)
for r in con.execute("SELECT * FROM trades ORDER BY id"):
    d = dict(r)
    print("-" * 60)
    print(f"id={d.get('id')} book={d.get('book')} sleeve={d.get('sleeve')} status={d.get('status')} provisional={d.get('provisional')}")
    print(f"  slug={d.get('slug')}")
    print(f"  event_slug={d.get('event_slug')}")
    print(f"  question={d.get('question')}")
    print(f"  title={d.get('title')}")
    print(f"  side={d.get('side')} side_label={d.get('side_label')} contracts={d.get('contracts')} vwap={d.get('vwap')}")
    print(f"  cost={d.get('cost')} fee={d.get('fee')} fee_gross={d.get('fee_gross')} stake={d.get('stake')} equity_at_entry={d.get('equity_at_entry')}")
    print(f"  entry_ts={et(d.get('entry_ts'))} window_end={et(d.get('window_end'))} settle_ts={et(d.get('settle_ts'))}")
    print(f"  settlement={d.get('settlement')} payout={d.get('payout')} proceeds={d.get('proceeds')} pnl={d.get('pnl')}")

print("\n-- trades summary by sleeve --")
for r in con.execute(
    "SELECT sleeve, status, COUNT(*) n, SUM(pnl) pnl, SUM(cost) cost, SUM(fee) fee, SUM(proceeds) proceeds "
    "FROM trades GROUP BY sleeve, status ORDER BY sleeve, status"
):
    print(dict(r))

print("\n-- settlements --")
for r in con.execute("SELECT * FROM settlements ORDER BY id"):
    d = dict(r)
    d["ts"] = et(d.get("ts"))
    print(d)

print("\n-- withdrawals --")
for r in con.execute("SELECT * FROM withdrawals ORDER BY id"):
    print(dict(r))

print("\n-- halts --")
for r in con.execute("SELECT * FROM halts ORDER BY id"):
    d = dict(r)
    d["ts"] = et(d.get("ts"))
    print(d)

print("\n-- signals (ENTER / notable) --")
for r in con.execute("SELECT id, book, ts, sleeve, slug, side, action, reason, contracts, vwap FROM signals ORDER BY id"):
    d = dict(r)
    d["ts"] = et(d.get("ts"))
    print(d)

print("\n-- equity_snapshots: first, last, min, max --")
n = con.execute("SELECT COUNT(*) c FROM equity_snapshots").fetchone()["c"]
print(f"count={n}")
if n:
    for label, sql in [
        ("first", "SELECT * FROM equity_snapshots ORDER BY ts ASC LIMIT 1"),
        ("last", "SELECT * FROM equity_snapshots ORDER BY ts DESC LIMIT 1"),
        ("max_equity", "SELECT * FROM equity_snapshots ORDER BY equity DESC, ts DESC LIMIT 1"),
        ("min_equity", "SELECT * FROM equity_snapshots ORDER BY equity ASC, ts ASC LIMIT 1"),
    ]:
        d = dict(con.execute(sql).fetchone())
        d["ts"] = et(d.get("ts"))
        print(label, d)
    print("distinct equity values (rounded 4dp) over time:")
    for r in con.execute(
        "SELECT ROUND(equity,4) eq, MIN(ts) first_ts, MAX(ts) last_ts, COUNT(*) n "
        "FROM equity_snapshots GROUP BY ROUND(equity,4) ORDER BY first_ts"
    ):
        print(f"  equity={r['eq']} n={r['n']} first={et(r['first_ts'])} last={et(r['last_ts'])}")

con.close()
print("\nDONE")
