"""Runner, scheduler, idempotency and block-classification tests (offline)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import _support as support

from commodities.config import load_config
from commodities.db import init_db
from commodities.pollers.base import SchemaChanged
from commodities.pollers.cftc import run_cftc
from commodities.pollers.cme import run_cme
from commodities.pollers.eia import run_eia
from commodities.pollers.fred import run_fred_calendar
from commodities.pollers.http import HttpClient, HttpRequest, HttpResponse
from commodities.pollers.lme import run_lme
from commodities.pollers.runner import (
    POLLER_DEFINITIONS,
    effective_schedule,
    poller_infos,
    run_due_pollers,
)

FIXTURES = support.ROOT / "fixtures" / "pollers"
NOW = datetime(2026, 11, 18, 15, 30, tzinfo=timezone.utc)


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class FakeHttp:
    """Substring-routed fake transport.  No socket is ever opened."""

    def __init__(self, routes, *, now: datetime = NOW):
        self.routes = dict(routes)
        self.now = now
        self.calls: list[str] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.calls.append(request.url)
        for marker, value in self.routes.items():
            if marker not in request.url:
                continue
            if callable(value):
                return value(request.url)
            if isinstance(value, HttpResponse):
                return value
            return HttpResponse(url=request.url, status=200, body=value, fetched_at=self.now)
        raise AssertionError(f"unexpected URL in fake transport: {request.url}")


def http_client(routes, *, now: datetime = NOW, max_retries: int = 2) -> HttpClient:
    return HttpClient(
        transport=FakeHttp(routes, now=now),
        clock=lambda: now,
        sleep=lambda _: None,
        max_retries=max_retries,
        min_host_interval_seconds=0,
    )


def ok(url: str, body: bytes, *, now: datetime = NOW) -> HttpResponse:
    return HttpResponse(url=url, status=200, body=body, fetched_at=now)


def status(url: str, code: int, body: bytes = b"error", *, now: datetime = NOW) -> HttpResponse:
    return HttpResponse(url=url, status=code, body=body, fetched_at=now)


def fred_routes() -> dict[str, object]:
    bundle = json.loads(fixture("fred_release_dates_bundle_2026-11-18.json"))

    def route(url: str) -> HttpResponse:
        release_id = parse_qs(urlsplit(url).query)["release_id"][0]
        return ok(url, json.dumps(bundle[release_id]).encode())

    return {"api.stlouisfed.org": route}


def poller(
    name: str,
    source: str,
    schedule: str,
    *,
    enabled: bool = True,
    api_key_env: str = "",
    series: list[str] | None = None,
) -> dict[str, object]:
    return {
        "name": name,
        "source": source,
        "schedule": schedule,
        "enabled": enabled,
        "series": series or [],
        "api_key_env": api_key_env,
        "notes": "",
    }


def make_config(tmp_path: Path, pollers: list[dict[str, object]]):
    data = support.config_dict(pollers=pollers)
    path = support.write_config(tmp_path, data)
    return load_config(path, load_env=False)


class PollerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = init_db(self.tmp / "polls.db")
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.conn.close)

    def observations(self, *, source: str | None = None):
        if source is None:
            rows = self.conn.execute("SELECT * FROM observations ORDER BY id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM observations WHERE source = ? ORDER BY id", (source,)
            ).fetchall()
        return list(rows)

    def events(self, *, kind: str | None = None):
        if kind is None:
            rows = self.conn.execute("SELECT * FROM events ORDER BY id").fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM events WHERE kind = ? ORDER BY id", (kind,)).fetchall()
        return list(rows)


class EiaRunTests(PollerTestCase):
    def test_writes_observations_and_is_idempotent(self):
        http = http_client({"api.eia.gov": fixture("eia_wstk_WCESTUS1_2026-11-06.json")})
        first = run_eia(self.conn, now=NOW, api_key="test", http=http)
        second = run_eia(self.conn, now=NOW, api_key="test", http=http)
        self.assertEqual(first.status, "ok")
        self.assertEqual(first.observations_written, 3)
        self.assertEqual(second.observations_written, 0)
        self.assertEqual(len(self.observations(source="eia")), 3)
        latest = max(self.observations(source="eia"), key=lambda row: row["as_of_utc"])
        self.assertEqual(latest["value"], 414417.0)
        self.assertEqual(latest["as_of_utc"], "2026-11-06T00:00:00Z")
        self.assertEqual(latest["published_utc"], "2026-11-18T15:30:00Z")
        self.assertEqual(latest["first_seen_utc"], "2026-11-18T15:30:00Z")

    def test_revision_becomes_new_row(self):
        body = json.loads(fixture("eia_wstk_WCESTUS1_2026-11-06.json"))
        body["response"]["data"][0]["value"] = "414999"
        http = http_client({"api.eia.gov": fixture("eia_wstk_WCESTUS1_2026-11-06.json")})
        self.assertEqual(run_eia(self.conn, now=NOW, api_key="test", http=http).observations_written, 3)
        revised = http_client({"api.eia.gov": json.dumps(body).encode()})
        result = run_eia(self.conn, now=NOW, api_key="test", http=revised)
        self.assertEqual(result.observations_written, 1)
        self.assertEqual(len(self.observations(source="eia")), 4)
        self.assertEqual(
            len([row for row in self.observations(source="eia") if row["as_of_utc"] == "2026-11-06T00:00:00Z"]),
            2,
        )

    def test_dry_run_writes_nothing(self):
        http = http_client({"api.eia.gov": fixture("eia_wstk_WCESTUS1_2026-11-06.json")})
        result = run_eia(self.conn, now=NOW, api_key="test", http=http, dry_run=True)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.observations_written, 0)
        self.assertIn("dry-run", result.detail)
        self.assertEqual(len(self.observations()), 0)

    def test_fixture_mode_needs_no_key_and_writes(self):
        result = run_eia(self.conn, now=NOW, fixture=FIXTURES / "eia_wstk_WCESTUS1_2026-11-06.json")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.observations_written, 3)
        self.assertEqual(len(self.observations()), 3)

    def test_accepts_a_bare_transport_callable(self):
        transport = FakeHttp({"api.eia.gov": fixture("eia_wstk_WCESTUS1_2026-11-06.json")})
        result = run_eia(self.conn, now=NOW, api_key="test", http=transport)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.observations_written, 3)

    def test_missing_key_is_skipped_without_http(self):
        http = http_client({})
        with mock.patch.dict(os.environ, {"EIA_API_KEY": ""}):
            result = run_eia(self.conn, now=NOW, http=http)
        self.assertEqual(result.status, "skipped")
        self.assertIn("EIA_API_KEY", result.detail)
        self.assertEqual(len(http._transport.calls), 0)  # type: ignore[attr-defined]

    def test_malformed_payload_fails_and_writes_nothing(self):
        http = http_client({"api.eia.gov": fixture("eia_malformed_missing_units.json")})
        with self.assertRaises(Exception):
            run_eia(self.conn, now=NOW, api_key="test", http=http)
        self.assertEqual(len(self.observations()), 0)


class CftcRunTests(PollerTestCase):
    def test_writes_eight_rows_and_dedupes(self):
        http = http_client({"publicreporting.cftc.gov": fixture("cftc_cot_2026-11-10.json")})
        first = run_cftc(self.conn, now=NOW, http=http)
        second = run_cftc(self.conn, now=NOW, http=http)
        self.assertEqual(first.observations_written, 8)
        self.assertEqual(second.observations_written, 0)
        self.assertEqual(len(self.observations(source="cftc")), 8)
        self.assertEqual(len(self.events()), 0)


class FredRunTests(PollerTestCase):
    def test_writes_events_not_observations(self):
        http = http_client(fred_routes())
        first = run_fred_calendar(self.conn, now=NOW, api_key="test", http=http)
        second = run_fred_calendar(self.conn, now=NOW, api_key="test", http=http)
        self.assertEqual(first.status, "ok")
        self.assertEqual(first.observations_written, 0)
        self.assertEqual(first.events_written, 8)
        self.assertEqual(second.events_written, 0)
        self.assertEqual(len(self.observations()), 0)
        self.assertEqual(len(self.events(kind="fred_release")), 8)
        names = {row["name"] for row in self.events(kind="fred_release")}
        self.assertIn("Employment Situation", names)
        self.assertIn("FOMC Press Release", names)
        for row in self.events(kind="fred_release"):
            self.assertEqual(row["kind"], "fred_release")
            self.assertTrue(json.loads(row["instruments"]))
        instruments = [json.loads(row["instruments"]) for row in self.events(kind="fred_release")]
        self.assertTrue(any("gold" in items for items in instruments))

    def test_missing_key_is_skipped(self):
        http = http_client({})
        with mock.patch.dict(os.environ, {"FRED_API_KEY": ""}):
            result = run_fred_calendar(self.conn, now=NOW, http=http)
        self.assertEqual(result.status, "skipped")
        self.assertIn("FRED_API_KEY", result.detail)
        self.assertEqual(len(self.events()), 0)

    def test_all_empty_calendars_fail_loudly(self):
        from commodities.pollers.fred import FRED_RELEASES

        bundle = {str(release.release_id): {"release_dates": []} for release in FRED_RELEASES}
        with self.assertRaises(SchemaChanged) as caught:
            run_fred_calendar(self.conn, now=NOW, fixture=json.dumps(bundle).encode())
        self.assertIn("all five release calendars", str(caught.exception))
        self.assertEqual(len(self.events()), 0)


class LmeRunTests(PollerTestCase):
    def test_official_blocked_by_default_writes_nothing(self):
        http = http_client(
            {
                "lme.com": lambda url: status(url, 403, fixture("lme_cloudflare_403.html")),
            }
        )
        result = run_lme(self.conn, now=NOW, http=http)
        self.assertEqual(result.status, "blocked")
        self.assertIn("Cloudflare", result.error)
        self.assertIn("fallback is disabled", result.detail)
        self.assertEqual(len(self.observations()), 0)

    def test_official_200_challenge_is_still_blocked(self):
        http = http_client(
            {
                "lme.com": lambda url: ok(url, fixture("lme_cloudflare_403.html")),
            }
        )
        result = run_lme(self.conn, now=NOW, http=http)
        self.assertEqual(result.status, "blocked")
        self.assertIn("Cloudflare", result.error)
        self.assertEqual(len(self.observations()), 0)

    def test_probationary_fallback_writes_labelled_rows(self):
        http = http_client(
            {
                "lme.com": lambda url: status(url, 403, fixture("lme_cloudflare_403.html")),
                "westmetall.com": lambda url: ok(url, fixture("westmetall_2026-11-16.html")),
            }
        )
        result = run_lme(self.conn, now=NOW, http=http, allow_fallback=True)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.observations_written, 2)
        rows = self.observations()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("westmetall" in row["source"] for row in rows))
        self.assertTrue(all("probationary" in row["source"] for row in rows))
        copper = next(row for row in rows if "copper" in row["series"])
        self.assertEqual(copper["value"], 327475.0)
        self.assertEqual(copper["as_of_utc"], "2026-11-16T00:00:00Z")

    def test_fixture_mode_uses_westmetall_parser(self):
        result = run_lme(self.conn, now=NOW, fixture=FIXTURES / "westmetall_2026-11-16.html")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.observations_written, 2)


class CmeRunTests(PollerTestCase):
    def test_403_is_blocked_and_writes_no_observations(self):
        http = http_client(
            {"cmegroup.com": lambda url: status(url, 403, fixture("cmegroup_403.json"))}
        )
        result = run_cme(self.conn, now=NOW, http=http)
        self.assertEqual(result.status, "blocked")
        self.assertIn("CME anti-scraping", result.error)
        self.assertEqual(len(self.observations()), 0)

    def test_fixture_block_is_recognised(self):
        result = run_cme(self.conn, now=NOW, fixture=FIXTURES / "cmegroup_403.json")
        self.assertEqual(result.status, "blocked")
        self.assertEqual(len(self.observations()), 0)


class DueSchedulerTests(PollerTestCase):
    def config(self, pollers):
        return make_config(self.tmp, pollers)

    def test_runs_due_enabled_pollers_and_skips_disabled(self):
        config = self.config(
            [
                poller("eia_weekly_petroleum", "eia", "Wednesday 10:30 America/New_York", api_key_env="EIA_API_KEY"),
                poller("comex_registered_stocks", "cme", "daily 18:30 America/New_York", enabled=False),
                poller("fred_release_calendar", "fred", "daily 21:00 Asia/Kolkata", api_key_env="FRED_API_KEY"),
            ]
        )
        routes = {"api.eia.gov": fixture("eia_wstk_WCESTUS1_2026-11-06.json")}
        routes.update(fred_routes())
        http = http_client(routes)
        with mock.patch.dict(os.environ, {"EIA_API_KEY": "test", "FRED_API_KEY": "test"}):
            results = run_due_pollers(config, conn=self.conn, now=NOW, http=http)
        by_name = {result.name: result for result in results}
        self.assertEqual(by_name["eia_weekly_petroleum"].status, "ok")
        self.assertEqual(by_name["eia_weekly_petroleum"].observations_written, 3)
        self.assertEqual(by_name["fred_release_calendar"].status, "ok")
        self.assertEqual(by_name["fred_release_calendar"].events_written, 8)
        self.assertEqual(by_name["comex_registered_stocks"].status, "skipped")
        self.assertIn("disabled", by_name["comex_registered_stocks"].detail)
        self.assertIn("blocked", by_name["comex_registered_stocks"].detail)

    def test_only_scopes_the_run_to_one_source(self):
        config = self.config(
            [
                poller("eia_weekly_petroleum", "eia", "Wednesday 10:30 America/New_York", api_key_env="EIA_API_KEY"),
                poller("fred_release_calendar", "fred", "daily 21:00 Asia/Kolkata", api_key_env="FRED_API_KEY"),
            ]
        )
        routes = {"api.eia.gov": fixture("eia_wstk_WCESTUS1_2026-11-06.json")}
        routes.update(fred_routes())
        http = http_client(routes)
        with mock.patch.dict(os.environ, {"EIA_API_KEY": "test", "FRED_API_KEY": "test"}):
            results = run_due_pollers(config, self.conn, now=NOW, http=http, only="eia")
        self.assertEqual([result.name for result in results], ["eia_weekly_petroleum"])
        self.assertEqual(results[0].status, "ok")
        # The FRED source must not have been attempted by this scoped run.
        self.assertEqual(len(self.events(kind="fred_release")), 0)

    def test_one_failure_does_not_stop_others(self):
        config = self.config(
            [
                poller("eia_weekly_petroleum", "eia", "Wednesday 10:30 America/New_York", api_key_env="EIA_API_KEY"),
                poller("fred_release_calendar", "fred", "daily 21:00 Asia/Kolkata", api_key_env="FRED_API_KEY"),
            ]
        )
        routes = {"api.eia.gov": lambda url: status(url, 500, b"server error")}
        routes.update(fred_routes())
        http = http_client(routes)
        with mock.patch.dict(os.environ, {"EIA_API_KEY": "test", "FRED_API_KEY": "test"}):
            results = run_due_pollers(config, self.conn, now=NOW, http=http)
        by_name = {result.name: result for result in results}
        self.assertEqual(by_name["eia_weekly_petroleum"].status, "failed")
        self.assertEqual(by_name["fred_release_calendar"].status, "ok")
        self.assertEqual(len(self.events(kind="fred_release")), 8)

    def test_not_due_skips_without_http(self):
        config = self.config(
            [poller("eia_weekly_petroleum", "eia", "Wednesday 10:30 America/New_York", api_key_env="EIA_API_KEY")]
        )
        http = http_client({})
        with mock.patch.dict(os.environ, {"EIA_API_KEY": "test"}):
            results = run_due_pollers(config, self.conn, now=datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc), http=http)
        self.assertEqual(results[0].status, "skipped")
        self.assertIn("not due", results[0].detail)
        self.assertEqual(len(http._transport.calls), 0)  # type: ignore[attr-defined]

    def test_missing_key_skips_without_http(self):
        config = self.config(
            [poller("eia_weekly_petroleum", "eia", "Wednesday 10:30 America/New_York", api_key_env="EIA_API_KEY")]
        )
        http = http_client({})
        with mock.patch.dict(os.environ, {"EIA_API_KEY": ""}):
            results = run_due_pollers(config, self.conn, now=NOW, http=http)
        self.assertEqual(results[0].status, "skipped")
        self.assertIn("EIA_API_KEY", results[0].detail)
        self.assertEqual(len(http._transport.calls), 0)  # type: ignore[attr-defined]

    def test_unknown_source_fails_without_raising(self):
        config = self.config([poller("mystery_poller", "mystery", "daily 00:00 UTC", enabled=True)])
        results = run_due_pollers(config, self.conn, now=NOW, http=http_client({}))
        self.assertEqual(results[0].status, "failed")
        self.assertIn("unknown source", results[0].error)

    def test_malformed_source_fails_and_writes_nothing(self):
        config = self.config(
            [poller("eia_weekly_petroleum", "eia", "Wednesday 10:30 America/New_York", api_key_env="EIA_API_KEY")]
        )
        http = http_client({"api.eia.gov": fixture("eia_malformed_missing_units.json")})
        with mock.patch.dict(os.environ, {"EIA_API_KEY": "test"}):
            results = run_due_pollers(config, self.conn, now=NOW, http=http)
        self.assertEqual(results[0].status, "failed")
        self.assertEqual(len(self.observations()), 0)

    def test_dry_run_due_writes_nothing(self):
        config = self.config(
            [
                poller("eia_weekly_petroleum", "eia", "Wednesday 10:30 America/New_York", api_key_env="EIA_API_KEY"),
                poller("fred_release_calendar", "fred", "daily 21:00 Asia/Kolkata", api_key_env="FRED_API_KEY"),
            ]
        )
        routes = {"api.eia.gov": fixture("eia_wstk_WCESTUS1_2026-11-06.json")}
        routes.update(fred_routes())
        http = http_client(routes)
        with mock.patch.dict(os.environ, {"EIA_API_KEY": "test", "FRED_API_KEY": "test"}):
            results = run_due_pollers(config, self.conn, now=NOW, dry_run=True, http=http)
        self.assertEqual(len(self.observations()), 0)
        self.assertEqual(len(self.events()), 0)
        self.assertTrue(all(result.status == "ok" for result in results))
        self.assertEqual(sum(result.observations_written for result in results), 0)
        self.assertEqual(sum(result.events_written for result in results), 0)
        # A preview does not consume the real interval.
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM schema_meta WHERE key LIKE 'poller_last:%'"
            ).fetchone()[0],
            0,
        )

    def test_eia_interval_enforces_two_minutes(self):
        config = self.config(
            [poller("eia_weekly_petroleum", "eia", "Wednesday 10:30 America/New_York", api_key_env="EIA_API_KEY")]
        )
        http = http_client({"api.eia.gov": fixture("eia_wstk_WCESTUS1_2026-11-06.json")})
        with mock.patch.dict(os.environ, {"EIA_API_KEY": "test"}):
            first = run_due_pollers(config, self.conn, now=NOW, http=http, only="eia")
            early = run_due_pollers(
                config, self.conn, now=NOW + timedelta(minutes=1), http=http, only="eia"
            )
            second = run_due_pollers(
                config, self.conn, now=NOW + timedelta(minutes=2), http=http, only="eia"
            )
        self.assertEqual(first[0].status, "ok")
        self.assertEqual(first[0].observations_written, 3)
        self.assertEqual(early[0].status, "skipped")
        self.assertIn("minimum interval 2m", early[0].detail)
        self.assertEqual(second[0].status, "ok")
        # The second actual attempt finds no new rows but still counts.
        self.assertEqual(second[0].observations_written, 0)
        self.assertEqual(len(self.observations(source="eia")), 3)
        last = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'poller_last:eia_weekly_petroleum'"
        ).fetchone()[0]
        self.assertEqual(last, "2026-11-18T15:32:00Z")

    def test_cftc_interval_skips_at_two_minutes_and_runs_at_ten(self):
        cftc_now = datetime(2026, 11, 20, 20, 30, tzinfo=timezone.utc)
        config = self.config(
            [poller("cftc_cot", "cftc", "Friday 15:30 America/New_York, every 10 minutes for 90 minutes")]
        )
        http = http_client({"publicreporting.cftc.gov": fixture("cftc_cot_2026-11-10.json")})
        first = run_due_pollers(config, self.conn, now=cftc_now, http=http, only="cftc")
        early = run_due_pollers(
            config, self.conn, now=cftc_now + timedelta(minutes=2), http=http, only="cftc"
        )
        self.assertEqual(first[0].status, "ok")
        self.assertEqual(first[0].observations_written, 8)
        self.assertEqual(early[0].status, "skipped")
        self.assertIn("minimum interval 10m", early[0].detail)
        self.assertEqual(len(http._transport.calls), 1)  # type: ignore[attr-defined]
        later = run_due_pollers(
            config, self.conn, now=cftc_now + timedelta(minutes=10), http=http, only="cftc"
        )
        self.assertEqual(later[0].status, "ok")
        self.assertEqual(later[0].observations_written, 0)
        self.assertEqual(len(http._transport.calls), 2)  # type: ignore[attr-defined]
        last = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'poller_last:cftc_cot'"
        ).fetchone()[0]
        self.assertEqual(last, "2026-11-20T20:40:00Z")

    def test_main_cycle_cannot_over_poll_after_the_dedicated_timer(self):
        cftc_now = datetime(2026, 11, 20, 20, 30, tzinfo=timezone.utc)
        config = self.config(
            [
                poller("eia_weekly_petroleum", "eia", "Wednesday 10:30 America/New_York", api_key_env="EIA_API_KEY"),
                poller("cftc_cot", "cftc", "Friday 15:30 America/New_York, every 10 minutes for 90 minutes"),
            ]
        )
        http = http_client({"publicreporting.cftc.gov": fixture("cftc_cot_2026-11-10.json")})
        dedicated = run_due_pollers(config, self.conn, now=cftc_now, http=http, only="cftc")
        self.assertEqual(dedicated[0].status, "ok")
        calls_after_dedicated = len(http._transport.calls)  # type: ignore[attr-defined]
        # This is the same call the 30-minute cycle makes: no ``only``.
        cycle = run_due_pollers(
            config, self.conn, now=cftc_now + timedelta(minutes=2), http=http
        )
        by_name = {result.name: result for result in cycle}
        self.assertEqual(by_name["cftc_cot"].status, "skipped")
        self.assertIn("minimum interval 10m", by_name["cftc_cot"].detail)
        self.assertEqual(
            len(http._transport.calls),  # type: ignore[attr-defined]
            calls_after_dedicated,
        )

    def test_daily_poller_interval_is_once_per_day(self):
        fred_now = datetime(2026, 11, 18, 0, 35, tzinfo=timezone.utc)  # 06:05 IST
        config = self.config(
            [poller("fred_release_calendar", "fred", "daily 06:00 Asia/Kolkata", api_key_env="FRED_API_KEY")]
        )
        http = http_client(fred_routes())
        with mock.patch.dict(os.environ, {"FRED_API_KEY": "test"}):
            first = run_due_pollers(config, self.conn, now=fred_now, http=http, only="fred")
            same_window = run_due_pollers(
                config, self.conn, now=fred_now + timedelta(minutes=30), http=http, only="fred"
            )
        self.assertEqual(first[0].status, "ok")
        self.assertEqual(first[0].events_written, 8)
        self.assertEqual(same_window[0].status, "skipped")
        self.assertIn("minimum interval 1440m", same_window[0].detail)
        self.assertEqual(len(self.events(kind="fred_release")), 8)


class InfoAndScheduleTests(unittest.TestCase):
    def test_all_five_sources_are_listed_with_block_status(self):
        with tempfile.TemporaryDirectory() as directory:
            config = make_config(Path(directory), [])
            infos = poller_infos(config, env={})
        self.assertEqual({info.source for info in infos}, set(POLLER_DEFINITIONS))
        by_source = {info.source: info for info in infos}
        self.assertIn("Cloudflare", by_source["lme"].status)
        self.assertIn("blocked", by_source["lme"].status)
        self.assertIn("blocked", by_source["cme"].status)
        self.assertIn("not ready", by_source["eia"].status)
        self.assertFalse(by_source["cme"].enabled)

    def test_release_window_sources_ignore_stale_config_text(self):
        with tempfile.TemporaryDirectory() as directory:
            config = make_config(
                Path(directory),
                [poller("eia_weekly_petroleum", "eia", "Wednesday 10:35 America/New_York, every 2 minutes for 45 minutes")],
            )
            poller_config = config.pollers[0]
            schedule, note = effective_schedule(poller_config, POLLER_DEFINITIONS["eia"])
        self.assertEqual(schedule.clock, "10:30")
        self.assertEqual(schedule.duration_minutes, 90)
        self.assertIn("canonical", note)

    def test_non_release_source_honours_config_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            config = make_config(
                Path(directory),
                [poller("fred_release_calendar", "fred", "daily 06:00 Asia/Kolkata")],
            )
            poller_config = config.pollers[0]
            schedule, _note = effective_schedule(poller_config, POLLER_DEFINITIONS["fred"])
        self.assertEqual(schedule.clock, "06:00")
        self.assertEqual(schedule.timezone, "Asia/Kolkata")

    def test_unparseable_config_schedule_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            config = make_config(Path(directory), [poller("lme_stocks", "lme", "sometime in the morning")])
            schedule, note = effective_schedule(config.pollers[0], POLLER_DEFINITIONS["lme"])
        self.assertEqual(schedule.clock, "09:15")
        self.assertIn("not understood", note)


if __name__ == "__main__":
    unittest.main()
