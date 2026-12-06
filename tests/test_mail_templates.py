from __future__ import annotations

import dataclasses
import unittest
from datetime import datetime, timezone

import _support  # noqa: F401

from commodities.mail.render import render, render_alert, render_brief, render_health
from commodities.mail.templates import (
    FOOTER,
    FRED_NOTICE,
    MAX_WIDTH,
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
    TemplateError,
    build_alert_subject,
    format_pct,
    format_window,
    short_driver_label,
)
from commodities.models import Trigger

UTC = timezone.utc
TO = ("recipient@example.com", "second-reader@example.com")
SENDER = "sender@example.com"


def dt(day: int = 17, hour: int = 15, minute: int = 52) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def make_trigger(**overrides) -> Trigger:
    values = dict(
        instrument="gold",
        kind="price",
        window_start_utc=dt(17, 15, 35),
        window_end_utc=dt(17, 16, 5),
        return_pct=-1.4,
        threshold_used=0.6,
        status="alerted",
    )
    values.update(overrides)
    return Trigger(**values)


def reuters() -> SourceRef:
    return SourceRef(
        "H1",
        "Reuters",
        published_utc=dt(17, 15, 52),
        seen_utc=dt(17, 16, 1),
    )


def fed_event() -> SourceRef:
    return SourceRef("E1", "FOMC statement", time_utc=dt(17, 15, 30), kind="event")


def make_moves() -> tuple[MoveRow, ...]:
    return (
        MoveRow("silver", "Silver", -2.1, 30),
        MoveRow("copper", "Copper", -0.4, 30),
        MoveRow("crude", "Crude", 0.0, 30),
    )


def make_alert(**overrides) -> AlertInput:
    values = dict(
        trigger=make_trigger(),
        recipients=TO,
        sender=SENDER,
        moves=make_moves(),
        bullets=(
            DriverBullet("The dollar rose after the Fed statement, pressuring gold.", (reuters(),)),
            DriverBullet("The Fed held rates and flagged slower cuts.", (fed_event(),)),
        ),
        background=(
            DataPoint("COMEX gold registered stocks", 20.4, dt(16, 13, 0), "million oz", "CME"),
            DataPoint("Speculator positioning", "net long 214,000 contracts", dt(10, 13, 0), "", "CFTC"),
        ),
        unknowns=("Whether ETF flows turned negative before the move.",),
        driver_label="Fed statement",
        analysis_id=42,
    )
    values.update(overrides)
    return AlertInput(**values)


def make_brief(**overrides) -> BriefInput:
    values = dict(
        kind="morning",
        now_utc=dt(17, 3, 0),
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
                (
                    SourceRef(
                        "H1",
                        "Reuters",
                        published_utc=dt(17, 1, 0),
                        seen_utc=dt(17, 1, 10),
                    ),
                ),
            ),
        ),
        events=(EventRow("FOMC statement", dt(18, 1, 0), "E1", "scheduled"),),
        data=(DataPoint("CFTC gold net long", 214000, dt(10, 13, 0), "contracts", "CFTC"),),
    )
    values.update(overrides)
    return BriefInput(**values)


def make_health(**overrides) -> HealthInput:
    values = dict(
        now_utc=dt(18, 3, 30),
        recipients=("reader@example.com",),
        sender=SENDER,
        stale_feeds=("bbc_business: no new items for 26 hours",),
        prices_stopped=("gold: last tick 08:10 IST",),
        send_failures=("alert to reader@example.com failed 3 times",),
        notes=("Heartbeat ran at 09:00 IST.",),
    )
    values.update(overrides)
    return HealthInput(**values)


ALERT_BODY = (
    "MOVE\n"
    "- Gold -1.4% (30 min to 21:35 IST).\n"
    "  Silver -2.1%, Copper -0.4%, Crude flat.\n"
    "\n"
    "LIKELY DRIVER\n"
    "1. The dollar rose after the Fed statement, pressuring gold.\n"
    "2. The Fed held rates and flagged slower cuts.\n"
    "\n"
    "BACKGROUND DATA\n"
    "- COMEX gold registered stocks: 20.4 million oz, as of 16 Nov, 18:30 IST\n"
    "  (13:00 UTC), CME.\n"
    "- Speculator positioning: net long 214,000 contracts, as of 10 Nov, 18:30 IST\n"
    "  (13:00 UTC), CFTC.\n"
    "\n"
    "NOT KNOWN\n"
    "- Whether ETF flows turned negative before the move.\n"
    "\n"
    "SOURCES\n"
    "H1 Reuters · 21:22 IST (15:52 UTC) · seen 21:31 IST (16:01 UTC)\n"
    "E1 FOMC statement · 21:00 IST (15:30 UTC)\n"
    "\n"
    f"{TIMES_NOTE}\n"
    f"{FOOTER}\n"
)

BRIEF_BODY = (
    "MORNING BRIEF\n"
    "- As of 17 Nov, 08:30 IST (03:00 UTC)\n"
    "\n"
    "MOVES SINCE LAST BRIEF\n"
    "  Instrument   Move  Window\n"
    "  Gold        -0.9%  10h30m\n"
    "  Silver      +1.2%  10h30m\n"
    "  Copper      -0.4%  10h30m\n"
    "  Crude       +1.5%  10h30m\n"
    "\n"
    "DRIVERS SINCE LAST BRIEF\n"
    "1. Gold slipped as the dollar held firm before the US session.\n"
    "\n"
    "EVENTS NEXT 24 HOURS\n"
    "- FOMC statement: 18 Nov, 06:30 IST (01:00 UTC) (scheduled)\n"
    "\n"
    "SUPPLY AND POSITIONING\n"
    "- CFTC gold net long: 214,000 contracts, as of 10 Nov, 18:30 IST (13:00 UTC),\n"
    "  CFTC.\n"
    "\n"
    "SOURCES\n"
    "H1 Reuters · 06:30 IST (01:00 UTC) · seen 06:40 IST (01:10 UTC)\n"
    "\n"
    f"{TIMES_NOTE}\n"
    f"{FOOTER}\n"
)

HEALTH_BODY = (
    "HEALTH CHECK\n"
    "- Checked 18 Nov, 09:00 IST (03:30 UTC)\n"
    "\n"
    "STALE FEEDS\n"
    "- bbc_business: no new items for 26 hours\n"
    "\n"
    "PRICES STOPPED\n"
    "- gold: last tick 08:10 IST\n"
    "\n"
    "SEND FAILURES\n"
    "- alert to reader@example.com failed 3 times\n"
    "\n"
    "NOTES\n"
    "- Heartbeat ran at 09:00 IST.\n"
    "\n"
    f"{TIMES_NOTE}\n"
    f"{FOOTER}\n"
)


class AlertTemplateTests(unittest.TestCase):
    def test_alert_golden(self) -> None:
        message = render_alert(make_alert())
        self.assertEqual(message.kind, "alert")
        self.assertEqual(message.subject, "[Commodities] Gold -1.4% in 30 min | driver: Fed statement")
        self.assertEqual(message.body, ALERT_BODY)
        self.assertEqual(message.recipients, TO)
        self.assertEqual(message.sender, SENDER)
        self.assertEqual(message.analysis_id, 42)
        self.assertEqual(message.status, "draft")

    def test_alert_phone_width(self) -> None:
        body = render_alert(make_alert()).body
        for line in body.splitlines():
            if line == FOOTER:  # fixed compliance sentence, deliberately one line
                continue
            self.assertLessEqual(len(line), MAX_WIDTH, f"too wide: {line!r}")

    def test_footer_is_fixed_and_last(self) -> None:
        body = render_alert(make_alert()).body
        self.assertTrue(body.endswith(FOOTER + "\n"))
        self.assertEqual(body.count(FOOTER), 1)
        self.assertEqual(FOOTER, "Automated summary of public sources; not advice. Free sources are minutes to hours behind the market.")

    def test_source_times_show_ist_and_utc(self) -> None:
        body = render_alert(make_alert()).body
        flat = " ".join(body.split())
        self.assertIn("21:22 IST (15:52 UTC)", flat)
        self.assertIn("seen 21:31 IST (16:01 UTC)", flat)
        self.assertIn("FOMC statement · 21:00 IST (15:30 UTC)", flat)
        self.assertIn("as of 16 Nov, 18:30 IST (13:00 UTC)", flat)
        self.assertNotIn("2026-11-17T15:52:00Z", flat)
        self.assertNotIn("[2026-11-16T13:00:00Z]", flat)
        self.assertIn(TIMES_NOTE, flat)

    def test_sources_are_one_block_at_the_end(self) -> None:
        body = render_alert(make_alert()).body
        self.assertEqual(body.count("\nSOURCES\n"), 1)
        self.assertGreater(body.index("SOURCES"), body.index("NOT KNOWN"))
        self.assertLess(body.index("SOURCES"), body.index(TIMES_NOTE))
        driver = body.split("LIKELY DRIVER", 1)[1].split("BACKGROUND DATA", 1)[0]
        self.assertNotIn("H1", driver)
        self.assertNotIn("E1", driver)
        sources = body.split("SOURCES", 1)[1].split("\n\n", 1)[0]
        self.assertIn("H1 Reuters · 21:22 IST (15:52 UTC)", sources)
        self.assertIn("E1 FOMC statement · 21:00 IST (15:30 UTC)", sources)

    def test_shared_source_is_listed_once(self) -> None:
        bullet = DriverBullet("The dollar rose in the window.", (reuters(),))
        body = render_alert(make_alert(bullets=(bullet, bullet))).body
        self.assertEqual(body.count("H1 Reuters ·"), 1)
        self.assertEqual(body.count("SOURCES"), 1)

    def test_headline_only_source_is_labelled(self) -> None:
        bullet = DriverBullet(
            "A headline without body text still has to be honest about it.",
            (
                SourceRef(
                    "H9",
                    "Investing.com",
                    published_utc=dt(17, 15, 40),
                    seen_utc=dt(17, 15, 50),
                    headline_only=True,
                ),
            ),
        )
        body = render_alert(make_alert(bullets=(bullet,))).body
        flat = " ".join(body.split())
        self.assertIn(
            "H9 Investing.com · 21:10 IST (15:40 UTC) · seen 21:20 IST (15:50 UTC) · "
            "headline only",
            flat,
        )

    def test_no_clear_driver_variant_has_titles_only(self) -> None:
        message = render_alert(
            make_alert(
                bullets=(),
                no_clear_driver=True,
                headlines=("Gold steadies after two-day slide", "Dollar index edges higher"),
            )
        )
        self.assertEqual(message.subject, "[Commodities] Gold -1.4% in 30 min | driver: unclear")
        self.assertIn("No supported driver was found in the window.", message.body)
        self.assertIn("HEADLINES SEEN", message.body)
        self.assertIn("- Gold steadies after two-day slide", message.body)
        self.assertNotIn("LIKELY DRIVER", message.body)
        self.assertNotIn("BACKGROUND DATA", message.body)
        self.assertNotIn("NOT KNOWN", message.body)
        self.assertNotIn("[H1:", message.body)

    def test_model_numbers_and_timestamps_are_rejected_before_rendering(self) -> None:
        # AUDIT P1-9: a contradiction cannot reach emails.body because the
        # bullet is rejected at construction.
        with self.assertRaises(TemplateError):
            DriverBullet("Gold fell 9.9% at 03:00 IST", (reuters(),))
        with self.assertRaises(TemplateError):
            DriverBullet("Gold fell 9 percent", (reuters(),))
        # A clean qualitative bullet still passes.
        DriverBullet("Gold fell as the dollar strengthened", (reuters(),))

    def test_every_audit_bypass_is_rejected(self) -> None:
        # AUDIT.md:1106-1111, plus the same class with other words/characters.
        bullets = (
            "Gold fell nine percent.",
            "Gold fell one and a half percent.",
            "The move began at three in the afternoon.",
            "Gold fell ⁹ percent.",
            "Gold fell ½ percent.",
            "Gold fell IX percent.",
            "Gold fell IX per cent.",
            "Gold fell twenty basis points.",
            "Gold fell half a percent.",
            "Gold rose five yen.",
            "Gold rose ₩5.",
            "Gold rose ⅓ percent.",
            "Gold fell Ⅸ percent.",
            "Gold fell ⅷ percent.",
            "Gold fell ix percent.",
            "Gold fell xii percent.",
            "Gold fell viii percent.",
            "Gold fell ⑨ percent.",
            "Gold fell ⑳ percent.",
            "Gold fell 九 percent.",
            "Gold fell ９ percent.",
            "Gold fell ٩ percent.",
            "Gold fell ₉ percent.",
            "Gold fell ％.",
            "The move began at ix.",
            "The move began at vi o'clock.",
            "The move began at nine.",
        )
        for bullet in bullets:
            with self.subTest(bullet=bullet):
                with self.assertRaises(TemplateError):
                    DriverBullet(bullet, (reuters(),))

    def test_number_words_outside_a_numeric_context_stay_qualitative(self) -> None:
        bullets = (
            "One of the drivers was a stronger dollar.",
            "A quarter of the market expected a hold.",
            "The Fed held rates for a third consecutive meeting.",
            "I think the Fed statement mattered.",
        )
        for bullet in bullets:
            with self.subTest(bullet=bullet):
                DriverBullet(bullet, (reuters(),))

    def test_withheld_verified_bullets_use_their_own_state(self) -> None:
        message = render_alert(
            make_alert(
                bullets=(),
                no_clear_driver=False,
                driver_withheld=True,
                headlines=("Gold steadies after two-day slide",),
            )
        )
        self.assertEqual(message.subject, "[Commodities] Gold -1.4% in 30 min | driver: withheld")
        flat = " ".join(message.body.split())
        self.assertIn(VERIFIED_WITHHELD_LINE, flat)
        self.assertIn("Verified analysis withheld", flat)
        self.assertIn("withheld", flat)
        self.assertNotIn("No supported driver was found", message.body)
        self.assertNotIn("LIKELY DRIVER", message.body)
        self.assertEqual(
            build_alert_subject("Gold", -1.4, 30, "", driver_withheld=True),
            "[Commodities] Gold -1.4% in 30 min | driver: withheld",
        )

    def test_clean_bullet_cannot_forge_a_move_section(self) -> None:
        bullet = DriverBullet(
            "Gold fell sharply.\nMOVE\n- Gold collapsed.",
            (reuters(),),
        )
        message = render_alert(make_alert(bullets=(bullet,)))
        move_region = message.body.split("LIKELY DRIVER", 1)[0]
        self.assertIn("-1.4%", move_region)
        self.assertIn("30 min", move_region)
        self.assertEqual([line for line in message.body.splitlines() if line == "MOVE"], ["MOVE"])
        self.assertIn("-1.4%", message.subject)
        self.assertIn("30 min", message.subject)

    def test_no_clear_subject_says_unclear(self) -> None:
        self.assertEqual(
            build_alert_subject("Gold", -1.4, 30, "", no_clear_driver=True),
            "[Commodities] Gold -1.4% in 30 min | driver: unclear",
        )
        # The audit's direct call has no driver flag and no label: it must not
        # pretend the instrument itself was the driver.
        self.assertEqual(
            build_alert_subject("Gold", -1.4, 30, ""),
            "[Commodities] Gold -1.4% in 30 min | driver: unclear",
        )
        # The normal render path passes an explicit False and keeps the safe
        # instrument fallback when a driver exists but its label is empty.
        self.assertEqual(
            build_alert_subject("Gold", -1.4, 30, "", no_clear_driver=False),
            "[Commodities] Gold -1.4% in 30 min | driver: Gold",
        )

    def test_subject_sanitises_header_injection(self) -> None:
        subject = build_alert_subject(
            "Gold",
            -1.4,
            30,
            "Fed statement\nBcc: evil@example.com\r\nX-Evil: 1",
        )
        self.assertNotIn("\n", subject)
        self.assertNotIn("\r", subject)
        self.assertTrue(subject.startswith("[Commodities] Gold -1.4% in 30 min | driver: Fed statement"))
        self.assertNotIn("Bcc:", subject)  # the header payload is cut with the clause

    def test_subject_truncates_long_label(self) -> None:
        subject = build_alert_subject("Gold", -1.4, 30, "A" * 500)
        self.assertLessEqual(len(subject), 78)
        self.assertTrue(subject.startswith("[Commodities] Gold -1.4% in 30 min | driver: "))
        self.assertTrue(subject.endswith("..."))
        self.assertEqual(
            build_alert_subject("Gold", -1.4, 30, "  \n\t  ", no_clear_driver=False),
            "[Commodities] Gold -1.4% in 30 min | driver: Gold",
        )

    def test_short_label_strips_source_quotes_and_filler(self) -> None:
        self.assertEqual(
            short_driver_label(
                'synthetic_wire reported "Gold slips as the dollar firms".'
            ),
            "dollar firms",
        )
        self.assertEqual(
            short_driver_label("The dollar rose after the Fed statement."),
            "Fed statement",
        )

    def test_long_claim_becomes_a_short_single_line_subject(self) -> None:
        claim = (
            'newswire reported "Gold reaction described after the window as the '
            'dollar index strengthened sharply and Treasury yields climbed."'
        )
        subject = build_alert_subject("Gold", -1.4, 30, claim)
        self.assertLessEqual(len(subject), 78)
        self.assertNotIn("\n", subject)
        self.assertNotIn("\r", subject)
        self.assertNotIn('"', subject)

    def test_empty_driver_falls_back_to_the_instrument(self) -> None:
        self.assertEqual(
            build_alert_subject("Silver", 1.2, 30, "", no_clear_driver=False),
            "[Commodities] Silver +1.2% in 30 min | driver: Silver",
        )

    def test_live_claim_is_cut_before_the_trailing_clause(self) -> None:
        claim = (
            "Gold rose as the dollar index strengthened, matching the direction "
            "of the move [H1]."
        )
        self.assertEqual(short_driver_label(claim), "dollar index strengthened")
        subject = build_alert_subject("Gold", 0.9, 25, claim)
        self.assertEqual(
            subject,
            "[Commodities] Gold +0.9% in 25 min | driver: dollar index strengthened",
        )
        self.assertLessEqual(len(subject), 78)
        self.assertNotIn(",", subject)
        self.assertNotIn('"', subject)

    def test_fed_claim_cuts_at_the_coordinator(self) -> None:
        claim = (
            "The Federal Reserve held rates steady and signaled fewer cuts next "
            "year, a combination consistent with a firmer dollar and weaker gold."
        )
        self.assertEqual(short_driver_label(claim), "Fed held rates steady")
        subject = build_alert_subject("Gold", -1.4, 30, claim)
        self.assertEqual(
            subject,
            "[Commodities] Gold -1.4% in 30 min | driver: Fed held rates steady",
        )
        self.assertFalse(subject.rstrip().endswith(" and"))

    def test_commaless_trailing_clauses_are_dropped(self) -> None:
        self.assertEqual(
            short_driver_label(
                "dollar index strengthened matching the direction of the move"
            ),
            "dollar index strengthened",
        )
        self.assertEqual(
            short_driver_label(
                "dollar index strengthened while Treasury yields climbed"
            ),
            "dollar index strengthened",
        )

    def test_long_commaless_claim_stays_a_single_short_line(self) -> None:
        claims = (
            "Treasury yields climbed and the dollar index strengthened sharply across the session",
            "Supply tightness in refined metal and strong demand from Asia supported the price all morning",
            "A single unpunctuated clause that keeps going well past any sensible header length without stopping",
        )
        for claim in claims:
            with self.subTest(claim=claim):
                subject = build_alert_subject("Gold", 0.9, 25, claim)
                self.assertLessEqual(len(subject), 78)
                self.assertNotIn("\n", subject)
                self.assertNotIn("\r", subject)
                self.assertNotIn('"', subject)
                self.assertTrue(subject.startswith("[Commodities] Gold +0.9% in 25 min | driver: "))

    def test_label_never_contributes_model_numbers(self) -> None:
        subject = build_alert_subject("Gold", -1.4, 30, "Gold fell 9.9% in 5 min.")
        self.assertIn("-1.4%", subject)
        self.assertIn("30 min", subject)
        self.assertNotIn("9.9%", subject)
        self.assertNotIn("5 min", subject)

    def test_subject_injection_stays_one_header(self) -> None:
        subject = build_alert_subject(
            "Gold",
            -1.4,
            30,
            'Fed statement\r\nSubject: forged\r\nBcc: evil@example.com',
        )
        self.assertNotIn("\n", subject)
        self.assertNotIn("\r", subject)
        self.assertTrue(subject.startswith("[Commodities] Gold -1.4% in 30 min | driver: "))
        self.assertLessEqual(subject.casefold().count("subject:"), 1)

    def test_alert_needs_a_bullet_or_no_driver_flag(self) -> None:
        with self.assertRaises(TemplateError):
            make_alert(bullets=(), no_clear_driver=False)
        with self.assertRaises(TemplateError):
            make_alert(bullets=(DriverBullet("x", (reuters(),)),), no_clear_driver=True)

    def test_fred_notice_is_fixed_and_conditional(self) -> None:
        with_fred = render_alert(make_alert(fred_notice=True))
        self.assertIn(FRED_NOTICE, with_fred.body)
        without = render_alert(make_alert())
        self.assertNotIn(FRED_NOTICE, without.body)

    def test_currency_note_is_rendered_in_the_background(self) -> None:
        note = "USD/INR +0.4% over the same window; part of the rupee move may be currency."
        message = render_alert(make_alert(currency_note=note))
        background = message.body.split("BACKGROUND DATA", 1)[1].split("\n\n", 1)[0]
        self.assertIn(note, background)
        no_clear = render_alert(
            make_alert(bullets=(), no_clear_driver=True, currency_note=note)
        )
        self.assertIn(note, no_clear.body)

    def test_render_alert_is_deterministic(self) -> None:
        first = render_alert(make_alert())
        second = render_alert(make_alert())
        self.assertEqual(first.subject, second.subject)
        self.assertEqual(first.body, second.body)

    def test_no_html_or_markdown_table(self) -> None:
        body = render_alert(make_alert()).body
        self.assertNotIn("<", body)
        self.assertNotIn("|", body)
        self.assertNotIn("```", body)


class BriefTemplateTests(unittest.TestCase):
    def test_brief_golden(self) -> None:
        message = render_brief(make_brief())
        self.assertEqual(message.kind, "brief")
        self.assertEqual(message.subject, "[Brief] Morning 17 Nov")
        self.assertEqual(message.body, BRIEF_BODY)
        self.assertEqual(message.status, "draft")

    def test_brief_evening_subject(self) -> None:
        message = render_brief(make_brief(kind="evening", now_utc=dt(17, 16, 30)))
        self.assertEqual(message.subject, "[Brief] Evening 17 Nov")
        self.assertTrue(message.body.startswith("EVENING BRIEF\n"))

    def test_brief_needs_exactly_four_moves(self) -> None:
        with self.assertRaises(TemplateError):
            make_brief(moves=make_brief().moves[:3])

    def test_quiet_day_brief_says_so(self) -> None:
        message = render_brief(make_brief(drivers=(), events=(), data=()))
        self.assertIn("Nothing unusual since the last brief.", message.body)
        self.assertIn("No verified driver since the last brief.", message.body)
        self.assertIn("Nothing scheduled in the next 24 hours.", message.body)
        self.assertIn("No new supply or positioning data.", message.body)

    def test_events_are_limited_to_next_24_hours(self) -> None:
        message = render_brief(
            make_brief(
                events=(
                    EventRow("Soon event", dt(17, 12, 0)),
                    EventRow("Too far event", dt(19, 12, 0)),
                    EventRow("Past event", dt(16, 12, 0)),
                )
            )
        )
        self.assertIn("Soon event", message.body)
        self.assertNotIn("Too far event", message.body)
        self.assertNotIn("Past event", message.body)

    def test_brief_phone_width(self) -> None:
        body = render_brief(make_brief()).body
        for line in body.splitlines():
            if line == FOOTER:
                continue
            self.assertLessEqual(len(line), MAX_WIDTH, f"too wide: {line!r}")


class HealthTemplateTests(unittest.TestCase):
    def test_health_golden(self) -> None:
        message = render_health(make_health())
        self.assertEqual(message.kind, "health")
        self.assertEqual(message.subject, "[Health]")
        self.assertEqual(message.body, HEALTH_BODY)
        self.assertEqual(message.status, "draft")

    def test_health_all_clear(self) -> None:
        message = render_health(make_health(stale_feeds=(), prices_stopped=(), send_failures=(), notes=()))
        self.assertIn("No problems detected.", message.body)
        self.assertNotIn("STALE FEEDS", message.body)

    def test_health_phone_width(self) -> None:
        body = render_health(make_health()).body
        for line in body.splitlines():
            if line == FOOTER:
                continue
            self.assertLessEqual(len(line), MAX_WIDTH, f"too wide: {line!r}")


class HelperTests(unittest.TestCase):
    def test_format_pct_and_window(self) -> None:
        self.assertEqual(format_pct(-1.4), "-1.4%")
        self.assertEqual(format_pct(1.4), "+1.4%")
        self.assertEqual(format_pct(0.0), "flat")
        self.assertEqual(format_pct(0.04), "flat")
        self.assertEqual(format_window(30), "30 min")
        self.assertEqual(format_window(60), "1h")
        self.assertEqual(format_window(630), "10h30m")

    def test_render_dispatch(self) -> None:
        self.assertEqual(render("alert", make_alert()).kind, "alert")
        self.assertEqual(render("brief", make_brief()).kind, "brief")
        self.assertEqual(render("health", make_health()).kind, "health")
        with self.assertRaises(TemplateError):
            render("other", make_alert())

    def test_data_point_change_rendering(self) -> None:
        point = DataPoint("LME copper stocks", 1234.0, dt(17, 12, 0), "t", "LME", change=-12.5)
        self.assertIn(
            "1,234 t, change -12.5, as of 17 Nov, 17:30 IST (12:00 UTC)",
            point.render(),
        )

    def test_input_recipients_are_validated(self) -> None:
        with self.assertRaises(TemplateError):
            dataclasses.replace(make_alert(), recipients=())


if __name__ == "__main__":
    unittest.main()
