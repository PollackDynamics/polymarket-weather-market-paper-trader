"""Backtest parity harness (Run C): NEW vs ORIGINAL (be115c9) vs Linux box reference results.

Runs the reference backtest scripts in ``data/backtest_inputs/workspace/pm-vol`` without modifying
them, using a temporary Windows ``subst`` drive so hard-coded POSIX paths (``/workspace/pm-vol``,
``/workspace/pmbot-rebuild/new``, ``/tmp``) resolve cleanly against the mapped drive.

Always unmaps the ``subst`` drive and removes temporary staging/output directories in ``finally``.
Never modifies ``results/``, never posts to Slack, never touches ``C:\\legacy\\polymarket-bot``,
and never hits the network.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKTEST_INPUTS_DIR = PROJECT_ROOT / "data" / "backtest_inputs"
PM_VOL_DIR = BACKTEST_INPUTS_DIR / "workspace" / "pm-vol"
RESULTS_DIR = PM_VOL_DIR / "results"
BASELINE_COMMIT = "be115c9"

LIVEGATES_OUTPUT_SUFFIXES = (
    "summary.csv",
    "trades.csv",
    "sleeves.csv",
    "blocked_entries.json",
    "canvas_curves.json",
    "equity_points.csv",
    "equity_weekly_with_stress.csv",
)

STRIP_ENV_VARS = (
    "SLACK_WEBHOOK_URL",
    "POLYMARKET_US_KEY_ID",
    "POLYMARKET_US_SECRET_KEY",
    "LIVE_TRADING",
    "LG_OUT",
    "PYTHONPATH",
)


def inputs_available() -> bool:
    """Return True when the local gitignored backtest inputs directory is present."""
    return (
        (PM_VOL_DIR / "livegates_backtest.py").exists()
        and (PM_VOL_DIR / "data" / "rainwind" / "obs.pkl").exists()
        and (PM_VOL_DIR / "data" / "premid" / "state.pkl").exists()
        and (RESULTS_DIR / "livegates_summary.csv").exists()
    )


def pick_free_drive() -> str:
    """Pick a free Windows drive letter from Q..Z (searching Z down to Q)."""
    for letter in "ZYXWVUTSRQ":
        if not Path(f"{letter}:\\").exists():
            return letter
    raise RuntimeError("No free Windows drive letter available in Q..Z for subst")


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for var in STRIP_ENV_VARS:
        env.pop(var, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def _extract_git_archive(commit: str, dest: Path, paths: list[str]) -> None:
    """Extract specific paths from a git commit into ``dest`` using ``git archive`` (no worktree)."""
    raw = subprocess.check_output(
        ["git", "archive", "--format=tar", commit, *paths],
        cwd=str(PROJECT_ROOT),
    )
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        tf.extractall(dest, filter="data")


def stage_code(code_kind: str, dest_root: Path) -> None:
    """Populate ``dest_root`` with ``paper/`` (and ``config.toml``) for ``new`` or ``orig``."""
    if dest_root.exists():
        shutil.rmtree(dest_root)
    dest_root.mkdir(parents=True, exist_ok=True)
    if code_kind == "new":
        shutil.copytree(
            PROJECT_ROOT / "paper",
            dest_root / "paper",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        shutil.copy2(PROJECT_ROOT / "config.toml", dest_root / "config.toml")
    elif code_kind == "orig":
        _extract_git_archive(BASELINE_COMMIT, dest_root, ["paper", "config.toml"])
    else:
        raise ValueError(f"Unsupported code_kind: {code_kind!r} (expected 'new' or 'orig')")


@contextmanager
def subst_mount(inputs_root: Path = BACKTEST_INPUTS_DIR) -> Iterator[str]:
    """Map ``inputs_root`` to a free drive letter (Q..Z), ensuring ``<drive>:\\tmp`` exists.

    Always removes temporary directories created under ``inputs_root`` (``tmp`` and
    ``workspace\\pmbot-rebuild``) and unmaps ``subst <drive>: /D`` on exit.
    """
    if not inputs_root.exists():
        raise FileNotFoundError(f"Backtest inputs directory not found: {inputs_root}")
    drive = pick_free_drive()
    tmp_dir = inputs_root / "tmp"
    pmbot_dir = inputs_root / "workspace" / "pmbot-rebuild"
    created_tmp = not tmp_dir.exists()
    created_pmbot = not pmbot_dir.exists()

    res = subprocess.run(
        ["subst", f"{drive}:", str(inputs_root.resolve())],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"subst {drive}: failed ({res.returncode}): {res.stdout} {res.stderr}")

    try:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        yield drive
    finally:
        # Remove temporary staging/output folders before unmapping so inputs_root stays clean.
        for path, should_remove in ((tmp_dir, created_tmp), (pmbot_dir, created_pmbot)):
            if should_remove and path.exists():
                shutil.rmtree(path, ignore_errors=True)
        unmap = subprocess.run(
            ["subst", f"{drive}:", "/D"],
            capture_output=True,
            text=True,
            check=False,
        )
        if unmap.returncode != 0:
            raise RuntimeError(
                f"Failed to unmap subst {drive}: ({unmap.returncode}): {unmap.stdout} {unmap.stderr}"
            )


def normalize_newlines(text: str) -> str:
    """Normalize Windows csv ``\\r\\r\\n``, CRLF ``\\r\\n``, and CR ``\\r`` to LF ``\\n``."""
    return text.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")


def compare_output_file(ref_path: Path, actual_path: Path) -> dict[str, Any]:
    """Compare a generated CSV/JSON file to its Linux box reference.

    Checks exact normalized text equality (ensuring floats match verbatim as written) AND
    parsed CSV/JSON equality.
    """
    if not ref_path.exists():
        return {"ok": False, "error": f"Reference file missing: {ref_path}"}
    if not actual_path.exists():
        return {"ok": False, "error": f"Actual file missing: {actual_path}"}

    ref_text = normalize_newlines(ref_path.read_bytes().decode("utf-8"))
    act_text = normalize_newlines(actual_path.read_bytes().decode("utf-8"))
    text_match = ref_text == act_text

    parsed_match = False
    rows_count: int | None = None
    parse_error: str | None = None
    if ref_path.suffix.lower() == ".json":
        try:
            ref_obj = json.loads(ref_text)
            act_obj = json.loads(act_text)
            parsed_match = ref_obj == act_obj
        except Exception as exc:  # noqa: BLE001
            parse_error = f"JSON parse error: {exc}"
    elif ref_path.suffix.lower() == ".csv":
        try:
            ref_rows = list(csv.reader(io.StringIO(ref_text)))
            act_rows = list(csv.reader(io.StringIO(act_text)))
            parsed_match = ref_rows == act_rows
            rows_count = max(0, len(act_rows) - 1)
        except Exception as exc:  # noqa: BLE001
            parse_error = f"CSV parse error: {exc}"
    else:
        parsed_match = text_match

    diff_preview = ""
    if not text_match:
        diff_lines = list(
            difflib.unified_diff(
                ref_text.splitlines(keepends=True),
                act_text.splitlines(keepends=True),
                fromfile=f"ref/{ref_path.name}",
                tofile=f"actual/{actual_path.name}",
                n=2,
            )
        )
        diff_preview = "".join(diff_lines[:60])

    return {
        "ok": text_match and parsed_match and parse_error is None,
        "text_match": text_match,
        "parsed_match": parsed_match,
        "rows": rows_count,
        "ref_bytes": ref_path.stat().st_size,
        "actual_bytes": actual_path.stat().st_size,
        "error": parse_error,
        "diff_preview": diff_preview,
    }


def _read_csv_dicts(path: Path) -> list[dict[str, str]]:
    text = normalize_newlines(path.read_bytes().decode("utf-8"))
    return list(csv.DictReader(io.StringIO(text)))


def run_livegates(code_kind: str, mode: str = "primary") -> dict[str, Any]:
    """Run ``livegates_backtest.py <mode>`` for ``new`` or ``orig`` and compare against reference."""
    if mode == "primary":
        pfx = "livegates_"
        ref_dir = RESULTS_DIR
        ref_pfx = "livegates_"
    elif mode == "repro":
        pfx = "sens_repro_"
        ref_dir = RESULTS_DIR / "livegates_sens"
        ref_pfx = "sens_repro_"
    else:
        raise ValueError(f"Unsupported mode: {mode!r} (expected 'primary' or 'repro')")

    t0 = time.perf_counter()
    with subst_mount() as drive:
        staged_root = Path(f"{drive}:\\workspace\\pmbot-rebuild\\new")
        stage_code(code_kind, staged_root)

        out_sub = f"out_{mode}_{code_kind}"
        out_dir = Path(f"{drive}:\\tmp\\{out_sub}")
        out_dir.mkdir(parents=True, exist_ok=True)
        lg_out = f"/tmp/{out_sub}/"

        proc = subprocess.run(
            [sys.executable, "livegates_backtest.py", mode, pfx],
            cwd=f"{drive}:\\workspace\\pm-vol",
            env=_clean_env({"LG_OUT": lg_out}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        elapsed = round(time.perf_counter() - t0, 2)

        files_report: dict[str, Any] = {}
        headline: dict[str, Any] = {}
        sleeves: list[dict[str, str]] = []
        if proc.returncode == 0:
            for suffix in LIVEGATES_OUTPUT_SUFFIXES:
                ref_path = ref_dir / f"{ref_pfx}{suffix}"
                act_path = out_dir / f"{pfx}{suffix}"
                files_report[suffix] = compare_output_file(ref_path, act_path)

            summary_rows = _read_csv_dicts(out_dir / f"{pfx}summary.csv")
            if summary_rows:
                r = summary_rows[0]
                headline = {
                    "tv_in_sample": r["tv_in_sample"],
                    "ending_equity": r["ending_equity"],
                    "total_withdrawn": r["total_withdrawn"],
                    "tv_central_spaced": r["tv_central_spaced"],
                    "tv_central_late": r["tv_central_late"],
                    "tv_stress_spaced": r["tv_stress_spaced"],
                    "tv_stress_late": r["tv_stress_late"],
                    "worst_stress_tv": r["worst_stress_tv"],
                    "max_dd_any": r["max_dd_any"],
                    "lowest_tv_any_stress": r["lowest_tv_any_stress"],
                    "fills_total": int(r["fills_total"]),
                    "fills_by_sleeve": json.loads(r["fills_by_sleeve"]),
                    "rain_fills": int(r["rain_fills"]),
                    "rain_wins": int(r["rain_wins"]),
                    "rain_pnl_in_sample": r["rain_pnl_in_sample"],
                    "cap_blocked_markets": int(r["cap_blocked_markets"]),
                    "cap_reduced_entries": int(r["cap_reduced_entries"]),
                    "max_open_cost_usd": r["max_open_cost_usd"],
                    "max_open_cost_pct_equity": r["max_open_cost_pct_equity"],
                }
            sleeves = _read_csv_dicts(out_dir / f"{pfx}sleeves.csv")

        all_ok = (
            proc.returncode == 0
            and bool(files_report)
            and all(v["ok"] for v in files_report.values())
        )
        return {
            "code_kind": code_kind,
            "mode": mode,
            "returncode": proc.returncode,
            "elapsed_sec": elapsed,
            "ok": all_ok,
            "headline": headline,
            "sleeves": sleeves,
            "files": files_report,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }


_W1_SUBPROCESS_SCRIPT = r"""
import csv
import json
import os
import pickle
import sys

sys.path.insert(0, "/workspace/pm-vol")
import w1_deployed_backtest as w

events, obs, cli, _ = pickle.load(open("/workspace/pm-vol/data/premid/state.pkl", "rb"))
wx = w.w1_us(events, obs)
out_csv = os.environ["W1_OUT_CSV"]
keys = list(wx[0].keys())
with open(out_csv, "w", encoding="utf-8") as f:
    cw = csv.DictWriter(f, fieldnames=keys)
    cw.writeheader()
    for row in wx:
        cw.writerow(row)
print(json.dumps({
    "n": len(wx),
    "losses": sum(1 for t in wx if not t["resolved_win"]),
    "nyc": sum(1 for t in wx if t["station"] == "NYC"),
    "sfo": sum(1 for t in wx if t["station"] == "SFO"),
    "paper_w1_file": w.W1Model.__module__,
}))
"""


def run_w1_decisions(code_kind: str) -> dict[str, Any]:
    """Run ``w1_deployed_backtest.w1_us(events, obs)`` over ``state.pkl`` and compare to reference."""
    t0 = time.perf_counter()
    with subst_mount() as drive:
        staged_root = Path(f"{drive}:\\workspace\\pmbot-rebuild\\new")
        stage_code(code_kind, staged_root)

        out_dir = Path(f"{drive}:\\tmp\\out_w1_{code_kind}")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_csv = out_dir / "w1_deployed_weather_trades.csv"

        proc = subprocess.run(
            [sys.executable, "-c", _W1_SUBPROCESS_SCRIPT],
            cwd=f"{drive}:\\workspace\\pm-vol",
            env=_clean_env({"W1_OUT_CSV": str(out_csv)}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        elapsed = round(time.perf_counter() - t0, 2)

        ref_csv = RESULTS_DIR / "w1_deployed_weather_trades.csv"
        cmp_res = compare_output_file(ref_csv, out_csv) if proc.returncode == 0 else {"ok": False}
        meta = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.returncode == 0 and proc.stdout.strip() else {}
        return {
            "code_kind": code_kind,
            "returncode": proc.returncode,
            "elapsed_sec": elapsed,
            "ok": proc.returncode == 0 and cmp_res["ok"],
            "meta": meta,
            "file": cmp_res,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }


_GATE_CROSSCHECK_SCRIPT = r"""
import bisect
import csv
import glob
import io
import json
import os
import pickle
import re
import sys
import tempfile
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

# Hard-block any real network calls.
def _blocked(*args, **kwargs):
    raise RuntimeError("Network access is blocked during backtest gate cross-check")

requests.Session.request = _blocked
requests.request = _blocked
requests.get = _blocked
requests.post = _blocked
urllib.request.urlopen = _blocked

code_root = Path(os.environ["CODE_ROOT"]).resolve()
pm_vol = Path(os.environ["PM_VOL_DIR"]).resolve()
out_json = Path(os.environ["CROSSCHECK_OUT_JSON"]).resolve()

# Import the code under test first.
sys.path.insert(0, str(code_root))
from paper.config import load_config
from paper.db import DB
from paper.engine import Engine
from paper.pricing import Book
from paper.rain import RainCli, RainMetarSource, TRACE
from paper.w1 import MetarSource, rnd
import paper.slack as paper_slack

# Disable Slack unconditionally.
paper_slack.post = lambda *a, **kw: False

# Also allow unpickling state.pkl (which references premid_backtest in pm-vol).
sys.path.append(str(pm_vol))

BOOK_TO_RAIN_SLEEVE = {
    "rain_klax": "rain_lax",
    "rain_ksfo": "rain_sfo",
    "rain_kphl": "rain_phl",
    "rain_knyc": "rain_nyc",
    "rain_kmdw": "rain_mdw",
}
STATION_TO_W1_SLEEVE = {
    "NYC": "nyc_high",
    "SFO": "sf_high",
}

WETRX = re.compile(r"(^|[\s\-\+])(VC)?(SH|TS|FZ)?(RA|DZ|SN|UP|PL|GR|GS)")

def _f(x):
    try:
        return float(x)
    except Exception:
        return None

def _norm(text: str) -> str:
    return text.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")

def _read_csv(path: Path) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(_norm(path.read_bytes().decode("utf-8")))))

# Load backtest reference trades and archives.
lg_trades = _read_csv(pm_vol / "results" / "livegates_trades.csv")
w1_csv_rows = _read_csv(pm_vol / "results" / "w1_deployed_weather_trades.csv")
w1_csv_by_key = {(r["market_slug"], int(r["entry_ts"])): r for r in w1_csv_rows}

rain_dir = pm_vol / "data" / "rainwind"
S_obs = pickle.load(open(rain_dir / "obs.pkl", "rb"))
M_rain = pickle.load(open(rain_dir / "markets.pkl", "rb"))
LAMP = pickle.load(open(rain_dir / "lamp.pkl", "rb"))
LK = {st: sorted(v) for st, v in LAMP.items()}
M_rain_by_slug = {m["slug"]: m for m in M_rain}

# Load neighbour CSV archives -> synthesize METAR strings matching archived p01i + wxcodes.
NBR_ROWS: dict[str, list[tuple[int, str]]] = {}
for fpath in glob.glob(str(rain_dir / "nbr" / "*.csv")):
    st_code = Path(fpath).stem.upper()
    icao = f"K{st_code}" if not st_code.startswith("K") else st_code
    rows_out = []
    with open(fpath, encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            ts = int(datetime.strptime(r["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())
            p = r["p01i"]
            wx = (r["wxcodes"] or "").strip()
            pv = _f(p)
            body_wx = f" {wx}" if (wx and wx != "M") else ""
            if p == "T":
                rmk_p = " P0000"
            elif pv is not None and pv > 0:
                rmk_p = f" P{max(1, int(round(pv * 100))):04d}"
            else:
                rmk_p = ""
            raw = f"{icao} 000000Z 00000KT 10SM{body_wx} CLR 20/10 A3000 RMK AO2{rmk_p}"
            rows_out.append((ts, raw))
    rows_out.sort(key=lambda x: x[0])
    NBR_ROWS[icao] = rows_out

# Load NBS (NBM p06) archives for the 3 R2 stations.
NBS: dict[str, tuple[list[int], dict[int, list[tuple[int, float]]]]] = {}
for st in ("klax", "ksfo", "kphl"):
    fs = glob.glob(str(rain_dir / "mos" / f"NBS_{st.upper()}_*.csv"))
    df = pd.concat([pd.read_csv(f, usecols=["runtime", "ftime", "p06"]) for f in fs if open(f).read(7) == "runtime"])
    df = df.dropna(subset=["p06"])
    df["rt"] = (pd.to_datetime(df["runtime"], utc=True) - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta("1s")
    df["ft"] = (pd.to_datetime(df["ftime"], utc=True) - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta("1s")
    d = defaultdict(list)
    for rt, ft, p in zip(df.rt, df.ft, df.p06):
        d[int(rt)].append((int(ft), float(p)))
    NBS[st] = (sorted(d), dict(d))

# Load W1 state.pkl.
w1_events, w1_obs, _, _ = pickle.load(open(pm_vol / "data" / "premid" / "state.pkl", "rb"))
w1_events_by_key = {(E["station"], E["day"]): E for E in w1_events}


class _DummyRest:
    def market_book(self, slug):
        return None


class _DummyStream:
    def set_desired(self, slugs):
        pass
    def get(self, slug):
        return None


class _FakeRainMetar(RainMetarSource):
    def __init__(self, lag_sec: int = 600):
        super().__init__("http://unused", "http://unused", poll_sec=999999, lag_sec=lag_sec)
        self.last_source = "archive"
    def refresh(self, stations, force=False):
        return None


class _FakeW1Metar(MetarSource):
    def __init__(self, lag_sec: int = 600):
        super().__init__("http://unused", "http://unused", poll_sec=999999, lag_sec=lag_sec)
        self.last_source = "archive"
    def refresh(self, stations, force=False):
        return None


class _FakeRainCli(RainCli):
    def __init__(self):
        super().__init__("http://unused", "http://unused", ttl=999999)
    def refresh(self, station, location, day, force=False):
        return None


class _FakeMos:
    def __init__(self):
        self.responses: dict[tuple[str, str], tuple[float | None, list[dict]]] = {}
    def latest(self, station: str, model: str):
        return self.responses.get((station, model), (None, []))


class _FakeNwsHourly:
    def __init__(self):
        self.response: dict = {"update_ts": None, "periods": []}
    def hourly(self, station: str, lat: float, lon: float):
        return self.response


def _build_engine(tmp_dir: Path) -> Engine:
    # Copy code_root/config.toml and disable transition.old_bot_guard if present.
    cfg_text = (code_root / "config.toml").read_text(encoding="utf-8")
    cfg_text = cfg_text.replace("old_bot_guard = true", "old_bot_guard = false")
    cfg_path = tmp_dir / "config.toml"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg = load_config(cfg_path)
    db = DB(tmp_dir / "crosscheck.db")
    eng = Engine(cfg, db, _DummyRest(), _DummyStream(), dry_slack=True, dry_run=True)
    eng.rain_metar = _FakeRainMetar(lag_sec=int(cfg["weather"].get("obs_lag_sec", 600)))
    eng.rain_cli = _FakeRainCli()
    eng.mos = _FakeMos()
    eng.nws_hourly = _FakeNwsHourly()
    eng.metar = _FakeW1Metar(lag_sec=int(cfg["weather"].get("obs_lag_sec", 600)))
    return eng


from contextlib import ExitStack
with ExitStack() as _stack:
    tmp_dir = Path(_stack.enter_context(tempfile.TemporaryDirectory()))
    eng = _build_engine(tmp_dir)
    _stack.callback(eng.db.conn.close)
    books_by_slug: dict[str, Book] = {}
    eng.get_book = lambda slug: books_by_slug.get(slug)

    sleeve_by_name = {s.name: s for s in eng.cfg.sleeves}

    # --- 1. Cross-check all 30 rain fills ---
    rain_results = []
    for row in lg_trades:
        if not row["book"].startswith("rain_"):
            continue
        slug = row["market_slug"]
        m_arch = M_rain_by_slug[slug]
        st = m_arch["station"]          # e.g. "klax"
        day = m_arch["day"]             # e.g. "2026-11-04"
        d0 = int(m_arch["d0"])
        entry_ts = int(row["entry_ts"])
        entry_px = float(row["entry_px"])
        rule_expected = row["window_label"]   # "R1" or "R2"
        side_expected = "up" if row["side"] == "Yes" else "down"
        sleeve = sleeve_by_name[BOOK_TO_RAIN_SLEEVE[row["book"]]]

        # Compliance layer 2 check (allowed) for reporting legacy rainc- vs raincli-.
        # allowed() returns None when allowed, or a rejection reason string when blocked.
        ev_stub = {"seriesId": 582, "slug": m_arch["event_slug"], "title": f"Rain {day}"}
        mkt_stub = {"_series_id": 582, "slug": slug, "title": m_arch["title"], "question": m_arch["title"]}
        allowed_reason = eng.allowed(sleeve, ev_stub, mkt_stub)
        allowed_live = allowed_reason is None

        # Populate primary station METARs from obs.pkl (using live RainMetarSource._rec / parse_p).
        eng.rain_metar.obs = {}
        st_obs = {}
        for o in S_obs[st][0].get(day, []):
            st_obs[int(o["ts"])] = RainMetarSource._rec(o["metar"], o["tmpf"])
        eng.rain_metar.obs[sleeve.station] = st_obs

        # Populate neighbour METARs from nbr/*.csv in [d0, entry_ts].
        for n_icao in sleeve.params.get("neighbors", []):
            nbr_obs = {}
            arr = NBR_ROWS.get(n_icao, [])
            lo_idx = bisect.bisect_left(arr, (d0, ""))
            for ts, raw in arr[lo_idx:]:
                if ts > entry_ts:
                    break
                nbr_obs[ts] = RainMetarSource._rec(raw, None)
            eng.rain_metar.obs[n_icao] = nbr_obs

        # Populate prior-day CLI from obs.pkl.
        eng.rain_cli.cache = {}
        prev = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        cli_rec = S_obs[st][1].get(prev)
        if cli_rec and cli_rec.get("product"):
            iss = datetime.strptime(cli_rec["product"][:12], "%Y%m%d%H%M").replace(tzinfo=timezone.utc).timestamp()
            eng.rain_cli.cache[(sleeve.station, prev)] = {
                "precip": RainCli._val(cli_rec.get("precip")),
                "issued": iss,
                "product": cli_rec["product"],
                "source": "IEM CLI",
            }

        # Populate LAMP (LAV) from lamp.pkl: archive is 6-hourly -> treat latest run <= entry_ts-3600 as fresh.
        eng.mos.responses = {}
        lamp_archive_age_h = None
        if st in LK:
            ks = LK[st]
            i = bisect.bisect_right(ks, entry_ts - 3600)
            if i > 0:
                rt = ks[i - 1]
                if entry_ts - rt <= 7 * 3600:
                    lamp_archive_age_h = round((entry_ts - rt) / 3600, 3)
                    lav_rows = [{"_ft": float(ft), "ppo": p} for ft, p in LAMP[st][rt]]
                    eng.mos.responses[(sleeve.station, "LAV")] = (float(entry_ts - 1800), lav_rows)

        # Populate NBM (NBS) from archive mos/NBS_*.csv (exact archive timestamps, 1.5h availability lag).
        nbm_archive_age_h = None
        nbm_archive_gap = False
        if st in NBS:
            ks, d_nbs = NBS[st]
            i = bisect.bisect_right(ks, entry_ts - 5400)
            if i > 0:
                nrt = ks[i - 1]
                nbm_archive_age_h = round((entry_ts - nrt) / 3600, 3)
                nbs_rows = [{"_ft": float(ft), "p06": float(p)} for ft, p in d_nbs[nrt]]
                eng.mos.responses[(sleeve.station, "NBS")] = (float(nrt), nbs_rows)
                if entry_ts - nrt > 12 * 3600:
                    nbm_archive_gap = True
            else:
                nbm_archive_gap = True

        # Fake NWS hourly PoP as passing (not archived).
        eng.nws_hourly.response = {
            "update_ts": float(entry_ts - 1800),
            "periods": [(float(entry_ts - 1800), float(d0 + 86400 + 3600), 0.0)],
        }

        # Populate order book at entry_px.
        books_by_slug.clear()
        if side_expected == "up":
            books_by_slug[slug] = Book(slug, bids=[], offers=[(entry_px, 100.0)], state="MARKET_STATE_OPEN", ts=entry_ts, source="rest")
        else:
            books_by_slug[slug] = Book(slug, bids=[(round(1.0 - entry_px, 4), 100.0)], offers=[], state="MARKET_STATE_OPEN", ts=entry_ts, source="rest")

        mkt = {
            "slug": slug,
            "event_slug": m_arch["event_slug"],
            "sleeve": sleeve.name,
            "title": m_arch["title"],
            "fee_coef": m_arch["fee"] or 0.11,
            "status": "open",
            "window_start": float(d0),
            "window_end": float(d0 + 86400 - 60),
        }

        eng.rain_gate_sig.clear()
        orig_time = time.time
        time.time = lambda _t=float(entry_ts): _t
        try:
            res = eng.evaluate_event(sleeve, m_arch["event_slug"], [mkt], float(entry_ts))
            status_if_gap_passed = None
            detail_if_gap_passed = None
            if res["status"] != "signal" and rule_expected == "R2" and nbm_archive_gap:
                # Re-run with NBM faked as passing (mirrors primary backtest's nbs_gap="pass").
                eng.mos.responses[(sleeve.station, "NBS")] = (
                    float(entry_ts - 5400),
                    [{"_ft": float(d0 + 86400), "p06": 0.0}],
                )
                eng.rain_gate_sig.clear()
                res2 = eng.evaluate_event(sleeve, m_arch["event_slug"], [mkt], float(entry_ts))
                status_if_gap_passed = res2["status"]
                detail_if_gap_passed = res2["detail"]
        finally:
            time.time = orig_time

        opt_side = res["options"][0][1] if res.get("options") else None
        opt_ask = res["options"][0][0] if res.get("options") else None
        rain_results.append({
            "slug": slug,
            "book": row["book"],
            "sleeve": sleeve.name,
            "day": day,
            "rule_expected": rule_expected,
            "side_expected": side_expected,
            "entry_ts": entry_ts,
            "entry_px": entry_px,
            "allowed_raincli": allowed_live,
            "allowed_reason": allowed_reason,
            "status": res["status"],
            "detail": res["detail"],
            "opt_side": opt_side,
            "opt_ask": opt_ask,
            "p": (res.get("info") or {}).get("p"),
            "ev": round((res.get("rain") or {}).get("ev"), 6) if (res.get("rain") or {}).get("ev") is not None else None,
            "lamp_archive_age_h": lamp_archive_age_h,
            "lamp_would_fail_2h_on_archive": (lamp_archive_age_h is not None and lamp_archive_age_h > 2.0),
            "nbm_archive_age_h": nbm_archive_age_h,
            "nbm_archive_gap": nbm_archive_gap,
            "status_if_nbm_gap_passed": status_if_gap_passed,
            "detail_if_nbm_gap_passed": detail_if_gap_passed,
        })

    # --- 2. Cross-check all 146 W1 fills ---
    w1_results = []
    for row in lg_trades:
        if row["book"] not in ("temp_high_nyc", "temp_high_sf"):
            continue
        slug = row["market_slug"]
        entry_ts = int(row["entry_ts"])
        entry_px = float(row["entry_px"])
        w1_csv = w1_csv_by_key[(slug, entry_ts)]
        st = w1_csv["station"]      # "NYC" or "SFO"
        day = w1_csv["climate_date"]
        sleeve = sleeve_by_name[STATION_TO_W1_SLEEVE[st]]
        E = w1_events_by_key[(st, day)]

        # Populate MetarSource with state.pkl obs (whole-F round half up).
        eng.metar.obs = {
            sleeve.station: {int(t.timestamp()): rnd(v) for t, _, v in w1_obs[st][day]}
        }

        def _eval_w1_mode(use_market_coef: bool):
            books_by_slug.clear()
            mkts = []
            for m in E["markets"]:
                m_slug = m["market_slug"]
                mclose = m["close_ts"] or (int(eng.cfg["weather"].get("obs_lag_sec", 600)) and 0)
                hist_map = {t: sp_ for t, _, sp_ in m["hist"]}
                ask_val = hist_map.get(entry_ts)
                if ask_val is not None:
                    ask_f = float(ask_val)
                    books_by_slug[m_slug] = Book(
                        m_slug,
                        bids=[(round(1.0 - ask_f, 4), 100.0)],
                        offers=[],
                        state="MARKET_STATE_OPEN",
                        ts=entry_ts,
                        source="rest",
                    )
                mkts.append({
                    "slug": m_slug,
                    "event_slug": m["event_slug"],
                    "sleeve": sleeve.name,
                    "title": m["title"],
                    "fee_coef": m.get("fee_coefficient") if use_market_coef else None,
                    "status": "open",
                    "window_start": 0.0,
                    "window_end": float(m["close_ts"] or (entry_ts + 3600)),
                })
            orig_time = time.time
            time.time = lambda _t=float(entry_ts): _t
            try:
                res = eng.evaluate_event(sleeve, w1_csv["event_slug"], mkts, float(entry_ts))
            finally:
                time.time = orig_time
            if res.get("options"):
                opt_ask, opt_side, opt_m, _ = res["options"][0]
                sel_row = next(x for x in res["rows"] if x["market"] is opt_m)
                return {
                    "status": res["status"],
                    "detail": res["detail"],
                    "selected_slug": opt_m["slug"],
                    "selected_side": opt_side,
                    "selected_ask": opt_ask,
                    "p_yes": round(sel_row["p"], 5),
                    "ev": round(sel_row["ev"], 4),
                    "M": res["w1"]["M"],
                    "T": res["w1"]["T"],
                    "hr_lst": round(res["w1"]["hr"], 2),
                }
            return {
                "status": res["status"],
                "detail": res["detail"],
                "selected_slug": None,
                "selected_side": None,
                "selected_ask": None,
                "p_yes": None,
                "ev": None,
                "M": (res.get("w1") or {}).get("M"),
                "T": (res.get("w1") or {}).get("T"),
                "hr_lst": round((res.get("w1") or {}).get("hr", 0.0), 2),
            }

        bt_theta = _eval_w1_mode(use_market_coef=False)
        live_theta = _eval_w1_mode(use_market_coef=True)
        w1_results.append({
            "slug": slug,
            "station": st,
            "day": day,
            "entry_ts": entry_ts,
            "entry_px": entry_px,
            "csv_M": int(w1_csv["M"]),
            "csv_T": float(w1_csv["T"]),
            "csv_hr_lst": float(w1_csv["hr_lst"]),
            "csv_p_yes": float(w1_csv["p_yes"]),
            "csv_ev": float(w1_csv["ev"]),
            "bt_theta": bt_theta,
            "live_theta": live_theta,
            "matches_csv_bt_theta": (
                bt_theta["status"] == "signal"
                and bt_theta["selected_slug"] == slug
                and bt_theta["selected_side"] == "down"
                and bt_theta["M"] == int(w1_csv["M"])
                and bt_theta["T"] == float(w1_csv["T"])
                and bt_theta["p_yes"] == float(w1_csv["p_yes"])
                and bt_theta["ev"] == float(w1_csv["ev"])
            ),
            "matches_slug_p_live_theta": (
                live_theta["status"] == "signal"
                and live_theta["selected_slug"] == slug
                and live_theta["selected_side"] == "down"
                and live_theta["p_yes"] == float(w1_csv["p_yes"])
            ),
        })

    out_json.write_text(
        json.dumps(
            {
                "rain": rain_results,
                "w1": w1_results,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
"""


def run_gate_crosscheck(code_kind: str) -> dict[str, Any]:
    """Run the gate-level live-engine cross-check on all 176 fills for ``new`` or ``orig``."""
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix=f"pm_gate_{code_kind}_") as td:
        tmp_path = Path(td)
        staged_root = tmp_path / "code"
        stage_code(code_kind, staged_root)
        out_json = tmp_path / "crosscheck.json"

        proc = subprocess.run(
            [sys.executable, "-c", _GATE_CROSSCHECK_SCRIPT],
            cwd=str(PROJECT_ROOT),
            env=_clean_env(
                {
                    "CODE_ROOT": str(staged_root),
                    "PM_VOL_DIR": str(PM_VOL_DIR.resolve()),
                    "CROSSCHECK_OUT_JSON": str(out_json),
                }
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        elapsed = round(time.perf_counter() - t0, 2)
        if proc.returncode != 0:
            return {
                "code_kind": code_kind,
                "returncode": proc.returncode,
                "elapsed_sec": elapsed,
                "ok": False,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "data": None,
            }

        data = json.loads(out_json.read_text(encoding="utf-8"))
        rain = data["rain"]
        w1 = data["w1"]

        rain_signals = [r for r in rain if r["status"] == "signal" and r["opt_side"] == r["side_expected"]]
        rain_non_signals = [r for r in rain if not (r["status"] == "signal" and r["opt_side"] == r["side_expected"])]
        rain_legacy_rainc = [r for r in rain if not r["allowed_raincli"]]
        rain_lamp_2h_archive = [r for r in rain if r["rule_expected"] == "R2" and r["lamp_would_fail_2h_on_archive"]]
        w1_bt_ok = [r for r in w1 if r["matches_csv_bt_theta"]]
        w1_live_ok = [r for r in w1 if r["matches_slug_p_live_theta"]]

        return {
            "code_kind": code_kind,
            "returncode": 0,
            "elapsed_sec": elapsed,
            "ok": (
                len(rain) == 30
                and len(w1) == 146
                and len(w1_bt_ok) == 146
                and len(w1_live_ok) == 146
                and all(
                    r["nbm_archive_gap"] and r["status_if_nbm_gap_passed"] == "signal"
                    for r in rain_non_signals
                )
            ),
            "summary": {
                "rain_total": len(rain),
                "rain_direct_signal": len(rain_signals),
                "rain_non_signal": [
                    {
                        "slug": r["slug"],
                        "day": r["day"],
                        "rule": r["rule_expected"],
                        "status": r["status"],
                        "detail": r["detail"],
                        "nbm_archive_gap": r["nbm_archive_gap"],
                        "status_if_nbm_gap_passed": r["status_if_nbm_gap_passed"],
                    }
                    for r in rain_non_signals
                ],
                "rain_legacy_rainc_count": len(rain_legacy_rainc),
                "rain_legacy_rainc_slugs": [r["slug"] for r in rain_legacy_rainc],
                "rain_r2_lamp_gt_2h_on_archive_count": len(rain_lamp_2h_archive),
                "w1_total": len(w1),
                "w1_exact_csv_match_bt_theta": len(w1_bt_ok),
                "w1_same_slug_p_live_theta": len(w1_live_ok),
            },
            "data": data,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }


def run_all(include_repro: bool = True) -> dict[str, Any]:
    """Run all 4 Run C parity checks for both NEW and ORIGINAL (be115c9) code."""
    results: dict[str, Any] = {
        "livegates_primary_new": run_livegates("new", "primary"),
        "livegates_primary_orig": run_livegates("orig", "primary"),
    }
    if include_repro:
        results["livegates_repro_new"] = run_livegates("new", "repro")
        results["livegates_repro_orig"] = run_livegates("orig", "repro")
    results["w1_decisions_new"] = run_w1_decisions("new")
    results["w1_decisions_orig"] = run_w1_decisions("orig")
    results["gate_crosscheck_new"] = run_gate_crosscheck("new")
    results["gate_crosscheck_orig"] = run_gate_crosscheck("orig")
    results["gate_crosscheck_new_eq_orig"] = (
        results["gate_crosscheck_new"]["data"] is not None
        and results["gate_crosscheck_new"]["data"] == results["gate_crosscheck_orig"]["data"]
    )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Run C backtest parity verification")
    parser.add_argument("--no-repro", action="store_true", help="Skip livegates repro mode")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON summary output path")
    args = parser.parse_args()

    if not inputs_available():
        print(f"ERROR: Backtest inputs not found under {PM_VOL_DIR}", file=sys.stderr)
        return 2

    res = run_all(include_repro=not args.no_repro)

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(res, indent=2, default=str), encoding="utf-8")

    # Compact console summary
    for key in (
        "livegates_primary_new",
        "livegates_primary_orig",
        "livegates_repro_new",
        "livegates_repro_orig",
    ):
        if key not in res:
            continue
        r = res[key]
        hl = r.get("headline") or {}
        print(
            f"{key:24s} ok={r['ok']} rc={r['returncode']} t={r['elapsed_sec']}s "
            f"tv={hl.get('tv_in_sample')} worst={hl.get('worst_stress_tv')} "
            f"dd={hl.get('max_dd_any')} fills={hl.get('fills_total')} "
            f"rain={hl.get('rain_wins')}/{hl.get('rain_fills')} (+${hl.get('rain_pnl_in_sample')})"
        )
        for fname, fcmp in (r.get("files") or {}).items():
            if not fcmp.get("ok"):
                print(f"  DIFF {fname}: {fcmp.get('error') or fcmp.get('diff_preview', '')[:400]}")

    for key in ("w1_decisions_new", "w1_decisions_orig"):
        r = res[key]
        print(f"{key:24s} ok={r['ok']} rc={r['returncode']} t={r['elapsed_sec']}s meta={r.get('meta')}")

    for key in ("gate_crosscheck_new", "gate_crosscheck_orig"):
        r = res[key]
        print(f"{key:24s} ok={r['ok']} rc={r['returncode']} t={r['elapsed_sec']}s summary={r.get('summary')}")
    print(f"gate_crosscheck NEW == ORIG: {res['gate_crosscheck_new_eq_orig']}")

    overall_ok = all(
        res[k]["ok"]
        for k in res
        if isinstance(res[k], dict) and "ok" in res[k]
    ) and bool(res["gate_crosscheck_new_eq_orig"])
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
