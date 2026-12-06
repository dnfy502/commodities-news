"""The deployed units must match the real CLI.

These tests are the cheap guard against the class of bug where a systemd unit
(or the cron alternative) is written or edited against a CLI that has moved on:
a renamed flag, a removed positional argument, a command that now defaults to
dry-run.  They read the files in ``deploy/`` and feed the exact argv to the
argparse parser the CLI really uses -- no ``--help`` (which exits), no shell,
no network, no systemd, no database.
"""

from __future__ import annotations

import contextlib
import io
import re
import shlex
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from commodities.cli import build_parser  # noqa: E402

UNIT_DIR = ROOT / "deploy" / "systemd"
CRON_EXAMPLE = ROOT / "deploy" / "cron.example"

PYTHON = "/usr/bin/python3"

# Timer -> the exact wall-clock it must fire at (IST, no DST).
EXPECTED_CALENDARS = {
    "commodities-brief-morning.timer": "*-*-* 08:30:00 Asia/Kolkata",
    "commodities-brief-evening.timer": "*-*-* 22:00:00 Asia/Kolkata",
    "commodities-heartbeat.timer": "*-*-* 09:00:00 Asia/Kolkata",
    "commodities-doctor.timer": "*-*-* 08:15:00 Asia/Kolkata",
    "commodities-kite-login.timer": "*-*-* 08:40:00 Asia/Kolkata",
    "commodities-backup.timer": "*-*-* 03:15:00 Asia/Kolkata",
}

# Monotonic timers -> the period they must use.
EXPECTED_PERIODS = {
    "commodities-cycle.timer": "30min",
    "commodities-pollers.timer": "2min",
    "commodities-pollers-cftc.timer": "10min",
    "commodities-event.timer": "5min",
}


def _logical_lines(text: str) -> list[str]:
    """Join systemd's trailing-backslash continuations (none today; supported)."""
    lines: list[str] = []
    buffer = ""
    for raw in text.splitlines():
        line = raw.rstrip()
        if buffer:
            buffer += " " + line.strip()
        else:
            buffer = line
        if buffer.endswith("\\"):
            buffer = buffer[:-1].rstrip()
            continue
        lines.append(buffer)
        buffer = ""
    if buffer:
        lines.append(buffer)
    return lines


def read_unit(path: Path) -> dict[str, list[str]]:
    """Map ``Section.Key`` -> list of values (repeats preserved, comments dropped)."""
    records: dict[str, list[str]] = {}
    section = ""
    for line in _logical_lines(path.read_text(encoding="utf-8")):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
            continue
        key, sep, value = stripped.partition("=")
        if not sep:
            continue
        records.setdefault(f"{section}.{key.strip()}", []).append(value.strip())
    return records


def unit_value(records: dict[str, list[str]], key: str) -> str:
    values = records.get(key) or []
    if len(values) != 1:
        raise AssertionError(f"expected exactly one {key}=, found {len(values)}")
    return values[0]


def exec_argv(records: dict[str, list[str]]) -> list[list[str]]:
    """Every ExecStart= as an argv, preserving the quoting systemd would use."""
    return [shlex.split(value) for value in records.get("Service.ExecStart", [])]


def commodities_argv(argv: list[str]) -> list[str]:
    """Return the argv handed to ``commodities`` after ``<python> -m commodities``."""
    try:
        index = argv.index("commodities")
    except ValueError:  # pragma: no cover - a clear failure below is better
        raise AssertionError(f"no 'commodities' token in ExecStart argv: {argv}") from None
    assert index >= 2, f"expected '<python> -m commodities', got: {argv}"
    if argv[index - 1] != "-m" or argv[index - 2] != PYTHON:
        raise AssertionError(
            f"ExecStart must use '{PYTHON} -m commodities' (see docs/DEPLOYMENT.md), got: {argv}"
        )
    return argv[index + 1 :]


def active_lines(path: Path) -> list[str]:
    """Non-comment, non-blank lines (comments may *discuss* removed flags)."""
    return [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith(("#", ";"))
    ]


def parse(argv: list[str]):
    """Parse exactly as the CLI does, with argparse's exit noise swallowed."""
    return build_parser().parse_args(argv)


def parse_rejects(argv: list[str]) -> bool:
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            build_parser().parse_args(argv)
        except SystemExit as exc:
            return exc.code != 0
    return False


class ServiceExecStartTests(unittest.TestCase):
    def test_every_service_has_one_parseable_execstart(self) -> None:
        services = sorted(UNIT_DIR.glob("*.service"))
        self.assertTrue(services, "no .service files found in deploy/systemd")
        for path in services:
            with self.subTest(unit=path.name):
                argv_list = exec_argv(read_unit(path))
                self.assertEqual(len(argv_list), 1, f"{path.name} must have one ExecStart=")
                argv = argv_list[0]
                # The job is wrapped in flock; systemd still execs it directly.
                self.assertEqual(argv[0], "/usr/bin/flock", f"{path.name}: expected flock wrapper")
                self.assertIn("-n", argv, f"{path.name}: flock must not block (-n)")
                self.assertTrue(
                    any(argv[i : i + 2] == ["-E", "0"] for i in range(len(argv) - 1)),
                    f"{path.name}: 'lock held' must be exit 0 (-E 0)",
                )
                if path.name == "commodities-kite-login.service":
                    # This unit runs the standalone auto-login script, not a
                    # commodities subcommand.  It is asserted separately below.
                    continue
                cli_argv = commodities_argv(argv)
                self.assertTrue(cli_argv, f"{path.name}: no subcommand after 'commodities'")
                namespace = parse(cli_argv)
                self.assertEqual(
                    namespace.command,
                    cli_argv[0],
                    f"{path.name}: parsed command differs from the written one",
                )

    def test_brief_services_are_explicit_and_live(self) -> None:
        for name, kind in (
            ("commodities-brief-morning.service", "morning"),
            ("commodities-brief-evening.service", "evening"),
        ):
            with self.subTest(unit=name):
                argv = commodities_argv(exec_argv(read_unit(UNIT_DIR / name))[0])
                namespace = parse(argv)
                self.assertEqual(namespace.command, "brief")
                self.assertEqual(namespace.kind, kind)
                self.assertIn("--live", argv, "scheduled briefs must send, not dry-run")
                self.assertTrue(getattr(namespace, "live", False))
                self.assertFalse(getattr(namespace, "dry_run", False))

    def test_heartbeat_service_is_live_and_problems_only(self) -> None:
        argv = commodities_argv(exec_argv(read_unit(UNIT_DIR / "commodities-heartbeat.service"))[0])
        namespace = parse(argv)
        self.assertEqual(namespace.command, "heartbeat")
        self.assertIn("--live", argv, "scheduled heartbeat must send")
        self.assertFalse(getattr(namespace, "dry_run", False))
        # Default is problems-only; a quiet day should stay quiet.
        self.assertNotIn("--always", argv)
        self.assertFalse(namespace.always)

    def test_cycle_service_relies_on_its_live_default(self) -> None:
        argv = commodities_argv(exec_argv(read_unit(UNIT_DIR / "commodities-cycle.service"))[0])
        namespace = parse(argv)
        self.assertEqual(namespace.command, "cycle")
        # cycle is live unless --dry-run is given: no flag is needed, and adding
        # --live would just be noise that hides the default.
        self.assertNotIn("--live", argv)
        self.assertNotIn("--dry-run", argv)
        self.assertFalse(getattr(namespace, "dry_run", False))

    def test_doctor_service_needs_no_mode_flag(self) -> None:
        argv = commodities_argv(exec_argv(read_unit(UNIT_DIR / "commodities-doctor.service"))[0])
        namespace = parse(argv)
        self.assertEqual(namespace.command, "doctor")
        self.assertEqual(argv, ["doctor"])
        self.assertNotIn("--live", argv)

    def test_backup_service_uses_the_configured_database(self) -> None:
        argv = commodities_argv(exec_argv(read_unit(UNIT_DIR / "commodities-backup.service"))[0])
        namespace = parse(argv)
        self.assertEqual(namespace.command, "backup")
        # No --db: the CLI resolves config.paths.db (or $COMMODITIES_DB), which is
        # the same database the other units use. --keep defaults to 14.
        self.assertNotIn("--db", argv)
        self.assertNotIn("--backup-dir", argv)
        self.assertNotIn("--dry-run", argv)
        self.assertEqual(namespace.keep, 14)

    def test_kite_login_service_runs_the_auto_login_script(self) -> None:
        argv = exec_argv(read_unit(UNIT_DIR / "commodities-kite-login.service"))[0]
        self.assertTrue(
            any(part.endswith("scripts/auto_zerodha_login.py") for part in argv),
            f"kite-login must run the auto script, got: {argv}",
        )
        self.assertIn("--env", argv)
        self.assertTrue(any("commodities-news/env" in part for part in argv))
        self.assertNotIn("--open-browser", argv)
        self.assertEqual(argv[0], "/usr/bin/flock")
        self.assertIn("-n", argv)
        self.assertTrue(any(argv[i : i + 2] == ["-E", "0"] for i in range(len(argv) - 1)))

    def test_no_service_uses_the_legacy_positional_brief(self) -> None:
        for path in sorted(UNIT_DIR.glob("*.service")):
            with self.subTest(unit=path.name):
                argv = exec_argv(read_unit(path))[0]
                if "commodities" not in argv:
                    continue
                cli_argv = commodities_argv(argv)
                if not cli_argv or cli_argv[0] != "brief":
                    continue
                self.assertIn("--kind", argv, f"{path.name}: brief needs --kind")
                self.assertTrue(parse_rejects(["brief", "morning"]))
                self.assertTrue(parse_rejects(["brief", "evening"]))

    def test_no_service_uses_open_browser(self) -> None:
        self.assertTrue(parse_rejects(["kite-login", "--open-browser"]))
        for path in sorted(UNIT_DIR.glob("*.service")):
            with self.subTest(unit=path.name):
                for line in active_lines(path):
                    self.assertNotIn("--open-browser", line)


class TimerTests(unittest.TestCase):
    def test_every_timer_has_a_trigger_and_persistent_catch_up(self) -> None:
        timers = sorted(UNIT_DIR.glob("*.timer"))
        self.assertTrue(timers, "no .timer files found in deploy/systemd")
        for path in timers:
            with self.subTest(timer=path.name):
                records = read_unit(path)
                has_calendar = bool(records.get("Timer.OnCalendar"))
                has_monotonic = bool(records.get("Timer.OnUnitActiveSec"))
                self.assertTrue(
                    has_calendar or has_monotonic,
                    f"{path.name}: needs OnCalendar= or OnUnitActiveSec=",
                )
                self.assertEqual(
                    unit_value(records, "Timer.Persistent").lower(),
                    "true",
                    f"{path.name}: Persistent=true so a missed run is caught up",
                )
                self.assertTrue(records.get("Timer.AccuracySec"), f"{path.name}: set AccuracySec=")
                self.assertTrue(records.get("Timer.Unit"), f"{path.name}: set Unit=")
                self.assertTrue(records.get("Install.WantedBy"), f"{path.name}: set WantedBy=")

    def test_wall_clock_timers_fire_at_the_documented_ist_times(self) -> None:
        installed = {path.name for path in UNIT_DIR.glob("*.timer")}
        self.assertEqual(set(EXPECTED_CALENDARS), installed - set(EXPECTED_PERIODS))
        for name, expected in EXPECTED_CALENDARS.items():
            with self.subTest(timer=name):
                records = read_unit(UNIT_DIR / name)
                self.assertEqual(unit_value(records, "Timer.OnCalendar"), expected)

    def test_periodic_timers_use_the_documented_cadence(self) -> None:
        installed = {path.name for path in UNIT_DIR.glob("*.timer")}
        self.assertEqual(set(EXPECTED_PERIODS), installed - set(EXPECTED_CALENDARS))
        for name, period in EXPECTED_PERIODS.items():
            with self.subTest(timer=name):
                records = read_unit(UNIT_DIR / name)
                self.assertEqual(unit_value(records, "Timer.OnUnitActiveSec"), period)
                self.assertFalse(records.get("Timer.OnCalendar"), f"{name} must be monotonic")
                self.assertTrue(records.get("Timer.OnBootSec"), f"{name}: set OnBootSec=")

    def test_cycle_timer_runs_every_thirty_minutes_from_boot(self) -> None:
        records = read_unit(UNIT_DIR / "commodities-cycle.timer")
        self.assertEqual(unit_value(records, "Timer.OnBootSec"), "3min")
        self.assertEqual(unit_value(records, "Timer.OnUnitActiveSec"), "30min")
        self.assertFalse(records.get("Timer.OnCalendar"), "cycle must not pin itself to :00/:30")

    def test_release_timers_are_present(self) -> None:
        pollers = read_unit(UNIT_DIR / "commodities-pollers.timer")
        cftc = read_unit(UNIT_DIR / "commodities-pollers-cftc.timer")
        event = read_unit(UNIT_DIR / "commodities-event.timer")
        self.assertEqual(unit_value(pollers, "Timer.Unit"), "commodities-pollers.service")
        self.assertEqual(unit_value(cftc, "Timer.Unit"), "commodities-pollers-cftc.service")
        self.assertEqual(unit_value(event, "Timer.Unit"), "commodities-event.service")
        pollers_argv = commodities_argv(exec_argv(read_unit(UNIT_DIR / "commodities-pollers.service"))[0])
        cftc_argv = commodities_argv(exec_argv(read_unit(UNIT_DIR / "commodities-pollers-cftc.service"))[0])
        event_argv = commodities_argv(exec_argv(read_unit(UNIT_DIR / "commodities-event.service"))[0])
        self.assertEqual(pollers_argv, ["pollers", "--due", "--only", "eia", "--live"])
        self.assertEqual(cftc_argv, ["pollers", "--due", "--only", "cftc", "--live"])
        self.assertEqual(event_argv, ["cycle", "--event-only", "--live"])

    def test_eia_and_cftc_keep_their_configured_cadence(self) -> None:
        # AUDIT P1-6 residual: one shared 2-minute runner made CFTC attempt
        # every 2 minutes.  Each source now has its own timer, and no service
        # runs all due sources at a shorter period than the slowest one.
        eia_timer = read_unit(UNIT_DIR / "commodities-pollers.timer")
        cftc_timer = read_unit(UNIT_DIR / "commodities-pollers-cftc.timer")
        self.assertEqual(unit_value(eia_timer, "Timer.OnUnitActiveSec"), "2min")
        self.assertEqual(unit_value(cftc_timer, "Timer.OnUnitActiveSec"), "10min")
        eia = commodities_argv(exec_argv(read_unit(UNIT_DIR / "commodities-pollers.service"))[0])
        cftc = commodities_argv(exec_argv(read_unit(UNIT_DIR / "commodities-pollers-cftc.service"))[0])
        self.assertIn("eia", eia)
        self.assertIn("cftc", cftc)
        # No unit may use an unrestricted --due: that would poll every source
        # at the unit's timer period, whatever its configured cadence.
        for path in sorted(UNIT_DIR.glob("*.service")):
            with self.subTest(unit=path.name):
                raw = exec_argv(read_unit(path))[0]
                if "commodities" not in raw:
                    continue
                argv = commodities_argv(raw)
                if argv and argv[0] == "pollers":
                    self.assertIn("--only", argv, f"{path.name}: pollers must be source-scoped")
                    self.assertFalse(parse_rejects(argv), f"{path.name}: unparseable pollers argv")

    def test_each_timer_points_at_an_installed_service(self) -> None:
        for path in sorted(UNIT_DIR.glob("*.timer")):
            with self.subTest(timer=path.name):
                unit = unit_value(read_unit(path), "Timer.Unit")
                self.assertTrue((UNIT_DIR / unit).is_file(), f"{path.name} -> missing {unit}")


class CronExampleTests(unittest.TestCase):
    """The documented cron alternative must not drift from the units."""

    def _cron_jobs(self) -> list[tuple[str, list[str]]]:
        pattern = re.compile(r"-m commodities (?P<args>[^>]*?)(?:\s*>>|$)")
        jobs: list[tuple[str, list[str]]] = []
        for line in CRON_EXAMPLE.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            schedule = line.split()[0]
            for match in pattern.finditer(line):
                jobs.append((schedule, match.group("args").split()))
        return jobs

    def _cron_cli_argvs(self) -> list[list[str]]:
        return [argv for _schedule, argv in self._cron_jobs()]

    def test_cron_commands_parse_with_the_real_cli(self) -> None:
        argvs = self._cron_cli_argvs()
        # Nine commodities jobs; the 08:40 Kite job runs the standalone auto
        # login script and is asserted separately.
        self.assertEqual(len(argvs), 9, f"expected 9 scheduled jobs, found {argvs}")
        for argv in argvs:
            with self.subTest(argv=argv):
                self.assertIsNotNone(parse(argv).command)

    def test_cron_kite_login_uses_the_auto_script(self) -> None:
        text = CRON_EXAMPLE.read_text(encoding="utf-8")
        self.assertIn("scripts/auto_zerodha_login.py", text)
        self.assertNotIn("commodities kite-login", text)

    def test_cron_release_jobs_use_the_new_subcommands(self) -> None:
        jobs = self._cron_jobs()
        pollers = [(schedule, argv) for schedule, argv in jobs if argv[0] == "pollers"]
        events = [argv for _schedule, argv in jobs if argv[0] == "cycle"]
        self.assertEqual(len(pollers), 2)
        by_source = {argv[argv.index("--only") + 1]: (schedule, argv) for schedule, argv in pollers}
        self.assertEqual(set(by_source), {"eia", "cftc"})
        self.assertEqual(by_source["eia"][0], "*/2")
        self.assertEqual(by_source["cftc"][0], "*/10")
        for source in ("eia", "cftc"):
            self.assertEqual(
                by_source[source][1],
                ["pollers", "--due", "--only", source, "--live"],
            )
        self.assertEqual(len(events), 2)
        self.assertTrue(any("--event-only" in argv and "--live" in argv for argv in events))

    def test_cron_briefs_and_heartbeat_pass_live(self) -> None:
        argvs = self._cron_cli_argvs()
        briefs = [argv for argv in argvs if argv[0] == "brief"]
        heartbeats = [argv for argv in argvs if argv[0] == "heartbeat"]
        self.assertEqual(len(briefs), 2)
        self.assertEqual(len(heartbeats), 1)
        for argv in briefs + heartbeats:
            self.assertIn("--live", argv)
        self.assertNotIn("--always", heartbeats[0])
        self.assertEqual(
            sorted(argv[argv.index("--kind") + 1] for argv in briefs),
            ["evening", "morning"],
        )

    def test_cron_does_not_use_removed_positional_brief_or_open_browser(self) -> None:
        for line in active_lines(CRON_EXAMPLE):
            self.assertNotIn("--open-browser", line)
            self.assertNotRegex(line, r"commodities brief (?:morning|evening)\b")


if __name__ == "__main__":
    unittest.main()
