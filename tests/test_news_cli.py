from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _support as support

FIXTURES = support.ROOT / "fixtures" / "news"
NOW = "2026-11-18T04:00:00Z"


def run_news(*args: str, cwd: Path | None = None, env=None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "commodities.news", *args],
        cwd=str(cwd or support.ROOT),
        env=env or support.clean_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )


class NewsCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "news.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_replay_stores_tagged_deduped_items_and_is_idempotent(self) -> None:
        first = run_news(
            "--replay", str(FIXTURES), "--write", str(self.db), "--now", NOW
        )
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        self.assertIn("news collector", first.stdout)
        connection = sqlite3.connect(self.db)
        connection.row_factory = sqlite3.Row
        try:
            count = connection.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            self.assertEqual(count, 19)
            tagged = connection.execute(
                "SELECT title, commodities, themes, is_backlog FROM items WHERE commodities != '[]'"
            ).fetchall()
            self.assertTrue(tagged)
            self.assertTrue(any("gold" in row["commodities"] for row in tagged))
            self.assertTrue(any("crude" in row["commodities"] for row in tagged))
            self.assertTrue(any("fed" in row["themes"] for row in tagged))
            backlog = connection.execute("SELECT COUNT(*) FROM items WHERE is_backlog = 1").fetchone()[0]
            self.assertGreater(backlog, 0)
        finally:
            connection.close()

        second = run_news(
            "--replay", str(FIXTURES), "--write", str(self.db), "--now", NOW
        )
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        connection = sqlite3.connect(self.db)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM items").fetchone()[0], 19)
        finally:
            connection.close()

    def test_health_json_reads_initialized_db(self) -> None:
        replay = run_news("--replay", str(FIXTURES), "--write", str(self.db), "--now", NOW)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        health = run_news("--health", "--db", str(self.db), "--now", NOW, "--json")
        self.assertEqual(health.returncode, 0, health.stderr)
        payload = json.loads(health.stdout)
        self.assertEqual(payload["db"], str(self.db))
        self.assertGreaterEqual(len(payload["feeds"]), 4)
        statuses = {feed["last_status"] for feed in payload["feeds"]}
        self.assertIn("alive", statuses)
        self.assertTrue(all(feed["newest_item_utc"] is not None for feed in payload["feeds"]))

    def test_missing_db_for_health_is_an_error(self) -> None:
        result = run_news("--health", "--db", str(self.tmp / "missing.db"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("error", result.stderr)


if __name__ == "__main__":
    unittest.main()
