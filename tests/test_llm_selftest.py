from __future__ import annotations

import json
import subprocess
import sys
import unittest

import _support as support


def run_llm(*args: str, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "commodities.llm", *args],
        cwd=str(support.ROOT),
        env=env or support.clean_env(),
        capture_output=True,
        text=True,
        timeout=90,
    )


class SelftestCommandTests(unittest.TestCase):
    def test_selftest_exits_zero_and_covers_all_paths(self) -> None:
        result = run_llm("--selftest")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["network"])
        self.assertEqual(set(payload["scenarios"]), {"pass", "retry", "fallback"})

        passed = payload["scenarios"]["pass"]
        self.assertTrue(passed["selftest_ok"])
        self.assertEqual(passed["verdict"], "pass")
        self.assertFalse(passed["fallback_used"])
        self.assertEqual(passed["retries"], 0)
        self.assertTrue(passed["bullets"])

        retried = payload["scenarios"]["retry"]
        self.assertTrue(retried["selftest_ok"])
        self.assertEqual(retried["verdict"], "pass")
        self.assertEqual(retried["retries"], 1)
        self.assertEqual(len(retried["attempts"]), 4)

        fallback = payload["scenarios"]["fallback"]
        self.assertTrue(fallback["selftest_ok"])
        self.assertTrue(fallback["fallback_used"])
        self.assertTrue(fallback["no_clear_driver"])
        self.assertEqual(fallback["draft"]["drivers"], [])
        self.assertEqual(fallback["retries"], 1)
        self.assertTrue(fallback["bullets"])

    def test_selftest_prints_no_key_material(self) -> None:
        result = run_llm("--selftest")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("oc_sk", result.stdout)
        self.assertNotIn("Authorization", result.stdout)

    def test_live_check_without_key_is_skipped_and_exits_zero(self) -> None:
        env = support.clean_env()
        env.pop("OPENCODE_API_KEY", None)
        result = run_llm("--live-check", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "skipped: no key")

    def test_selftest_does_not_open_the_database(self) -> None:
        # The command must work from a scratch directory with no config or DB.
        result = subprocess.run(
            [sys.executable, "-m", "commodities.llm", "--selftest"],
            cwd=str(support.ROOT),
            env=support.clean_env(),
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("sqlite", result.stdout.lower())


if __name__ == "__main__":
    unittest.main()
