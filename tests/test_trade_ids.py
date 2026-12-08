"""Offline tests: trade ids are unique and strictly increasing, never reused (regression for the
Dec 6 2026 NYC trade that got #2 again after a manual renumber reset the AUTOINCREMENT counter).
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

for _v in ("SLACK_WEBHOOK_URL", "POLYMARKET_US_KEY_ID", "POLYMARKET_US_SECRET_KEY", "LIVE_TRADING"):
    os.environ.pop(_v, None)

from paper.db import DB  # noqa: E402

DEV_DB_FIXTURE = PROJECT_ROOT / "tests" / "fixtures" / "dev_paper.db"
_INS = "INSERT INTO trades(book,sleeve,slug,status) VALUES('W','nyc_high',?,'OPEN')"


def _new(db: DB, slug: str) -> int:
    return db.insert_trade(_INS, (slug,))


def test_ids_increase_and_survive_delete_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / "paper.db"
    db = DB(path)
    ids = [_new(db, f"s{i}") for i in range(3)]
    assert ids == sorted(set(ids)) and len(ids) == 3
    db.x("DELETE FROM trades WHERE id=?", (ids[-1],))  # deleted row's id must not come back
    db.x("UPDATE trades SET status='SETTLED' WHERE id=?", (ids[0],))
    nxt = _new(db, "after-delete")
    assert nxt > max(ids)
    db.conn.close()
    db2 = DB(path)  # restart
    assert _new(db2, "after-restart") > nxt


def test_reset_sequence_and_renumber_cannot_reuse_ids(tmp_path: Path) -> None:
    """Reproduces the bug: a manual renumber put the only trade at id 1 and reset sqlite_sequence,
    so the next trade got id 2 again, a number already published for another trade."""
    path = tmp_path / "paper.db"
    db = DB(path)
    first, second = _new(db, "a"), _new(db, "b")
    assert (first, second) == (1, 2)
    db.x("DELETE FROM trades WHERE id=2")
    db.x("UPDATE trades SET id=1 WHERE id=1")
    db.x("DELETE FROM sqlite_sequence WHERE name='trades'")  # simulate counter reset
    assert _new(db, "c") == 3  # high-water mark keeps it above the published #2
    db.x("UPDATE sqlite_sequence SET seq=0 WHERE name='trades'")
    assert _new(db, "d") == 4


def test_startup_raises_counter_to_referenced_ids(tmp_path: Path) -> None:
    path = tmp_path / "paper.db"
    db = DB(path)
    db.x("INSERT INTO settlements(book,trade_id,slug) VALUES('W',7,'x')")
    db.x("DELETE FROM sqlite_sequence WHERE name='trades'")
    db.conn.close()
    db2 = DB(path)
    assert _new(db2, "n") == 8


def test_dev_fixture_new_trade_id_above_existing(tmp_path: Path) -> None:
    path = tmp_path / "paper.db"
    shutil.copy2(DEV_DB_FIXTURE, path)
    db = DB(path)
    top = max(
        [r[0] for r in db.q("SELECT id FROM trades")]
        + [r[0] for r in db.q("SELECT trade_id FROM settlements")]
    )
    assert _new(db, "fixture-new") > top
