"""Phone-first HTML email renderers for alerts, briefs and health checks.

The HTML is intentionally boring: one fluid 640 px table, inline CSS, a small
``prefers-color-scheme`` block for dark mode and no external assets.  Client
support for media queries and CSS classes varies, so every critical colour,
spacing and layout rule is also inline; a client that strips ``<style>`` gets
the complete light version.  Move strips and multi-column rows use tables,
because Outlook does not lay out flexbox reliably.

Model-authored text is escaped with :func:`html.escape` and citations are
formatted from the structured :class:`~commodities.mail.templates.SourceRef`
objects.  A stray ``[H1]`` marker inside a claim is stripped for display and
the structured source line is shown underneath it; markers are never parsed as
evidence here.

The plain-text body remains the complete fallback and is rendered by
:mod:`commodities.mail.templates`.
"""

from __future__ import annotations

import html
from datetime import date
from typing import Sequence

from ..pollers.fred import FRED_NOTICE
from ..timeutil import format_ist
from .templates import (
    FOOTER,
    NO_BACKGROUND_LINE,
    NO_DRIVER_LINE,
    NO_HEADLINES_LINE,
    NO_UNKNOWN_LINE,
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
    brief_events,
    build_brief_subject,
    format_data_change,
    format_data_value,
    format_dated_time,
    format_pct,
    format_source_ref_compact,
    format_window,
    strip_citation_markers,
    trigger_window_minutes,
    unique_citations,
)

FONT_STACK = (
    "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
)

#: The four move-strip cells, in the fixed order the reader expects.
MOVE_ORDER: tuple[tuple[str, str], ...] = (
    ("gold", "Gold"),
    ("silver", "Silver"),
    ("copper", "Copper"),
    ("crude", "Crude"),
)

_COLORS = {
    "down": "#b42318",
    "up": "#067647",
    "flat": "#5b6472",
}

_STYLE = """
    @media (prefers-color-scheme: dark) {
      .page-bg { background-color: #0f1318 !important; }
      .card { background-color: #1a1f26 !important; border-color: #333b46 !important; }
      .surface { background-color: #222932 !important; }
      .text { color: #edf0f4 !important; }
      .muted { color: #aab4c0 !important; }
      .rule { border-color: #333b46 !important; }
      .kicker { color: #b8c2cf !important; }
      .down { color: #ff9b91 !important; }
      .up { color: #7ee2a8 !important; }
      .flat { color: #b8c2cf !important; }
      .chip { background-color: #2c3440 !important; color: #d7dee8 !important; }
      .status-ok { color: #7ee2a8 !important; }
      .status-bad { color: #ff9b91 !important; }
    }
"""


def _esc(value: object) -> str:
    """Escape any model/user string for HTML text and attribute contexts."""

    return html.escape(str(value), quote=True)


def _move(value: float) -> tuple[str, str]:
    """Return the signed display text and its semantic class."""

    text = format_pct(value)
    if text.startswith("-"):
        return text, "down"
    if text.startswith("+"):
        return text, "up"
    return text, "flat"


def _move_span(value: float, *, size: int = 18) -> str:
    text, style = _move(value)
    return (
        f'<span class="{style}" style="color:{_COLORS[style]};'
        f'font-size:{size}px;font-weight:700;line-height:1.2;white-space:nowrap;">'
        f"{_esc(text)}</span>"
    )


def _p(text: str, *, size: int = 16, color: str = "#1f2937", extra: str = "") -> str:
    return (
        f'<p class="text" style="margin:0 0 10px 0;color:{color};font-size:{size}px;'
        f'line-height:1.45;{extra}">{text}</p>'
    )


def _section(title: str, content: str) -> str:
    return (
        f'<h2 class="text" style="margin:26px 0 10px 0;color:#111827;font-size:24px;'
        f'line-height:1.25;font-weight:700;letter-spacing:-0.2px;">{_esc(title)}</h2>'
        f"{content}"
    )


def _document(*, title: str, preheader: str, content: str) -> str:
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        '<meta name="supported-color-schemes" content="light dark">\n'
        f"<title>{_esc(title)}</title>\n"
        f"<style>{_STYLE}</style>\n"
        "</head>\n"
        '<body class="page-bg" style="margin:0;padding:0;background-color:#f3f4f6;'
        f'font-family:{FONT_STACK};font-size:16px;line-height:1.45;color:#1f2937;">\n'
        f'<div style="display:none;font-size:1px;color:#f3f4f6;line-height:1px;'
        f'max-height:0;max-width:0;opacity:0;overflow:hidden;mso-hide:all;">'
        f"{_esc(preheader)}</div>\n"
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" class="page-bg" bgcolor="#f3f4f6" style="background-color:#f3f4f6;">\n'
        '<tr><td align="center" style="padding:24px 16px;">\n'
        '<table role="presentation" width="640" cellpadding="0" cellspacing="0" '
        'border="0" class="card" bgcolor="#ffffff" '
        'style="width:100%;max-width:640px;background-color:#ffffff;'
        'border:1px solid #e5e7eb;border-radius:12px;">\n'
        '<tr><td style="padding:22px 16px 18px 16px;">\n'
        f"{content}\n"
        "</td></tr>\n</table>\n</td></tr>\n</table>\n</body>\n</html>\n"
    )


def _kicker(text: str) -> str:
    return (
        f'<div class="kicker" style="font-size:11px;line-height:1.45;'
        f'letter-spacing:1.6px;text-transform:uppercase;color:#6b7280;'
        f'font-weight:700;margin:0 0 6px 0;">{_esc(text)}</div>'
    )


def _header(*, eyebrow: str, headline: str, subline: str) -> str:
    return (
        f"{_kicker(eyebrow)}"
        f'<h1 class="text" style="margin:0 0 6px 0;color:#111827;font-size:30px;'
        f'line-height:1.15;font-weight:700;letter-spacing:-0.5px;">{headline}</h1>'
        f'<div class="muted" style="font-size:14px;line-height:1.45;color:#5b6472;">'
        f"{subline}</div>"
    )


def _move_strip(data: AlertInput) -> str:
    rows: dict[str, MoveRow] = {}
    trigger = data.trigger
    trigger_name = data.trigger_display_name()
    rows[trigger.instrument.casefold()] = MoveRow(
        instrument=trigger.instrument,
        display_name=trigger_name,
        move_pct=trigger.return_pct,
        window_minutes=trigger_window_minutes(trigger),
    )
    for row in data.moves:
        rows.setdefault(row.instrument.casefold(), row)

    cells: list[str] = []
    for index, (instrument, fallback_name) in enumerate(MOVE_ORDER):
        row = rows.get(instrument)
        label = row.display_name if row is not None else fallback_name
        value = _move_span(row.move_pct) if row is not None else (
            f'<span class="flat" style="color:{_COLORS["flat"]};font-size:18px;'
            'font-weight:700;line-height:1.2;">&mdash;</span>'
        )
        border = "border-right:1px solid #e5e7eb;" if index < len(MOVE_ORDER) - 1 else ""
        cells.append(
            '<td width="25%" align="center" valign="top" class="rule" '
            f'style="width:25%;padding:10px 4px;{border}">'
            f'<div class="muted" style="font-size:11px;line-height:1.45;color:#5b6472;'
            f'text-transform:uppercase;letter-spacing:0.6px;margin:0 0 2px 0;">'
            f"{_esc(label)}</div>{value}</td>"
        )

    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" class="surface" bgcolor="#f8f9fb" '
        'style="width:100%;background-color:#f8f9fb;border:1px solid #e5e7eb;'
        'border-radius:10px;margin:18px 0 0 0;"><tr>'
        + "".join(cells)
        + "</tr></table>"
    )


def _driver_card(number: int, bullet: DriverBullet) -> str:
    claim = _esc(strip_citation_markers(bullet.text, field="driver claim"))
    chip = ""
    if bullet.timing in ("before", "after"):
        label = "before the move" if bullet.timing == "before" else "after the move"
        chip = (
            '<div style="margin:8px 0 0 0;">'
            '<span class="chip" style="display:inline-block;background-color:#eef2f7;'
            'color:#374151;font-size:11px;line-height:1.4;font-weight:600;'
            'padding:3px 8px;border-radius:999px;">'
            f"{_esc(label)}</span></div>"
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" class="surface" bgcolor="#f8f9fb" '
        'style="width:100%;background-color:#f8f9fb;border-left:3px solid #c9a227;'
        'border-radius:8px;margin:0 0 10px 0;"><tr>'
        '<td width="30" valign="top" class="muted" '
        'style="width:30px;padding:12px 0 12px 10px;color:#6b7280;font-size:13px;'
        'line-height:1.45;font-weight:700;">'
        f"{number}</td>"
        '<td valign="top" style="padding:12px 12px 12px 0;">'
        f'<div class="text" style="color:#111827;font-size:16px;line-height:1.45;">'
        f"{claim}</div>{chip}</td>"
        "</tr></table>"
    )


def _html_source_line(ref: SourceRef, *, move_date: date) -> str:
    """Format one structured source line, already HTML-escaped.

    The source is built from the structured object, never parsed out of the
    claim; the cite id, label and both timestamps all come from ``ref``.
    Timestamps use the compact ``21:22 IST (15:52 UTC)`` form, with a UTC date
    only when the source falls on another day from the move.
    """

    return _esc(format_source_ref_compact(ref, move_date=move_date))


def _sources_block(bullets: Sequence[DriverBullet], *, move_date: date) -> str:
    """One collapsed disclosure listing every cited source once.

    ``<details>`` keeps the block out of the way in clients that support it.
    Nothing is hidden with ``display:none``: a client that strips the element
    leaves the summary and the list as ordinary readable text at the bottom.
    """

    refs = unique_citations(bullets)
    if not refs:
        return ""
    lines = "".join(
        '<div class="muted" style="color:#5b6472;font-size:12px;line-height:1.45;'
        f'margin:0 0 5px 0;">{_html_source_line(ref, move_date=move_date)}</div>'
        for ref in refs
    )
    return (
        '<div style="margin:24px 0 0 0;">'
        "<details>"
        '<summary class="muted" style="cursor:pointer;color:#5b6472;font-size:12px;'
        'line-height:1.45;font-weight:600;">Sources &amp; timestamps</summary>'
        f'<div style="margin:8px 0 0 0;">{lines}</div>'
        "</details></div>"
    )


def _driver_area(data: AlertInput) -> str:
    if data.driver_withheld:
        body = (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'border="0" class="surface" bgcolor="#f8f9fb" style="width:100%;'
            'background-color:#f8f9fb;border-radius:8px;"><tr><td '
            'style="padding:14px 16px;">'
            f'<div class="text" style="color:#111827;font-size:16px;line-height:1.45;">'
            f"{_esc(VERIFIED_WITHHELD_LINE)}</div></td></tr></table>"
        )
        return _section("WHY IT MOVED", body) + _headlines_section(data)

    if data.no_clear_driver:
        body = (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'border="0" class="surface" bgcolor="#f8f9fb" style="width:100%;'
            'background-color:#f8f9fb;border-radius:8px;"><tr><td '
            'style="padding:14px 16px;">'
            f'<div class="text" style="color:#111827;font-size:16px;line-height:1.45;">'
            f"{_esc(NO_DRIVER_LINE)}</div></td></tr></table>"
        )
        return _section("WHY IT MOVED", body) + _headlines_section(data)

    bullets = data.bullets[:3]
    if not bullets:
        body = _p(_esc(NO_DRIVER_LINE), color="#5b6472")
    else:
        body = "".join(
            _driver_card(index, bullet)
            for index, bullet in enumerate(bullets, 1)
        )
    return _section("WHY IT MOVED", body)


def _headlines_section(data: AlertInput) -> str:
    items = data.headlines or (NO_HEADLINES_LINE,)
    rows = "".join(
        '<tr><td valign="top" class="muted" style="width:16px;padding:0 6px 6px 0;'
        'color:#5b6472;font-size:14px;line-height:1.45;">&bull;</td>'
        '<td class="text" style="padding:0 0 6px 0;color:#1f2937;font-size:14px;'
        f'line-height:1.45;">{_esc(item)}</td></tr>'
        for item in items
    )
    return _section(
        "HEADLINES SEEN",
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'border="0" style="width:100%;">{rows}</table>',
    )


def _data_row(point: DataPoint, *, compact: bool = False) -> str:
    value = format_data_value(point.value, field="DataPoint.value")
    if point.unit:
        value = f"{value} {point.unit}"
    change = format_data_change(point.change)
    if change:
        value = f"{value} ({change})"
    meta: list[str] = [format_dated_time(point.as_of_utc)]
    if point.source:
        meta.append(point.source)
    meta_text = " · ".join(meta)
    padding = "7px 0" if compact else "9px 0"
    return (
        f'<tr><td class="rule" style="padding:{padding};border-bottom:1px solid #eceff3;">'
        f'<div class="text" style="color:#111827;font-size:15px;line-height:1.45;'
        f'font-weight:600;">{_esc(point.series)}</div>'
        f'<div class="text" style="color:#1f2937;font-size:15px;line-height:1.45;">'
        f"{_esc(value)}</div>"
        f'<div class="muted" style="color:#5b6472;font-size:12px;line-height:1.45;'
        f'margin:2px 0 0 0;">{_esc(meta_text)}</div>'
        "</td></tr>"
    )


def _background_section(data: AlertInput) -> str:
    rows = "".join(_data_row(point) for point in data.background)
    if data.currency_note:
        rows += (
            '<tr><td class="rule" style="padding:9px 0;border-bottom:1px solid #eceff3;">'
            f'<div class="muted" style="color:#5b6472;font-size:13px;line-height:1.45;">'
            f"{_esc(data.currency_note)}</div></td></tr>"
        )
    if not rows:
        rows = (
            '<tr><td style="padding:9px 0;">'
            f'<div class="muted" style="color:#5b6472;font-size:14px;line-height:1.45;">'
            f"{_esc(NO_BACKGROUND_LINE)}</div></td></tr>"
        )
    return _section(
        "BACKGROUND",
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'border="0" style="width:100%;">{rows}</table>',
    )


def _unknown_section(data: AlertInput) -> str:
    items = data.unknowns[:3]
    if not items:
        body = _p(_esc(NO_UNKNOWN_LINE), size=14, color="#5b6472")
    else:
        rows = "".join(
            '<tr><td valign="top" class="muted" style="width:14px;padding:0 6px 6px 0;'
            'color:#6b7280;font-size:14px;line-height:1.45;">&bull;</td>'
            '<td class="muted" style="padding:0 0 6px 0;color:#5b6472;font-size:14px;'
            f'line-height:1.45;">{_esc(item)}</td></tr>'
            for item in items
        )
        body = (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'border="0" style="width:100%;">{rows}</table>'
        )
    return _section("NOT KNOWN", body)


def _footer(fred_notice: bool = False) -> str:
    notice = ""
    if fred_notice:
        notice = (
            '<p class="muted" style="margin:8px 0 0 0;color:#5b6472;font-size:12px;'
            f'line-height:1.45;">{_esc(FRED_NOTICE)}</p>'
        )
    return (
        '<div class="rule" style="border-top:1px solid #e5e7eb;margin:26px 0 0 0;'
        'padding:14px 0 0 0;">'
        f'<p class="muted" style="margin:0 0 6px 0;color:#5b6472;font-size:12px;'
        f'line-height:1.45;">{_esc(TIMES_NOTE)}</p>'
        f'<p class="muted" style="margin:0;color:#5b6472;font-size:12px;'
        f'line-height:1.45;">{_esc(FOOTER)}</p>{notice}</div>'
    )


# ---------------------------------------------------------------------------
# Public renderers
# ---------------------------------------------------------------------------


def render_alert_html(data: AlertInput) -> str:
    """Render one alert as a complete, self-contained HTML document."""

    trigger = data.trigger
    minutes = trigger_window_minutes(trigger)
    end = format_ist(trigger.window_end_utc, with_date=False)
    subline = f"{format_window(minutes)} to {end}"
    headline = (
        f"{_esc(data.trigger_display_name())} "
        f"{_move_span(trigger.return_pct, size=30)}"
    )
    preheader = (
        f"{data.trigger_display_name()} {format_pct(trigger.return_pct)} "
        f"in {format_window(minutes)}"
    )
    content = (
        _header(
            eyebrow="COMMODITIES BRIEFING",
            headline=headline,
            subline=_esc(subline),
        )
        + _move_strip(data)
        + _driver_area(data)
    )
    if not data.no_clear_driver and not data.driver_withheld:
        content += _background_section(data) + _unknown_section(data)
        content += _sources_block(
            data.bullets[:3],
            move_date=trigger.window_end_utc.date(),
        )
    content += _footer(fred_notice=data.fred_notice)
    title = (
        f"{data.trigger_display_name()} alert: "
        f"{format_pct(trigger.return_pct)}"
    )
    return _document(title=title, preheader=preheader, content=content)


def _brief_move_table(data: BriefInput) -> str:
    rows: list[str] = []
    window_end = format_ist(data.now_utc, with_date=False)
    for row in data.moves:
        window = (
            f"{format_window(row.window_minutes)} · to {window_end}"
            if row.window_minutes is not None
            else "—"
        )
        rows.append(
            '<tr><td class="text" style="padding:9px 0;border-bottom:1px solid #eceff3;'
            'color:#111827;font-size:15px;line-height:1.45;">'
            f"{_esc(row.display_name)}</td>"
            '<td align="right" style="padding:9px 6px;border-bottom:1px solid #eceff3;'
            'font-size:15px;line-height:1.45;">'
            f"{_move_span(row.move_pct)}</td>"
            '<td align="right" class="muted" style="padding:9px 0;'
            'border-bottom:1px solid #eceff3;color:#5b6472;font-size:13px;'
            f'line-height:1.45;white-space:nowrap;">{_esc(window)}</td></tr>'
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" style="width:100%;">'
        '<tr><td class="kicker" style="padding:0 0 4px 0;font-size:10px;'
        'letter-spacing:1px;text-transform:uppercase;color:#6b7280;font-weight:700;">'
        'Instrument</td><td align="right" class="kicker" style="padding:0 6px 4px 0;'
        'font-size:10px;letter-spacing:1px;text-transform:uppercase;color:#6b7280;'
        'font-weight:700;">Move</td><td align="right" class="kicker" '
        'style="padding:0 0 4px 0;font-size:10px;letter-spacing:1px;'
        'text-transform:uppercase;color:#6b7280;font-weight:700;">IST window</td></tr>'
        + "".join(rows)
        + "</table>"
    )


def _brief_driver_area(data: BriefInput) -> str:
    if data.drivers:
        body = "".join(
            _driver_card(index, bullet)
            for index, bullet in enumerate(data.drivers, 1)
        )
    elif data.drivers_withheld:
        body = _p(_esc(VERIFIED_WITHHELD_LINE), color="#5b6472")
    else:
        body = _p(_esc("No verified driver since the last brief."), color="#5b6472")
    return _section("DRIVERS", body)


def _brief_events_section(data: BriefInput) -> str:
    events = brief_events(data)
    if not events:
        return _section(
            "EVENTS NEXT 24H",
            _p(_esc("Nothing scheduled in the next 24 hours."), size=14, color="#5b6472"),
        )
    rows = "".join(_event_row(event) for event in events)
    return _section(
        "EVENTS NEXT 24H",
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'border="0" style="width:100%;">{rows}</table>',
    )


def _event_row(event: EventRow) -> str:
    note = f" · {_esc(event.note)}" if event.note else ""
    return (
        '<tr><td class="rule" style="padding:9px 0;border-bottom:1px solid #eceff3;">'
        f'<div class="text" style="color:#111827;font-size:15px;line-height:1.45;'
        f'font-weight:600;">{_esc(event.name)}{note}</div>'
        f'<div class="muted" style="color:#5b6472;font-size:12px;line-height:1.45;'
        f'margin:2px 0 0 0;">'
        f"{_esc(format_dated_time(event.time_utc))}</div>"
        "</td></tr>"
    )


def _brief_supply_section(data: BriefInput) -> str:
    rows = "".join(_data_row(point, compact=True) for point in data.data)
    if data.currency_note:
        rows += (
            '<tr><td class="rule" style="padding:7px 0;border-bottom:1px solid #eceff3;">'
            f'<div class="muted" style="color:#5b6472;font-size:13px;line-height:1.45;">'
            f"{_esc(data.currency_note)}</div></td></tr>"
        )
    if not rows:
        rows = (
            '<tr><td style="padding:7px 0;">'
            f'<div class="muted" style="color:#5b6472;font-size:14px;line-height:1.45;">'
            "No new supply or positioning data.</div></td></tr>"
        )
    return _section(
        "SUPPLY & POSITIONING",
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'border="0" style="width:100%;">{rows}</table>',
    )


def render_brief_html(data: BriefInput) -> str:
    """Render one morning or evening brief as a complete HTML document."""

    subject = build_brief_subject(data.kind, data.now_utc)
    if data.period_start_utc is not None:
        subline = (
            f"Period {format_ist(data.period_start_utc, with_date=True)} to "
            f"{format_ist(data.now_utc, with_date=True)}"
        )
    else:
        subline = f"Period ending {format_ist(data.now_utc, with_date=True)}"
    content = (
        _header(eyebrow="COMMODITIES BRIEFING", headline=_esc(subject), subline=_esc(subline))
        + _move_strip_for_brief(data)
    )
    if data.summary:
        content += _p(_esc(data.summary), size=15, color="#374151", extra="margin-top:16px;")
    content += (
        _brief_driver_area(data)
        + _brief_events_section(data)
        + _brief_supply_section(data)
        + _sources_block(data.drivers, move_date=data.now_utc.date())
        + _footer(fred_notice=data.fred_notice)
    )
    return _document(title=subject, preheader=subline, content=content)


def _move_strip_for_brief(data: BriefInput) -> str:
    """The brief's four-row table, titled as the move strip."""

    return _section("MOVES SINCE LAST BRIEF", _brief_move_table(data))


def render_health_html(data: HealthInput) -> str:
    """Render an operational health check as a complete HTML document."""

    problems: list[tuple[str, tuple[str, ...]]] = []
    if data.stale_feeds:
        problems.append(("STALE FEEDS", data.stale_feeds))
    if data.prices_stopped:
        problems.append(("PRICES STOPPED", data.prices_stopped))
    if data.send_failures:
        problems.append(("SEND FAILURES", data.send_failures))
    count = sum(len(items) for _, items in problems)
    if count:
        status = f"{count} problem{'s' if count != 1 else ''} need attention"
        status_color = "#b42318"
        status_class = "status-bad"
    else:
        status = "OK — No problems detected."
        status_color = "#067647"
        status_class = "status-ok"
    content = (
        _header(
            eyebrow="OPERATIONS",
            headline="HEALTH CHECK",
            subline=f"Checked {format_dated_time(data.now_utc)}",
        )
        + f'<p class="text {status_class}" style="margin:16px 0 0 0;color:{status_color};'
        'font-size:15px;font-weight:700;line-height:1.45;">'
        f"{_esc(status)}</p>"
    )
    for title, items in problems:
        rows = "".join(
            '<tr><td valign="top" class="muted" style="width:14px;padding:0 6px 6px 0;'
            'color:#b42318;font-size:14px;line-height:1.45;">&bull;</td>'
            '<td class="text" style="padding:0 0 6px 0;color:#1f2937;font-size:14px;'
            f'line-height:1.45;">{_esc(item)}</td></tr>'
            for item in items
        )
        content += _section(
            title,
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'border="0" style="width:100%;">{rows}</table>',
        )
    if data.notes:
        rows = "".join(
            '<tr><td class="rule" style="padding:7px 0;border-bottom:1px solid #eceff3;">'
            f'<div class="muted" style="color:#5b6472;font-size:13px;line-height:1.45;">'
            f"{_esc(note)}</div></td></tr>"
            for note in data.notes
        )
        content += _section(
            "NOTES",
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'border="0" style="width:100%;">{rows}</table>',
        )
    content += _footer()
    return _document(
        title="HEALTH CHECK",
        preheader=status,
        content=content,
    )


__all__ = [
    "render_alert_html",
    "render_brief_html",
    "render_health_html",
]
