"""Phone-first HTML layout, escaping, MIME and preview tests.

No test opens a network socket.  The fixture-driven CLI test uses the null
mailer and a temporary directory.
"""

from __future__ import annotations

import email
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from email import policy as email_policy
from pathlib import Path

import _support as support

from commodities.mail.html import (
    render_alert_html,
    render_brief_html,
    render_health_html,
)
from commodities.mail.mailer import NullMailer
from commodities.mail.render import render_alert, render_brief, render_health
from commodities.mail.templates import (
    FOOTER,
    NO_DRIVER_LINE,
    TIMES_NOTE,
    VERIFIED_WITHHELD_LINE,
    AlertInput,
    BriefInput,
    DataPoint,
    DriverBullet,
    EventRow,
    HealthInput,
    MoveRow,
    SourceRef,
)
from commodities.models import EmailMessage, Trigger
from commodities.pollers.fred import FRED_NOTICE

UTC = timezone.utc
TO = ("reader@example.com",)
SENDER = "sender@example.com"


def dt(day: int = 17, hour: int = 15, minute: int = 52) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def trigger() -> Trigger:
    return Trigger(
        instrument="gold",
        kind="price",
        window_start_utc=dt(17, 15, 35),
        window_end_utc=dt(17, 16, 5),
        return_pct=-1.4,
        threshold_used=0.6,
        status="alerted",
    )


def reuters() -> SourceRef:
    return SourceRef(
        "H1",
        "Reuters",
        published_utc=dt(17, 15, 52),
        seen_utc=dt(17, 16, 1),
    )


def fed() -> SourceRef:
    return SourceRef("E1", "FOMC statement", time_utc=dt(17, 15, 30), kind="event")


def moves() -> tuple[MoveRow, ...]:
    return (
        MoveRow("silver", "Silver", -2.1, 30),
        MoveRow("copper", "Copper", -0.4, 30),
        MoveRow("crude", "Crude", 0.0, 30),
    )


def alert(**overrides) -> AlertInput:
    values = dict(
        trigger=trigger(),
        recipients=TO,
        sender=SENDER,
        moves=moves(),
        bullets=(
            DriverBullet(
                "The dollar rose after the Fed statement, pressuring gold.",
                (reuters(),),
                timing="before",
            ),
            DriverBullet("The Fed held rates and flagged slower cuts.", (fed(),)),
        ),
        background=(
            DataPoint(
                "COMEX gold registered stocks",
                20.4,
                dt(16, 13, 0),
                "million oz",
                "CME",
                change=-0.3,
            ),
            DataPoint(
                "Speculator positioning",
                "net long 214,000 contracts",
                dt(10, 13, 0),
                "",
                "CFTC",
                change=-3000,
            ),
        ),
        unknowns=(
            "Whether ETF flows turned negative before the move.",
            "Whether the dollar move was only a positioning squeeze.",
        ),
        headlines=("Gold steadies after two-day slide",),
        driver_label="Fed statement",
        analysis_id=42,
    )
    values.update(overrides)
    return AlertInput(**values)


def brief(**overrides) -> BriefInput:
    values = dict(
        kind="morning",
        now_utc=dt(17, 3, 0),
        period_start_utc=dt(16, 3, 0),
        moves=(
            MoveRow("gold", "Gold", -0.9, 630),
            MoveRow("silver", "Silver", 1.2, 630),
            MoveRow("copper", "Copper", -0.4, 630),
            MoveRow("crude", "Crude", 1.5, 630),
        ),
        recipients=TO,
        sender=SENDER,
        drivers=(
            DriverBullet(
                "Gold slipped as the dollar held firm before the US session.",
                (reuters(),),
                timing="before",
            ),
        ),
        events=(EventRow("FOMC statement", dt(18, 1, 0), "E1", "scheduled"),),
        data=(DataPoint("CFTC gold net long", 214000, dt(10, 13, 0), "contracts", "CFTC"),),
    )
    values.update(overrides)
    return BriefInput(**values)


def health(**overrides) -> HealthInput:
    values = dict(
        now_utc=dt(18, 3, 30),
        recipients=TO,
        sender=SENDER,
        stale_feeds=("bbc_business: no new items for 26 hours",),
        prices_stopped=("gold: last tick 08:10 IST",),
        send_failures=("alert to reader@example.com failed 3 times",),
        notes=("Last email: brief '[Brief] Morning 18 Nov'. Spend: $1.20.",),
    )
    values.update(overrides)
    return HealthInput(**values)


class AlertHtmlTests(unittest.TestCase):
    def test_required_phone_hierarchy_and_typography(self) -> None:
        body = render_alert_html(alert())
        self.assertTrue(body.startswith("<!DOCTYPE html>"))
        self.assertIn("COMMODITIES BRIEFING", body)
        self.assertIn("Gold", body)
        self.assertIn("-1.4%", body)
        self.assertIn("30 min to 21:35 IST", body)
        self.assertIn("WHY IT MOVED", body)
        self.assertIn("BACKGROUND", body)
        self.assertIn("NOT KNOWN", body)
        self.assertIn(FOOTER, body)
        self.assertIn("max-width:640px", body)
        self.assertIn("prefers-color-scheme: dark", body)
        self.assertIn("line-height:1.45", body)
        self.assertIn("font-size:16px", body)
        self.assertIn("font-size:24px", body)
        self.assertNotIn("<script", body)
        self.assertNotIn("@import", body)
        self.assertNotIn("http://", body)
        self.assertNotIn("https://", body)

    def test_move_strip_has_four_cells_and_does_not_use_colour_alone(self) -> None:
        payload = alert(
            moves=(
                MoveRow("silver", "Silver", 1.2, 30),
                MoveRow("copper", "Copper", -0.4, 30),
                MoveRow("crude", "Crude", 0.0, 30),
            )
        )
        body = render_alert_html(payload)
        for label in ("Gold", "Silver", "Copper", "Crude"):
            self.assertIn(label, body)
        self.assertIn("-1.4%", body)
        self.assertIn("+1.2%", body)
        self.assertIn("-0.4%", body)
        self.assertIn("flat", body)
        self.assertIn('class="down"', body)
        self.assertIn('class="up"', body)
        self.assertIn('class="flat"', body)

    def test_sources_come_from_refs_and_markers_are_stripped(self) -> None:
        bullet = DriverBullet(
            "The dollar rose [H1] after the Fed statement [E1], pressuring gold.",
            (reuters(), fed()),
        )
        body = render_alert_html(alert(bullets=(bullet,)))
        self.assertNotIn("[H1", body)
        self.assertNotIn("[E1", body)
        self.assertIn("The dollar rose after the Fed statement, pressuring gold.", body)
        self.assertIn("H1 Reuters", body)
        self.assertIn("E1 FOMC statement", body)
        self.assertIn("21:22 IST (15:52 UTC)", body)
        self.assertIn("seen 21:31 IST (16:01 UTC)", body)
        self.assertIn("E1 FOMC statement · 21:00 IST (15:30 UTC)", body)
        self.assertNotIn("published", body)
        self.assertNotIn("2026-11-17T15:52:00Z", body)
        self.assertNotIn("2026-11-17T16:01:00Z", body)
        # The claim sentence is complete before the separate source line.
        claim_index = body.index("pressuring gold.")
        source_index = body.index("H1 Reuters")
        self.assertLess(claim_index, source_index)

    def test_driver_cards_have_no_source_lines(self) -> None:
        body = render_alert_html(alert())
        card = body.split("WHY IT MOVED", 1)[1].split("BACKGROUND", 1)[0]
        self.assertIn("pressuring gold.", card)
        self.assertIn("before the move", card)
        self.assertNotIn("H1 Reuters", card)
        self.assertNotIn("E1 FOMC statement", card)
        self.assertNotIn("21:22 IST", card)

    def test_one_collapsed_sources_block_before_the_footer(self) -> None:
        body = render_alert_html(alert())
        self.assertEqual(body.count("<details>"), 1)
        self.assertEqual(body.count("</details>"), 1)
        self.assertEqual(body.count("Sources &amp; timestamps"), 1)
        self.assertIn("<summary", body)
        self.assertNotIn("display:none;font-size:12px", body)
        sources_index = body.index("Sources &amp; timestamps")
        footer_index = body.index(TIMES_NOTE)
        self.assertLess(sources_index, footer_index)
        block = body[sources_index:footer_index]
        self.assertIn("H1 Reuters · 21:22 IST (15:52 UTC)", block)
        self.assertIn("E1 FOMC statement · 21:00 IST (15:30 UTC)", block)
        self.assertEqual(block.count("H1 Reuters ·"), 1)
        self.assertEqual(block.count("E1 FOMC statement ·"), 1)

    def test_shared_source_is_listed_once(self) -> None:
        bullet = DriverBullet("The dollar rose in the window.", (reuters(),))
        body = render_alert_html(alert(bullets=(bullet, bullet)))
        self.assertEqual(body.count("H1 Reuters ·"), 1)
        self.assertEqual(body.count("<details>"), 1)

    def test_no_source_block_without_citations(self) -> None:
        body = render_alert_html(
            alert(bullets=(), no_clear_driver=True, headlines=("Gold steadied.",))
        )
        self.assertNotIn("<details>", body)
        self.assertNotIn("Sources &amp; timestamps", body)

    def test_source_line_is_compact_and_drops_iso_dates(self) -> None:
        body = render_alert_html(alert())
        self.assertIn(
            "H1 Reuters · 21:22 IST (15:52 UTC) · seen 21:31 IST (16:01 UTC)",
            body,
        )
        self.assertNotIn("2026-11-17T15:52:00Z", body)
        self.assertNotIn("2026-11-17T16:01:00Z", body)
        self.assertNotIn("published 21:22", body)

    def test_source_date_is_shown_only_when_it_differs_from_the_move(self) -> None:
        earlier = SourceRef(
            "H2",
            "Reuters",
            published_utc=dt(16, 23, 50),
            seen_utc=dt(16, 23, 55),
        )
        body = render_alert_html(
            alert(bullets=(DriverBullet("Dollar rose before the move.", (earlier,)),))
        )
        self.assertIn("H2 Reuters · 05:20 IST (16 Nov 23:50 UTC)", body)
        self.assertIn("seen 05:25 IST (16 Nov 23:55 UTC)", body)

    def test_every_dynamic_string_is_escaped(self) -> None:
        payload = alert(
            moves=(
                MoveRow("silver", "Silver <img src=x onerror=alert(1)>", -2.1, 30),
                MoveRow("copper", "Copper", -0.4, 30),
                MoveRow("crude", "Crude", 0.0, 30),
            ),
            bullets=(
                DriverBullet(
                    "Dollar <script>alert('x')</script> rose & gold fell.",
                    (
                        SourceRef(
                            "H1",
                            "Reuters <b>wire</b>",
                            published_utc=dt(17, 15, 52),
                            seen_utc=dt(17, 16, 1),
                        ),
                    ),
                ),
            ),
            unknowns=("<script>alert(1)</script>",),
            headlines=("<b>headline</b>",),
        )
        body = render_alert_html(payload)
        self.assertNotIn("<script", body)
        self.assertNotIn("<img", body)
        self.assertNotIn("<b>", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertIn("&lt;img", body)
        self.assertIn("&amp;", body)

    def test_no_clear_driver_variant_is_honest_and_skeletal(self) -> None:
        payload = alert(
            bullets=(),
            no_clear_driver=True,
            headlines=("Gold steadies after two-day slide", "Dollar index edges higher"),
        )
        body = render_alert_html(payload)
        self.assertIn(NO_DRIVER_LINE, body)
        self.assertIn("HEADLINES SEEN", body)
        self.assertIn("Gold steadies after two-day slide", body)
        self.assertNotIn("BACKGROUND", body)
        self.assertNotIn("NOT KNOWN", body)
        self.assertNotIn("border-left:3px solid #c9a227", body)

    def test_withheld_variant_uses_the_exact_clear_line(self) -> None:
        payload = alert(
            bullets=(),
            driver_withheld=True,
            headlines=("Gold steadies after two-day slide",),
        )
        body = render_alert_html(payload)
        self.assertIn(VERIFIED_WITHHELD_LINE, body)
        self.assertIn("model-authored numbers", body)
        self.assertNotIn(NO_DRIVER_LINE, body)
        self.assertNotIn("border-left:3px solid #c9a227", body)

    def test_timing_chip_is_optional(self) -> None:
        before = render_alert_html(
            alert(
                bullets=(
                    DriverBullet("Dollar rose before the move.", (reuters(),), timing="before"),
                ),
                unknowns=(),
            )
        )
        self.assertIn("before the move", before)
        after = render_alert_html(
            alert(
                bullets=(
                    DriverBullet("Dollar rose after the move.", (reuters(),), timing="after"),
                ),
                unknowns=(),
            )
        )
        self.assertIn("after the move", after)
        unclear = render_alert_html(
            alert(
                bullets=(
                    DriverBullet("Dollar rose in the window.", (reuters(),), timing="unclear"),
                ),
                unknowns=(),
            )
        )
        self.assertNotIn("before the move", unclear)
        self.assertNotIn("after the move", unclear)

    def test_fred_notice_is_fixed_and_conditional(self) -> None:
        with_fred = render_alert_html(alert(fred_notice=True))
        self.assertIn(FOOTER, with_fred)
        self.assertIn(FRED_NOTICE, with_fred)
        without = render_alert_html(alert())
        self.assertIn(FOOTER, without)
        self.assertNotIn(FRED_NOTICE, without)

    def test_background_and_currency_note(self) -> None:
        note = "USD/INR +0.4% over the same window; part of the rupee move may be currency."
        body = render_alert_html(alert(currency_note=note))
        self.assertIn("COMEX gold registered stocks", body)
        self.assertIn("20.4 million oz", body)
        self.assertIn("(-0.3)", body)
        self.assertIn("16 Nov, 18:30 IST (13:00 UTC) · CME", body)
        self.assertNotIn("2026-11-16T13:00:00Z", body)
        self.assertNotIn("16 Nov 2026 18:30 IST", body)
        self.assertIn("USD/INR", body)
        self.assertIn(note, body)
        self.assertIn(TIMES_NOTE, body)


class BriefHtmlTests(unittest.TestCase):
    def test_required_brief_sections(self) -> None:
        body = render_brief_html(brief())
        self.assertIn("[Brief] Morning 17 Nov", body)
        self.assertIn(
            "Period 16 Nov 2026 08:30 IST to 17 Nov 2026 08:30 IST", body
        )
        for label in ("Gold", "Silver", "Copper", "Crude"):
            self.assertIn(label, body)
        for value in ("-0.9%", "+1.2%", "-0.4%", "+1.5%"):
            self.assertIn(value, body)
        self.assertIn("IST window", body)
        self.assertIn("08:30 IST", body)
        self.assertIn("DRIVERS", body)
        self.assertIn("EVENTS NEXT 24H", body)
        self.assertIn("SUPPLY &amp; POSITIONING", body)
        self.assertIn("FOMC statement", body)
        self.assertIn("CFTC gold net long", body)
        self.assertIn(FOOTER, body)

    def test_brief_has_one_sources_block_and_clean_driver_cards(self) -> None:
        body = render_brief_html(brief())
        card = body.split('DRIVERS</h2>', 1)[1].split("EVENTS NEXT 24H", 1)[0]
        self.assertIn("Gold slipped as the dollar held firm", card)
        self.assertNotIn("H1 Reuters", card)
        self.assertEqual(body.count("<details>"), 1)
        self.assertEqual(body.count("Sources &amp; timestamps"), 1)
        sources = body.split("Sources &amp; timestamps", 1)[1].split("</details>", 1)[0]
        self.assertIn("H1 Reuters · 21:22 IST (15:52 UTC)", sources)
        self.assertLess(body.index("Sources &amp; timestamps"), body.index(TIMES_NOTE))

    def test_brief_fred_notice_and_quiet_lines(self) -> None:
        body = render_brief_html(brief(fred_notice=True))
        self.assertIn(FRED_NOTICE, body)
        quiet = render_brief_html(brief(drivers=(), events=(), data=()))
        self.assertIn("No verified driver since the last brief.", quiet)
        self.assertIn("Nothing scheduled in the next 24 hours.", quiet)
        self.assertIn("No new supply or positioning data.", quiet)


class HealthHtmlTests(unittest.TestCase):
    def test_problems_come_first_then_notes(self) -> None:
        body = render_health_html(health())
        self.assertIn("HEALTH CHECK", body)
        self.assertIn("problems need attention", body)
        self.assertIn("STALE FEEDS", body)
        self.assertIn("PRICES STOPPED", body)
        self.assertIn("SEND FAILURES", body)
        self.assertIn("NOTES", body)
        self.assertLess(body.index("STALE FEEDS"), body.index("NOTES"))
        self.assertLess(body.index("PRICES STOPPED"), body.index("NOTES"))
        self.assertLess(body.index("SEND FAILURES"), body.index("NOTES"))
        self.assertIn(FOOTER, body)

    def test_all_clear_status(self) -> None:
        body = render_health_html(
            health(stale_feeds=(), prices_stopped=(), send_failures=(), notes=())
        )
        self.assertIn("OK", body)
        self.assertIn("No problems detected.", body)

    def test_health_has_no_sources_block(self) -> None:
        body = render_health_html(health())
        self.assertNotIn("<details>", body)
        self.assertNotIn("Sources &amp; timestamps", body)
        self.assertIn(FOOTER, body)


class MimeAndPreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_multipart_alternative_has_plain_and_html_parts(self) -> None:
        message = render_alert(alert())
        message.sent_utc = dt(17, 16, 5)
        result = NullMailer(self.tmp / "outbox", sender=SENDER).send(message)
        self.assertIsNotNone(result.path)
        assert result.path is not None
        parsed = email.message_from_bytes(result.path.read_bytes(), policy=email_policy.default)
        self.assertTrue(parsed.is_multipart())
        self.assertEqual(parsed.get_content_type(), "multipart/alternative")
        parts = parsed.get_payload()
        self.assertEqual([part.get_content_type() for part in parts], ["text/plain", "text/html"])
        self.assertEqual(parts[0].get_content().replace("\r\n", "\n"), message.body)
        self.assertEqual(parts[1].get_content().replace("\r\n", "\n"), message.html_body)

    def test_message_without_html_stays_single_part(self) -> None:
        message = EmailMessage(
            kind="health",
            subject="[Health]",
            body="HEALTH CHECK\n- OK\n",
            recipients=TO,
            sender=SENDER,
        )
        message.sent_utc = dt(17, 16, 5)
        result = NullMailer(self.tmp / "outbox", sender=SENDER).send(message)
        assert result.path is not None
        parsed = email.message_from_bytes(result.path.read_bytes(), policy=email_policy.default)
        self.assertFalse(parsed.is_multipart())
        self.assertEqual(parsed.get_content_type(), "text/plain")

    def test_preview_writes_eml_and_standalone_html(self) -> None:
        html_path = self.tmp / "preview" / "alert.html"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "commodities.mail",
                "--preview",
                "alert",
                "--fixture",
                "--outbox",
                str(self.tmp / "outbox"),
                "--html-out",
                str(html_path),
                "--now",
                "2026-11-17T16:05:00Z",
            ],
            cwd=str(support.ROOT),
            env=support.clean_env(),
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(html_path.is_file())
        html_body = html_path.read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE html>", html_body)
        self.assertIn("COMMODITIES BRIEFING", html_body)
        self.assertIn("WHY IT MOVED", html_body)
        eml = next((self.tmp / "outbox").glob("*.eml"))
        parsed = email.message_from_bytes(eml.read_bytes(), policy=email_policy.default)
        self.assertEqual(parsed.get_content_type(), "multipart/alternative")
        self.assertIn(str(html_path), result.stderr)

    def test_rendered_messages_populate_html_body(self) -> None:
        self.assertTrue(render_alert(alert()).html_body)
        self.assertTrue(render_brief(brief()).html_body)
        self.assertTrue(render_health(health()).html_body)


class PlainTextFallbackTests(unittest.TestCase):
    def test_sources_are_one_section_at_the_end(self) -> None:
        body = render_alert(alert()).body
        self.assertNotIn(" [H1:", body)
        self.assertNotIn(" [E1:", body)
        lines = body.splitlines()
        claim_index = next(
            index
            for index, line in enumerate(lines)
            if "The dollar rose after the Fed statement" in line
        )
        self.assertNotIn("H1", lines[claim_index])
        self.assertFalse(lines[claim_index + 1].startswith("   H1:"))
        self.assertEqual(lines[claim_index + 1], "2. The Fed held rates and flagged slower cuts.")
        self.assertEqual(body.count("\nSOURCES\n"), 1)
        self.assertIn("\n\nLIKELY DRIVER\n", body)
        self.assertIn("\n\nBACKGROUND DATA\n", body)
        self.assertIn("\n\nNOT KNOWN\n", body)
        self.assertGreater(body.index("SOURCES"), body.index("NOT KNOWN"))
        self.assertLess(body.index("SOURCES"), body.index(TIMES_NOTE))
        sources = body.split("SOURCES", 1)[1].split("\n\n", 1)[0]
        self.assertIn("H1 Reuters · 21:22 IST (15:52 UTC)", sources)
        self.assertIn("E1 FOMC statement · 21:00 IST (15:30 UTC)", sources)

    def test_plain_text_source_lines_appear_once(self) -> None:
        bullet = DriverBullet("The dollar rose in the window.", (reuters(),))
        body = render_alert(alert(bullets=(bullet, bullet))).body
        self.assertEqual(body.count("H1 Reuters ·"), 1)

    def test_plain_text_stays_within_phone_width(self) -> None:
        body = render_alert(alert()).body
        for line in body.splitlines():
            if line == FOOTER:
                continue
            self.assertLessEqual(len(line), 78, line)

    def test_brief_sources_are_one_section(self) -> None:
        body = render_brief(brief()).body
        self.assertNotIn(" [H1:", body)
        self.assertIn("\n1. Gold slipped", body)
        drivers = body.split("DRIVERS SINCE LAST BRIEF", 1)[1].split("\n\n", 1)[0]
        self.assertNotIn("H1", drivers)
        self.assertEqual(body.count("\nSOURCES\n"), 1)
        sources = body.split("SOURCES", 1)[1].split("\n\n", 1)[0]
        self.assertIn("H1 Reuters · 21:22 IST (15:52 UTC)", sources)
        self.assertIn(FOOTER, body)


if __name__ == "__main__":
    unittest.main()
