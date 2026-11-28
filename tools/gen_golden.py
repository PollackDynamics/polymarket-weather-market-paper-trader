"""Generate canonical golden-master outputs from a given codebase root.

Usage:
  .venv\\Scripts\\python.exe tools\\gen_golden.py --code-root "..\\pm-baseline" --out tests\\golden
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCENARIOS_SCRIPT = PROJECT_ROOT / "tests" / "parity" / "scenarios.py"
DEFAULT_DEV_DB = PROJECT_ROOT / "tests" / "fixtures" / "dev_paper.db"


def run_scenarios_subprocess(
    code_root: Path,
    out_dir: Path,
    dev_db: Path = DEFAULT_DEV_DB,
    scenarios: list[str] | None = None,
) -> subprocess.CompletedProcess:
    code_root = code_root.resolve()
    out_dir = out_dir.resolve()
    dev_db = dev_db.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    for var in ("SLACK_WEBHOOK_URL", "POLYMARKET_US_KEY_ID", "POLYMARKET_US_SECRET_KEY", "LIVE_TRADING"):
        env.pop(var, None)
    # Put code_root first on PYTHONPATH so `import paper` always resolves inside code_root.
    env["PYTHONPATH"] = str(code_root)
    env["PYTHONUTF8"] = "1"

    with tempfile.TemporaryDirectory(prefix="pm_parity_cwd_") as cwd_tmp:
        # Copy the fixture DB into the temp directory so SQLite never creates -wal/-shm sidecars beside it.
        tmp_dev_db = Path(cwd_tmp) / dev_db.name
        shutil.copy2(dev_db, tmp_dev_db)
        cmd = [
            sys.executable,
            str(SCENARIOS_SCRIPT),
            "--code-root",
            str(code_root),
            "--dev-db",
            str(tmp_dev_db),
            "--out",
            str(out_dir),
        ]
        if scenarios:
            cmd += ["--scenarios", ",".join(scenarios)]
        return subprocess.run(
            cmd,
            cwd=cwd_tmp,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--code-root", required=True, type=Path, help="Path to baseline or target repo root")
    ap.add_argument("--out", default=PROJECT_ROOT / "tests" / "golden", type=Path, help="Output directory for golden JSONs")
    ap.add_argument("--dev-db", default=DEFAULT_DEV_DB, type=Path, help="Path to read-only dev DB snapshot")
    ap.add_argument("--scenarios", default="", help="Optional comma-separated subset of scenarios")
    args = ap.parse_args()

    subset = [s.strip() for s in args.scenarios.split(",") if s.strip()] or None
    proc = run_scenarios_subprocess(args.code_root, args.out, dev_db=args.dev_db, scenarios=subset)
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.stderr:
        print(proc.stderr, file=sys.stderr, end="")
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
