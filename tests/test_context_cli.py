from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _support as support
from test_context_common import add_item, add_observation, context_config, make_conn, seed_feed

from commodities.context.assembler import estimate_pack_tokens
from commodities.models import ContextPack

ROOT = support.ROOT


def run_context_cli(*args: str, cwd: Path | None = None):
    return subprocess.run(
        [sys.executable, "-m", "commodities.context", *args],
        cwd=str(cwd or ROOT),
        env=support.clean_env(),
        capture_output=True,
        text=True,
        timeout=90,
    )


class ContextCliTests(unittest.TestCase):
    def test_fixture_mode_prints_a_valid_pack_under_cap(self) -> None:
        result = run_context_cli(
            "--fixture",
            "--config",
            str(ROOT / "config" / "config.yaml"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        pack = ContextPack.from_json(result.stdout)
        self.assertEqual(pack.trigger.instrument, "gold")
        ids = [item.id for item in pack.items] + [point.id for point in pack.data] + [
            event.id for event in pack.events
        ]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(any(item.id.startswith("H") for item in pack.items))
        self.assertTrue(any(point.id.startswith("D") for point in pack.data))
        self.assertTrue(any(event.id.startswith("E") for event in pack.events))
        self.assertLess(estimate_pack_tokens(pack), 24000)
        self.assertIn("tokens", result.stderr)
        self.assertIn("cap 24000", result.stderr)

    def test_db_mode_with_explicit_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            config = context_config(tmp)
            conn = make_conn(tmp / "db")
            try:
                wire = seed_feed(conn, "synthetic_wire", "wire")
                add_item(
                    conn,
                    wire,
                    guid="cli-item",
                    title="Gold headline",
                    description="Synthetic.",
                    pub="2026-11-10T05:05:00Z",
                    first_seen="2026-11-10T05:06:00Z",
                    commodities=["gold"],
                )
                add_observation(
                    conn,
                    series="comex_gold_registered_oz",
                    as_of="2026-11-09T23:00:00Z",
                    value=995000.0,
                    unit="oz",
                    source="cme",
                )
            finally:
                conn.close()

            result = run_context_cli(
                "--config",
                str(config.config_path),
                "--db",
                str(tmp / "db" / "context.db"),
                "--instrument",
                "gold",
                "--move-pct",
                "-1.4",
                "--start",
                "2026-11-10T05:00:00Z",
                "--end",
                "2026-11-10T05:30:00Z",
                "--now",
                "2026-11-10T05:36:00Z",
                cwd=tmp,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            pack = ContextPack.from_json(result.stdout)
            self.assertEqual(pack.trigger.instrument, "gold")
            self.assertEqual(pack.items[0].id, "H1")
            self.assertEqual(pack.data[0].id, "D1")

    def test_db_mode_requires_trigger_arguments(self) -> None:
        result = run_context_cli("--db", "missing.db")
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing required argument", result.stderr)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
