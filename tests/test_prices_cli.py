from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _support as support

from commodities.timeutil import parse_utc, to_utc_iso

FIXTURES = support.ROOT / "fixtures"


def run_prices(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "commodities.prices", *args],
        cwd=str(cwd or support.ROOT),
        env=support.clean_env(),
        capture_output=True,
        text=True,
        timeout=90,
    )


class PriceCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_replay_prints_a_gold_trigger_and_is_idempotent(self) -> None:
        database = self.root / "replay.db"
        first = run_prices("--replay", "fixtures/prices", "--write", str(database))
        self.assertEqual(first.returncode, 0, first.stderr)
        payload = json.loads(first.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["ticks_written"], 2000)
        self.assertEqual(payload["triggers_created"], 1)
        trigger = payload["triggers"][0]
        self.assertEqual(trigger["instrument"], "gold")
        self.assertGreater(trigger["return_pct"], 1.5)
        self.assertEqual(trigger["threshold_used"], 0.6)

        second = run_prices("--replay", "fixtures/prices", "--write", str(database))
        self.assertEqual(second.returncode, 0, second.stderr)
        again = json.loads(second.stdout)
        self.assertEqual(again["ticks_written"], 0)
        self.assertEqual(again["triggers_created"], 0)

    def test_check_kite_uses_a_fresh_cache_without_a_network(self) -> None:
        now = parse_utc("2026-11-18T04:00:00Z")
        cache = self.root / "cache"
        cache.mkdir()
        (cache / "kite_instruments_MCX.csv").write_bytes(
            (FIXTURES / "kite" / "instruments_MCX.csv").read_bytes()
        )
        (cache / "kite_instruments_MCX.meta.json").write_text(
            json.dumps(
                {
                    "etag": 'W/"fixture"',
                    "fetched_utc": to_utc_iso(now),
                    "url": "fixture",
                    "exchange": "MCX",
                    "rows": 18,
                }
            ),
            encoding="utf-8",
        )
        result = run_prices(
            "--check-kite",
            "--offline",
            "--cache",
            str(cache),
            "--now",
            to_utc_iso(now),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["source"], "cache")
        self.assertEqual(set(payload["instruments"]), {"gold", "silver", "copper", "crude"})
        self.assertEqual(payload["instruments"]["gold"]["front"], "GOLD26DECFUT")
        self.assertEqual(payload["instruments"]["crude"]["front"], "CRUDEOIL26DECFUT")
        self.assertEqual(payload["instruments"]["gold"]["roll_date"], "2026-12-01")

    def test_calibrate_reads_a_replay_database(self) -> None:
        database = self.root / "calibrate.db"
        replay = run_prices("--replay", "fixtures/prices", "--write", str(database))
        self.assertEqual(replay.returncode, 0, replay.stderr)
        result = run_prices("--calibrate", "--days", "20", "--db", str(database))
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(set(payload["instruments"]), {"gold", "silver", "copper", "crude"})
        gold = payload["instruments"]["gold"]
        self.assertEqual(gold["floor_pct"], 0.6)
        self.assertIn("threshold_pct", gold)
        self.assertIn("trigger_count", gold)


if __name__ == "__main__":
    unittest.main()
