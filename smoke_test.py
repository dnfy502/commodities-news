#!/usr/bin/env python3
"""PHASE 1 -- smoke test for the commodities-news feed evaluation.

Usage:
    python3 smoke_test.py [feeds_to_test.txt]

For every feed in the input file, this records into SQLite:
  HTTP status, redirect chain, parse success, item count, newest pubDate (UTC),
  description presence + median length, presence of <source>/<author>,
  whether item links are direct article URLs or redirect-wrapped.

Verdicts: ALIVE / DEAD / BLOCKED / STALE  (+ UNDATED, used only when a feed
returns items that carry no machine-readable date at all, so freshness cannot
be established -- none of the four official verdicts is honest there).

Rules honoured:
  * only the RSS URLs in the input file are fetched; no article pages are scraped
  * robots.txt is fetched and obeyed before the feed request
  * normal browser User-Agent
  * one poll per feed per run, sequential per host with >=1s spacing
  * stdlib only
"""
from __future__ import annotations

import gzip
import html
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import db

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/120.0.0.0 Safari/537.36")
ACCEPT = ("application/rss+xml, application/atom+xml, application/xml;q=0.9, "
          "text/xml;q=0.9, */*;q=0.8")
TIMEOUT = 25
MAX_REDIRECTS = 5
STALE_AFTER = timedelta(days=7)
HOST_GAP = 1.0          # seconds between requests to the same host
ATTEMPTS = 3            # retry network-level failures; this box's DNS is flaky

# hosts that wrap every item link in their own redirect page
WRAPPER_HOSTS = {
    "news.google.com", "feedproxy.google.com", "feeds.feedburner.com",
    "t.co", "lnkd.in", "bit.ly", "ow.ly", "dlvr.it", "ift.tt",
    "rss.app", "flipboard.com", "smartnews.com",
}

_host_locks: dict[str, threading.Lock] = {}
_host_last: dict[str, float] = {}
_locks_guard = threading.Lock()


def _host_gate(host: str) -> None:
    """At most one request per HOST_GAP seconds per host (politeness)."""
    with _locks_guard:
        lock = _host_locks.setdefault(host, threading.Lock())
    with lock:
        last = _host_last.get(host, 0.0)
        wait = HOST_GAP - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        _host_last[host] = time.monotonic()


# --------------------------------------------------------------------------
# fetching
# --------------------------------------------------------------------------
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # make urllib raise, so we can record the hop ourselves


_OPENER_NOREDIR = urllib.request.build_opener(
    NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))
_CTX = ssl.create_default_context()


def fetch_once(url: str) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": ACCEPT,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "close",
    })
    with _OPENER_NOREDIR.open(req, timeout=TIMEOUT) as r:
        body = r.read()
        enc = (r.headers.get("Content-Encoding") or "").lower()
        if "gzip" in enc:
            body = gzip.decompress(body)
        elif "deflate" in enc:
            try:
                body = zlib.decompress(body)
            except zlib.error:
                body = zlib.decompress(body, -zlib.MAX_WBITS)
        return r.status, dict(r.headers), body


def fetch(url: str) -> dict:
    """Follow redirects manually so we can record the chain."""
    chain, cur = [], url
    for _ in range(MAX_REDIRECTS + 1):
        host = urllib.parse.urlsplit(cur).hostname or ""
        _host_gate(host)
        try:
            status, headers, body = fetch_once(cur)
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.headers else None
            if e.code in (301, 302, 303, 307, 308) and loc:
                nxt = urllib.parse.urljoin(cur, loc)
                chain.append((e.code, nxt))
                cur = nxt
                continue
            return {"ok": False, "status": e.code, "final": cur, "chain": chain,
                    "error": f"HTTP {e.code}", "body": b"", "headers": dict(e.headers or {})}
        except urllib.error.URLError as e:
            return {"ok": False, "status": None, "final": cur, "chain": chain,
                    "error": f"URLError: {e.reason}", "body": b"", "headers": {}}
        except (socket.timeout, TimeoutError):
            return {"ok": False, "status": None, "final": cur, "chain": chain,
                    "error": "timeout", "body": b"", "headers": {}}
        except ssl.SSLError as e:
            return {"ok": False, "status": None, "final": cur, "chain": chain,
                    "error": f"SSL: {e}", "body": b"", "headers": {}}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "status": None, "final": cur, "chain": chain,
                    "error": f"{type(e).__name__}: {e}", "body": b"", "headers": {}}

        if status in (301, 302, 303, 307, 308) and headers.get("Location"):
            nxt = urllib.parse.urljoin(cur, headers["Location"])
            chain.append((status, nxt))
            cur = nxt
            continue
        return {"ok": 200 <= status < 300, "status": status, "final": cur,
                "chain": chain, "error": None, "body": body, "headers": headers}
    return {"ok": False, "status": None, "final": cur, "chain": chain,
            "error": "too many redirects", "body": b"", "headers": {}}


# --------------------------------------------------------------------------
# robots.txt
# --------------------------------------------------------------------------
def check_robots(scheme: str, host: str, path: str) -> tuple[bool, int | None, str]:
    """(allowed, status, note).

    Implements RFC 9309 semantics: '*' groups only, wildcards in patterns,
    '$' end-anchor, longest matching pattern wins with Allow beating Disallow
    on a tie, and 4xx robots.txt ("unavailable") means allow-all.
    """
    url = f"{scheme}://{host}/robots.txt"
    _host_gate(host)
    try:
        status, _h, body = fetch_once(url)
        text = body.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return False, e.code, "robots.txt 429 -> treated as disallow-all"
        if 400 <= e.code < 500:
            return True, e.code, f"robots.txt HTTP {e.code} (unavailable) -> RFC 9309 allows"
        return True, e.code, f"robots.txt HTTP {e.code} -> allow"
    except Exception as e:  # noqa: BLE001
        return True, None, f"robots.txt unreachable ({type(e).__name__}) -> allow"

    rules: list[tuple[str, str]] = []  # (allow|disallow, pattern)
    applies, in_rules = False, False
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip().lower(), v.strip()
        if k == "user-agent":
            if in_rules:          # a new group starts
                applies, in_rules = False, False
            if v == "*":
                applies = True
        elif k in ("allow", "disallow") and applies:
            in_rules = True
            if v:
                rules.append((k, v))

    def matches(pattern: str, p: str) -> bool:
        anchored = pattern.endswith("$")
        if anchored:
            pattern = pattern[:-1]
        rx = ".*".join(re.escape(part) for part in pattern.split("*"))
        return re.match("^" + rx + ("$" if anchored else ""), p) is not None

    hits = [(len(pat), allow, pat) for allow, pat in rules if matches(pat, path)]
    if not hits:
        return True, status, f"robots.txt allows (status {status})"
    hits.sort(key=lambda h: (h[0], h[1] == "allow"))
    _n, allow, pat = hits[-1]
    if allow == "disallow":
        return False, status, f"robots.txt disallows pattern {pat}"
    return True, status, f"robots.txt allows (pattern {pat})"


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------
def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def decode_body(body: bytes, headers: dict) -> str:
    ctype = (headers.get("Content-Type") or "").lower()
    m = re.search(r"charset=([\w\-]+)", ctype)
    if m:
        try:
            return body.decode(m.group(1), "replace")
        except LookupError:
            pass
    head = body[:2000].decode("ascii", "ignore")
    m = re.search(r'encoding=["\']([\w\-]+)', head, re.I)
    if m:
        try:
            return body.decode(m.group(1), "replace")
        except LookupError:
            pass
    return body.decode("utf-8", "replace")


def strip_html(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def parse_pubdate(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = raw.strip()
    try:
        dt = parsedate_to_datetime(s)
        if dt is not None:
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass
    iso = s.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M",
                "%d %b %Y %H:%M:%S", "%a, %d %b %Y %H:%M %Z"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def link_kind(link: str, feed_host: str) -> str:
    if not link:
        return "none"
    u = urllib.parse.urlsplit(link)
    h = (u.hostname or "").lower()
    if h in WRAPPER_HOSTS:
        return "wrapper"
    if "/rss/articles/" in u.path or "/rss/search" in u.path:
        return "wrapper"
    if "news.google.com" in h or "google.com/url" in u.path:
        return "wrapper"
    if h == feed_host:
        return "same-host"
    return "direct"


def parse_feed(text: str) -> dict:
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(text.encode("utf-8", "replace"))
    except ET.ParseError as e:
        return {"ok": False, "error": f"XML parse error: {e}"}

    fmt = local(root.tag)  # rss / rdf / feed
    items = [el for el in root.iter() if local(el.tag) in ("item", "entry")]
    out = []
    for it in items:
        fields = {}
        for ch in list(it):
            ln = local(ch.tag)
            if ln == "link":
                href = ch.get("href")
                if href and (ch.get("rel") in (None, "alternate")):
                    fields.setdefault("link", href)
                elif (ch.text or "").strip():
                    fields.setdefault("link", ch.text.strip())
            elif ln in ("guid", "id"):
                fields.setdefault("guid", (ch.text or "").strip())
            elif ln == "title":
                fields.setdefault("title", strip_html(ch.text or ""))
            elif ln == "description" and (ch.text or "").strip():
                fields.setdefault("description", ch.text)
            elif ln in ("summary", "content") and (ch.text or "").strip():
                fields.setdefault("description", ch.text)
            elif ln == "encoded" and (ch.text or "").strip():
                fields.setdefault("description", ch.text)
            elif ln in ("pubdate", "published", "updated", "date", "issued", "created"):
                if ch.text and ch.text.strip():
                    fields.setdefault("pubdate_raw", ch.text.strip())
            elif ln == "author":
                nm = ch.get("name") or (ch.text or "")
                for sub in list(ch):
                    if local(sub.tag) == "name" and (sub.text or "").strip():
                        nm = sub.text.strip()
                if nm.strip():
                    fields.setdefault("author", nm.strip())
            elif ln == "creator":
                if (ch.text or "").strip():
                    fields.setdefault("author", ch.text.strip())
            elif ln == "source":
                nm = (ch.text or "").strip()
                if nm:
                    fields.setdefault("source", nm)
        fields["description"] = fields.get("description", "")
        out.append(fields)
    return {"ok": True, "format": fmt, "items": out}


# --------------------------------------------------------------------------
# per-feed pipeline
# --------------------------------------------------------------------------
def determine_verdict(*, robots_ok, http_status, parse_ok, item_count,
                      newest_age_hours, error, waf=False) -> str:
    if robots_ok is False or waf:
        return "BLOCKED"
    if error:
        low = error.lower()
        machine_side = any(k in low for k in (
            "name or service not known", "name resolution", "network is unreachable",
            "no route to host", "timeout", "timed out", "ssl", "connection reset",
            "connection refused", "too many redirects", "urlerror: [errno"))
        if machine_side:
            return "UNREACHABLE"
        if http_status in (401, 402, 403, 429, 451):
            return "BLOCKED"
        return "DEAD"
    if http_status and http_status in (401, 402, 403, 429, 451):
        return "BLOCKED"
    if not parse_ok or not item_count:
        return "DEAD"
    if newest_age_hours is None:
        return "UNDATED"
    if newest_age_hours > STALE_AFTER.total_seconds() / 3600:
        return "STALE"
    return "ALIVE"


def poll_feed(row, con, now, declared) -> None:
    name, url = row[0], row[1]
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    notes = []

    allowed, rstatus, rnote = check_robots(parts.scheme or "https", host,
                                           parts.path or "/")
    with con:
        con.execute(
            "INSERT OR REPLACE INTO robots(host,fetched_utc,http_status,fetched_ok,"
            "user_agent,note) VALUES(?,?,?,?,?,?)",
            (host, now.isoformat(), rstatus, 1 if allowed else 0, UA, rnote))

    result, attempt = None, 0
    while attempt < ATTEMPTS:
        attempt += 1
        if not allowed:
            result = {"ok": False, "status": None, "final": url, "chain": [],
                      "error": "skipped: robots.txt disallow", "body": b"", "headers": {}}
            break
        result = fetch(url)
        if result["ok"] or result["status"] is not None:
            break
        time.sleep(2 * attempt)

    waf = ((result["headers"].get("x-amzn-waf-action") or "").lower() == "challenge"
           or (result["status"] == 202 and not result["body"]))
    if waf:
        result["error"] = ("blocked by CloudFront/AWS WAF bot challenge "
                           "(x-amzn-waf-action: challenge)")

    rec = {
        "feed_name": name, "url": url, "polled_utc": now.isoformat(),
        "robots_ok": 1 if allowed else 0,
        "http_status": result["status"], "final_url": result["final"],
        "redirect_count": len(result["chain"]),
        "redirect_chain": " -> ".join(f"{c} {u}" for c, u in result["chain"]) or None,
        "parse_ok": 0, "feed_format": None, "item_count": 0, "dated_items": 0,
        "newest_pubdate_raw": None, "newest_pubdate_utc": None,
        "newest_age_hours": None, "oldest_pubdate_utc": None,
        "has_description": 0, "desc_missing_pct": None, "median_desc_len": None,
        "has_source": 0, "has_author": 0,
        "wrapper_links": 0, "direct_links": 0, "same_host_links": 0,
        "verdict": None, "notes": None, "error": result["error"],
    }
    parsed_items: list[dict] = []

    if result["ok"] and result["body"]:
        text = decode_body(result["body"], result["headers"])
        parsed = parse_feed(text)
        if not parsed["ok"]:
            rec["error"] = parsed["error"]
            notes.append("body is not well-formed XML")
        else:
            rec["parse_ok"] = 1
            rec["feed_format"] = parsed["format"]
            parsed_items = parsed["items"]
            rec["item_count"] = len(parsed_items)
            if not parsed_items:
                notes.append("XML ok but 0 items")

            dates, descs, src, auth = [], [], 0, 0
            lk = {"wrapper": 0, "direct": 0, "same-host": 0, "none": 0}
            for it in parsed_items:
                dt = parse_pubdate(it.get("pubdate_raw"))
                it["_dt"] = dt
                if dt:
                    dates.append(dt)
                d = strip_html(it.get("description") or "")
                it["_desc_len"] = len(d)
                descs.append(len(d))
                if it.get("source"):
                    src += 1
                if it.get("author"):
                    auth += 1
                k = link_kind(it.get("link", ""), host)
                it["_link_kind"] = k
                lk[k] = lk.get(k, 0) + 1

            rec["dated_items"] = len(dates)
            rec["has_source"] = 1 if src else 0
            rec["has_author"] = 1 if auth else 0
            rec["wrapper_links"] = lk["wrapper"]
            rec["direct_links"] = lk["direct"]
            rec["same_host_links"] = lk["same-host"]

            if descs:
                nonempty = [x for x in descs if x > 0]
                rec["has_description"] = 1 if nonempty else 0
                empty = len(descs) - len(nonempty)
                rec["desc_missing_pct"] = round(100.0 * empty / len(descs), 1)
                if nonempty:
                    s = sorted(nonempty)
                    rec["median_desc_len"] = s[len(s) // 2]
                rec["_desc_nonempty"] = len(nonempty)

            if dates:
                dates.sort()
                newest, oldest = dates[-1], dates[0]
                rec["oldest_pubdate_utc"] = oldest.astimezone(timezone.utc).isoformat()
                rec["newest_pubdate_utc"] = newest.astimezone(timezone.utc).isoformat()
                rec["newest_age_hours"] = round(
                    (now - newest.astimezone(timezone.utc)).total_seconds() / 3600, 1)
                for it in parsed_items:
                    if it["_dt"] and it["_dt"] == newest:
                        rec["newest_pubdate_raw"] = it.get("pubdate_raw")
                        break
                if len(dates) < len(parsed_items):
                    notes.append(f"{len(parsed_items) - len(dates)} item(s) with no parseable date")

    notes.append(rnote)
    if result["chain"]:
        notes.append(f"redirects: {rec['redirect_count']}")

    rec["verdict"] = determine_verdict(
        robots_ok=allowed, http_status=result["status"],
        parse_ok=rec["parse_ok"], item_count=rec["item_count"],
        newest_age_hours=rec["newest_age_hours"], error=result["error"], waf=waf)

    if rec["verdict"] == "STALE":
        notes.append(f"newest item {rec['newest_age_hours'] / 24:.1f} days old")
    if rec["error"]:
        notes.insert(0, rec["error"])
    rec["notes"] = "; ".join(dict.fromkeys(notes)) or None

    with con:
        cols = [k for k in rec if not k.startswith("_")]
        cur = con.execute(
            f"INSERT INTO smoke_runs({','.join(cols)}) "
            f"VALUES({','.join('?' * len(cols))})",
            [rec[c] for c in cols])
        run_id = cur.lastrowid
        for it in parsed_items:
            con.execute(
                "INSERT INTO smoke_items(smoke_run_id,feed_name,guid,title,link,"
                "pubdate_raw,pubdate_utc,first_seen_utc,desc_chars,desc_text,has_desc,"
                "has_source,has_author,link_kind) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, name, it.get("guid"), it.get("title"), it.get("link"),
                 it.get("pubdate_raw"),
                 it["_dt"].astimezone(timezone.utc).isoformat() if it.get("_dt") else None,
                 now.isoformat(), it.get("_desc_len", 0),
                 strip_html(it.get("description") or "")[:2000],
                 1 if it.get("_desc_len", 0) else 0,
                 1 if it.get("source") else 0, 1 if it.get("author") else 0,
                 it.get("_link_kind")))

    print(f"  {name:32} {rec['verdict']:8} "
          f"http={rec['http_status']} items={rec['item_count']:3} "
          f"newest_age_h={rec['newest_age_hours'] if rec['newest_age_hours'] is not None else '-'} "
          f"{('| ' + rec['error']) if rec['error'] else ''}")


# --------------------------------------------------------------------------
def load_feeds(path: str) -> list[tuple[str, str, str]]:
    rows = []
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("|")
            if len(parts) < 2:
                print(f"  ! skipping malformed line: {line[:70]}", file=sys.stderr)
                continue
            name, url = parts[0].strip(), parts[1].strip()
            declared = parts[2].strip() if len(parts) > 2 else ""
            rows.append((name, url, declared))
    return rows


def main() -> int:
    feeds_path = sys.argv[1] if len(sys.argv) > 1 else "feeds_to_test.txt"
    import os
    if not os.path.exists(feeds_path):
        feeds_path = str(db.ROOT / feeds_path)

    rows = load_feeds(feeds_path)
    con = db.connect()
    now = datetime.now(timezone.utc)

    with con:
        for name, url, declared in rows:
            con.execute(
                "INSERT INTO feeds(name,url,declared_status,feed_host,created_utc) "
                "VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                "url=excluded.url, declared_status=excluded.declared_status",
                (name, url, declared, urllib.parse.urlsplit(url).hostname, now.isoformat()))

    print(f"Phase 1 smoke test -- {len(rows)} feeds -- {now.isoformat()}")
    print(f"db: {db.DB_PATH}\n")

    # different hosts run in parallel; same host is serialised by _host_gate
    from concurrent.futures import ThreadPoolExecutor
    lock = threading.Lock()

    def work(row):
        try:
            with lock:
                poll_feed(row, con, now, row[2])
        except Exception as e:  # noqa: BLE001
            print(f"  {row[0]:32} CRASH {type(e).__name__}: {e}")

    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(work, [(n, u, d) for n, u, d in rows]))

    print("\nverdict counts:")
    for v, c in con.execute(
            "SELECT verdict, COUNT(*) FROM smoke_runs WHERE polled_utc=? "
            "GROUP BY verdict ORDER BY 2 DESC", (now.isoformat(),)):
        print(f"  {v:8} {c}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
