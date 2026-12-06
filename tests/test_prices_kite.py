from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import _support as support

from commodities.config import load_config
from commodities.models import Tick
from commodities.prices.kite import (
    CDS,
    FrontMonthResolution,
    HttpRequest,
    HttpResponse,
    InstrumentDump,
    InstrumentNotFound,
    KiteAPIError,
    KiteAuthError,
    KiteCandle,
    KiteClient,
    KiteError,
    KiteParseError,
    Quote,
    RateLimited,
    TokenExpired,
    TransportError,
    Unreachable,
    decide_front_month,
    filter_contracts,
    load_roll_state,
    parse_candles,
    parse_instruments_csv,
    parse_quote_payload,
    parse_retry_after,
    save_roll_state,
    select_usdinr_contract,
    underlying_for,
    update_roll_state,
)
from commodities.providers.prices import KiteProvider
from commodities.timeutil import parse_utc

FIXTURES = support.ROOT / "fixtures" / "kite"
NOW = parse_utc("2026-11-18T04:00:00Z")
TODAY = date(2026, 11, 18)


def response(status: int, body: bytes | str = b"", **headers: str) -> HttpResponse:
    raw = body.encode("utf-8") if isinstance(body, str) else body
    return HttpResponse(status=status, headers=dict(headers), body=raw)


def json_response(payload: dict, status: int = 200, **headers: str) -> HttpResponse:
    return response(status, json.dumps(payload), **headers)


class FakeTransport:
    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests: list[HttpRequest] = []

    def send(self, request: HttpRequest, *, timeout: float) -> HttpResponse:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError(f"unexpected request: {request.url}")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def make_client(
    root: Path,
    transport: FakeTransport,
    *,
    sleeps: list[float] | None = None,
    api_key: str | None = "key",
    access_token: str | None = "token",
    max_retries: int = 3,
) -> KiteClient:
    return KiteClient(
        api_key=api_key,
        access_token=access_token,
        transport=transport,
        cache_dir=root / "cache",
        state_dir=root / "state",
        clock=lambda: NOW,
        sleep=(sleeps.append if sleeps is not None else (lambda seconds: None)),
        rate_limit=False,
        max_retries=max_retries,
    )


def fixture_rows():
    return parse_instruments_csv((FIXTURES / "instruments_MCX.csv").read_bytes())


class InstrumentCsvTests(unittest.TestCase):
    def test_parses_the_documented_columns(self) -> None:
        rows = fixture_rows()
        gold = next(row for row in rows if row.tradingsymbol == "GOLD26DECFUT")
        self.assertEqual(gold.instrument_token, 126774535)
        self.assertEqual(gold.name, "GOLD")
        self.assertEqual(gold.expiry, date(2026, 12, 4))
        self.assertEqual(gold.instrument_type, "FUT")
        self.assertEqual(gold.exchange, "MCX")

    def test_exact_name_excludes_micro_and_prefix_contracts(self) -> None:
        rows = fixture_rows()
        for underlying in ("GOLD", "SILVER", "CRUDEOIL"):
            chain = filter_contracts(rows, underlying, today=TODAY)
            self.assertTrue(chain, underlying)
            for contract in chain:
                self.assertEqual(contract.name, underlying)
            symbols = {contract.tradingsymbol for contract in chain}
            self.assertFalse(any("MIC" in symbol for symbol in symbols), underlying)
            self.assertNotIn(f"{underlying}M26DECFUT", symbols)

    def test_option_rows_are_not_futures(self) -> None:
        rows = fixture_rows()
        chain = filter_contracts(rows, "GOLD", today=TODAY)
        self.assertFalse(any(contract.instrument_type == "CE" for contract in chain))

    def test_expired_rows_are_excluded(self) -> None:
        rows = fixture_rows()
        chain = filter_contracts(rows, "GOLD", today=TODAY)
        self.assertNotIn("GOLD26OCTFUT", {contract.tradingsymbol for contract in chain})
        self.assertEqual(chain[0].tradingsymbol, "GOLD26DECFUT")

    def test_nearest_non_expired_expiry_is_first(self) -> None:
        rows = fixture_rows()
        gold = filter_contracts(rows, "GOLD", today=TODAY)
        self.assertEqual([item.tradingsymbol for item in gold], ["GOLD26DECFUT", "GOLD27FEBFUT"])
        crude = filter_contracts(rows, "CRUDEOIL", today=TODAY)
        self.assertEqual(crude[0].tradingsymbol, "CRUDEOIL26NOVFUT")
        self.assertEqual(crude[1].tradingsymbol, "CRUDEOIL26DECFUT")

    def test_missing_header_fails_loudly(self) -> None:
        with self.assertRaises(KiteParseError):
            parse_instruments_csv("instrument_token,tradingsymbol\n1,GOLD26DECFUT\n")

    def test_empty_dump_fails_loudly(self) -> None:
        with self.assertRaises(KiteParseError):
            parse_instruments_csv(b"")


class RollRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = fixture_rows()

    def chain(self, underlying: str):
        return filter_contracts(self.rows, underlying, today=TODAY)

    def test_expiry_roll_three_calendar_days_before_front_expiry(self) -> None:
        gold = self.chain("GOLD")
        front_token = gold[0].instrument_token
        before = decide_front_month(gold, date(2026, 11, 30), current_token=front_token)
        self.assertEqual(before.action, "hold")
        on_roll_date = decide_front_month(gold, date(2026, 12, 1), current_token=front_token)
        self.assertEqual(on_roll_date.action, "roll")
        self.assertEqual(on_roll_date.reason, "expiry_window")
        self.assertEqual(on_roll_date.front.tradingsymbol, "GOLD27FEBFUT")
        self.assertEqual(on_roll_date.roll_date, date(2026, 12, 1))

    def test_initial_resolution_honours_the_expiry_window(self) -> None:
        crude = self.chain("CRUDEOIL")
        decision = decide_front_month(crude, TODAY, current_token=None)
        self.assertEqual(decision.action, "initial")
        self.assertEqual(decision.reason, "expiry_window")
        self.assertEqual(decision.front.tradingsymbol, "CRUDEOIL26DECFUT")

    def test_volume_rule_needs_two_consecutive_cycles(self) -> None:
        copper = self.chain("COPPER")
        front_token = copper[0].instrument_token
        today = date(2026, 11, 25)  # five days before the 2026-11-30 expiry
        first = decide_front_month(
            copper,
            today,
            current_token=front_token,
            front_volume=100,
            next_volume=200,
            volume_streak=0,
        )
        self.assertEqual(first.action, "hold")
        self.assertEqual(first.reason, "volume_wait")
        self.assertEqual(first.volume_streak, 1)
        second = decide_front_month(
            copper,
            today,
            current_token=front_token,
            front_volume=100,
            next_volume=200,
            volume_streak=first.volume_streak,
        )
        self.assertEqual(second.action, "roll")
        self.assertEqual(second.reason, "volume")
        self.assertEqual(second.front.tradingsymbol, "COPPER26DECFUT")

    def test_volume_rule_cannot_fire_more_than_seven_days_before_expiry(self) -> None:
        copper = self.chain("COPPER")
        decision = decide_front_month(
            copper,
            date(2026, 11, 20),  # ten days before expiry
            current_token=copper[0].instrument_token,
            front_volume=100,
            next_volume=500,
            volume_streak=5,
        )
        self.assertEqual(decision.action, "hold")
        self.assertEqual(decision.reason, "volume_outside_window")
        self.assertEqual(decision.volume_streak, 0)

    def test_active_contract_after_an_early_volume_roll_is_not_rolled_back(self) -> None:
        copper = self.chain("COPPER")
        december = copper[1]
        held = decide_front_month(
            copper,
            date(2026, 11, 25),
            current_token=december.instrument_token,
            front_volume=100,
            next_volume=200,
            volume_streak=0,
        )
        self.assertEqual(held.front.tradingsymbol, "COPPER26DECFUT")
        self.assertEqual(held.action, "hold")
        self.assertEqual(held.next.tradingsymbol, "COPPER26JANFUT")
        no_volume = decide_front_month(
            copper,
            date(2026, 11, 25),
            current_token=december.instrument_token,
        )
        self.assertEqual(no_volume.reason, "hold_active")

        expiry_roll = decide_front_month(
            copper,
            date(2026, 12, 28),
            current_token=december.instrument_token,
        )
        self.assertEqual(expiry_roll.action, "roll")
        self.assertEqual(expiry_roll.reason, "expiry_window")
        self.assertEqual(expiry_roll.front.tradingsymbol, "COPPER26JANFUT")

    def test_missing_volume_resets_the_streak(self) -> None:
        copper = self.chain("COPPER")
        decision = decide_front_month(
            copper,
            date(2026, 11, 25),
            current_token=copper[0].instrument_token,
            volume_streak=1,
        )
        self.assertEqual(decision.action, "hold")
        self.assertEqual(decision.reason, "volume_unavailable")
        self.assertEqual(decision.volume_streak, 0)

    def test_missing_current_contract_rolls_to_the_nearest(self) -> None:
        gold = self.chain("GOLD")
        decision = decide_front_month(gold, TODAY, current_token=999999999)
        self.assertEqual(decision.action, "roll")
        self.assertEqual(decision.reason, "current_contract_missing")
        self.assertEqual(decision.front.tradingsymbol, "GOLD26DECFUT")

    def test_empty_chain_raises(self) -> None:
        with self.assertRaises(InstrumentNotFound):
            decide_front_month([], TODAY)


class RollStateTests(unittest.TestCase):
    def test_atomic_json_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "front_month.json"
            rows = fixture_rows()
            chain = filter_contracts(rows, "GOLD", today=TODAY)
            decision = decide_front_month(chain, TODAY, current_token=None)
            state = load_roll_state(path)
            update_roll_state(state, "gold", decision, now=NOW)
            save_roll_state(path, state)

            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(stored["instruments"]["gold"]["front_symbol"], "GOLD26DECFUT")
            self.assertEqual(list(path.parent.glob("*.tmp")), [])
            loaded = load_roll_state(path)
            self.assertEqual(loaded["instruments"]["gold"]["front_token"], 126774535)

    def test_corrupt_state_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "front_month.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(load_roll_state(path)["instruments"], {})

    def test_missing_state_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_roll_state(Path(tmp) / "missing.json")["instruments"], {})


class CandleAndQuoteParsingTests(unittest.TestCase):
    def test_candle_array_with_ist_offset_and_oi(self) -> None:
        payload = {
            "status": "success",
            "data": {
                "candles": [
                    ["2026-11-18T14:05:00+0530", 128400.0, 128520.0, 128380.0, 128450.0, 212, 14872]
                ]
            },
        }
        candles = parse_candles(payload, token=126774535, interval="5minute")
        self.assertEqual(len(candles), 1)
        candle = candles[0]
        self.assertEqual(candle.ts_utc, parse_utc("2026-11-18T08:35:00Z"))
        self.assertEqual(candle.close, 128450.0)
        self.assertEqual(candle.volume, 212.0)
        self.assertEqual(candle.oi, 14872.0)

    def test_candle_without_oi(self) -> None:
        payload = {
            "status": "success",
            "data": {"candles": [["2026-11-18T14:05:00+0530", 1, 2, 0.5, 1.5, 10]]},
        }
        candle = parse_candles(payload, token=1, interval="5minute")[0]
        self.assertIsNone(candle.oi)

    def test_malformed_candle_fails(self) -> None:
        with self.assertRaises(KiteParseError):
            parse_candles(
                {"status": "success", "data": {"candles": [["bad", 1, 2, 0.5, 1.5, 10]]}},
                token=1,
                interval="5minute",
            )

    def test_quote_payload_parses_ist_timestamp(self) -> None:
        payload = {
            "status": "success",
            "data": {
                "MCX:GOLD26DECFUT": {
                    "instrument_token": 126774535,
                    "timestamp": "2026-11-18 14:05:12",
                    "last_trade_time": "2026-11-18 14:05:10",
                    "last_price": 128450.0,
                    "volume": 18234,
                }
            },
        }
        quotes = parse_quote_payload(payload, endpoint="/quote/ltp")
        quote = quotes["MCX:GOLD26DECFUT"]
        self.assertEqual(quote.last_price, 128450.0)
        self.assertEqual(quote.volume, 18234.0)
        self.assertEqual(quote.timestamp_utc, parse_utc("2026-11-18T08:35:10Z"))

    def test_retry_after_parser(self) -> None:
        self.assertEqual(parse_retry_after("2"), 2.0)
        self.assertEqual(parse_retry_after("1.5"), 1.5)
        self.assertIsNone(parse_retry_after(None))
        self.assertIsNone(parse_retry_after("not-a-number"))


class ClientHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ltp_parses_and_omits_missing_keys(self) -> None:
        transport = FakeTransport(
            json_response(
                {
                    "status": "success",
                    "data": {
                        "MCX:GOLD26DECFUT": {
                            "instrument_token": 126774535,
                            "timestamp": "2026-11-18 14:05:12",
                            "last_price": 128450.0,
                        }
                    },
                }
            )
        )
        client = make_client(self.root, transport)
        quotes = client.ltp(["MCX:GOLD26DECFUT", "MCX:SILVER26DECFUT"])
        self.assertEqual(set(quotes), {"MCX:GOLD26DECFUT"})
        self.assertEqual(len(transport.requests), 1)
        self.assertIn("i=MCX%3AGOLD26DECFUT", transport.requests[0].url)

    def test_auth_header_format(self) -> None:
        transport = FakeTransport(json_response({"status": "success", "data": {}}))
        client = make_client(self.root, transport)
        client.ltp(["MCX:GOLD26DECFUT"])
        self.assertEqual(
            transport.requests[0].headers["Authorization"],
            "token key:token",
        )
        self.assertEqual(transport.requests[0].headers["X-Kite-Version"], "3")

    def test_repr_and_missing_credentials_do_not_leak_values(self) -> None:
        client = make_client(self.root, FakeTransport())
        self.assertIn("redacted", repr(client))
        self.assertNotIn("token", repr(client))

        transport = FakeTransport()
        anonymous = make_client(self.root, transport, api_key=None, access_token=None)
        with self.assertRaises(KiteAuthError) as caught:
            anonymous.ltp(["MCX:GOLD26DECFUT"])
        self.assertNotIn("key", str(caught.exception))
        self.assertNotIn("token", str(caught.exception))

    def test_from_env_reads_only_the_named_variables(self) -> None:
        transport = FakeTransport(json_response({"status": "success", "data": {}}))
        client = KiteClient.from_env(
            {"KITE_API_KEY": "env-key", "KITE_ACCESS_TOKEN": "env-token", "KITE_API_SECRET": "env-secret"},
            transport=transport,
            cache_dir=self.root / "cache",
            state_dir=self.root / "state",
            rate_limit=False,
            sleep=lambda seconds: None,
        )
        self.assertIn("redacted", repr(client))
        self.assertNotIn("env-token", repr(client))
        client.ltp(["MCX:GOLD26DECFUT"])
        self.assertEqual(transport.requests[0].headers["Authorization"], "token env-key:env-token")

    def test_missing_credentials_raise_before_a_request(self) -> None:
        transport = FakeTransport()
        client = make_client(self.root, transport, api_key=None, access_token=None)
        with self.assertRaises(KiteAuthError):
            client.ltp(["MCX:GOLD26DECFUT"])
        self.assertEqual(transport.requests, [])

    def test_401_is_token_expired_and_not_retried(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(response(401, '{"status":"error","message":"Invalid api_key"}'))
        client = make_client(self.root, transport, sleeps=sleeps)
        with self.assertRaises(TokenExpired):
            client.ltp(["MCX:GOLD26DECFUT"])
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(sleeps, [])

    def test_403_is_token_expired(self) -> None:
        transport = FakeTransport(response(403, "Session expired"))
        client = make_client(self.root, transport)
        with self.assertRaises(TokenExpired):
            client.ltp(["MCX:GOLD26DECFUT"])

    def test_429_retry_after_is_honoured(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(
            response(429, "slow down", **{"Retry-After": "2"}),
            json_response({"status": "success", "data": {}}),
        )
        client = make_client(self.root, transport, sleeps=sleeps)
        self.assertEqual(client.ltp(["MCX:GOLD26DECFUT"]), {})
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(sleeps, [2.0])

    def test_429_beyond_the_cap_raises_immediately(self) -> None:
        transport = FakeTransport(response(429, "slow down", **{"Retry-After": "120"}))
        client = make_client(self.root, transport)
        with self.assertRaises(RateLimited) as caught:
            client.ltp(["MCX:GOLD26DECFUT"])
        self.assertEqual(caught.exception.retry_after, 120.0)
        self.assertEqual(len(transport.requests), 1)

    def test_5xx_is_retried_then_succeeds(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(
            response(500, "boom"),
            response(502, "bad gateway"),
            json_response({"status": "success", "data": {}}),
        )
        client = make_client(self.root, transport, sleeps=sleeps)
        client.ltp(["MCX:GOLD26DECFUT"])
        self.assertEqual(len(transport.requests), 3)
        self.assertEqual(len(sleeps), 2)

    def test_4xx_is_not_retried(self) -> None:
        transport = FakeTransport(response(400, '{"status":"error","message":"bad request"}'))
        client = make_client(self.root, transport)
        with self.assertRaises(KiteAPIError) as caught:
            client.ltp(["MCX:GOLD26DECFUT"])
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(len(transport.requests), 1)

    def test_network_failure_becomes_unreachable_after_retries(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(*[TransportError("down") for _ in range(4)])
        client = make_client(self.root, transport, sleeps=sleeps)
        with self.assertRaises(Unreachable):
            client.ltp(["MCX:GOLD26DECFUT"])
        self.assertEqual(len(transport.requests), 4)
        self.assertEqual(len(sleeps), 3)

    def test_historical_parses_candles_and_uses_auth(self) -> None:
        body = {
            "status": "success",
            "data": {
                "candles": [
                    ["2026-11-18T09:00:00+0530", 100.0, 101.0, 99.0, 100.5, 5, 10],
                ]
            },
        }
        transport = FakeTransport(json_response(body))
        client = make_client(self.root, transport)
        candles = client.historical(126774535, parse_utc("2026-11-18T03:00:00Z"), parse_utc("2026-11-18T04:00:00Z"))
        self.assertEqual(len(candles), 1)
        self.assertEqual(candles[0].ts_utc, parse_utc("2026-11-18T03:30:00Z"))
        self.assertIn("/instruments/historical/126774535/5minute", transport.requests[0].url)
        self.assertEqual(transport.requests[0].headers["Authorization"], "token key:token")

    def test_historical_chunks_at_thirty_days(self) -> None:
        empty = json_response({"status": "success", "data": {"candles": []}})
        transport = FakeTransport(empty, empty, empty)
        client = make_client(self.root, transport)
        client.historical(
            1,
            parse_utc("2026-09-01T00:00:00Z"),
            parse_utc("2026-11-01T00:00:00Z"),
        )
        # 61 days -> three 30-day chunks.
        self.assertEqual(len(transport.requests), 3)
        first_query = parse_qs(urlsplit(transport.requests[0].url).query)
        self.assertEqual(first_query["from"], ["2026-09-01 05:30:00"])
        self.assertEqual(first_query["to"], ["2026-10-01 05:30:00"])

    def test_historical_rejects_unknown_interval(self) -> None:
        client = make_client(self.root, FakeTransport())
        with self.assertRaises(ValueError):
            client.historical(1, parse_utc("2026-11-18T03:00:00Z"), parse_utc("2026-11-18T04:00:00Z"), "2minute")

    def test_stock_quote_parse_includes_volume(self) -> None:
        transport = FakeTransport(
            json_response(
                {
                    "status": "success",
                    "data": {
                        "MCX:COPPER26NOVFUT": {
                            "instrument_token": 148130311,
                            "last_price": 850.0,
                            "volume": 1234,
                            "oi": 567,
                        }
                    },
                }
            )
        )
        client = make_client(self.root, transport)
        quote = client.quote(["MCX:COPPER26NOVFUT"])["MCX:COPPER26NOVFUT"]
        self.assertEqual(quote.volume, 1234.0)
        self.assertEqual(quote.oi, 567.0)


class InstrumentDownloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.csv = (FIXTURES / "instruments_MCX.csv").read_bytes()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_download_writes_cache_and_returns_rows(self) -> None:
        transport = FakeTransport(response(200, self.csv, ETag='W/"abc"'))
        client = make_client(self.root, transport)
        dump = client.fetch_instruments(now=NOW)
        self.assertEqual(dump.source, "network")
        self.assertEqual(len(dump.instruments), 18)
        self.assertTrue((self.root / "cache" / "kite_instruments_MCX.csv").is_file())
        self.assertFalse(any(request.headers.get("Authorization") for request in transport.requests))

    def test_fresh_cache_skips_the_network(self) -> None:
        first = FakeTransport(response(200, self.csv, ETag='W/"abc"'))
        make_client(self.root, first).fetch_instruments(now=NOW)
        second = FakeTransport()  # any request would raise AssertionError
        dump = make_client(self.root, second).fetch_instruments(now=NOW)
        self.assertEqual(dump.source, "cache")
        self.assertEqual(second.requests, [])

    def test_304_reuses_the_cache_and_sends_if_none_match(self) -> None:
        transport = FakeTransport(
            response(200, self.csv, ETag='W/"abc"'),
            response(304, b"", ETag='W/"abc"'),
        )
        client = make_client(self.root, transport)
        client.fetch_instruments(now=NOW)
        dump = client.fetch_instruments(now=NOW, force=True)
        self.assertEqual(dump.source, "cache")
        self.assertEqual(transport.requests[1].headers["If-None-Match"], 'W/"abc"')

        # The 304 validated the cache for freshness purposes: a later
        # non-forced call must not hit the network again.
        offline = FakeTransport()
        cached = make_client(self.root, offline).fetch_instruments(now=NOW)
        self.assertEqual(cached.source, "cache")
        self.assertEqual(offline.requests, [])

    def test_network_failure_uses_a_cache_under_48_hours(self) -> None:
        transport = FakeTransport(
            response(200, self.csv, ETag='W/"abc"'),
            *[TransportError("down") for _ in range(4)],
        )
        client = make_client(self.root, transport)
        client.fetch_instruments(now=NOW)
        later = NOW + timedelta(hours=23)
        dump = client.fetch_instruments(now=later)
        self.assertEqual(dump.source, "stale_cache")
        self.assertIn("using cache", dump.warning)

    def test_network_failure_without_cache_is_unreachable(self) -> None:
        transport = FakeTransport(*[TransportError("down") for _ in range(4)])
        client = make_client(self.root, transport)
        with self.assertRaises(Unreachable):
            client.fetch_instruments(now=NOW)

    def test_resolution_does_not_oscillate_after_an_expiry_window_start(self) -> None:
        dump = InstrumentDump(instruments=tuple(fixture_rows()), source="fixture")
        crude = SimpleNamespace(name="crude", kite_symbol="CRUDE_FRONT", enabled=True)
        client = make_client(self.root, FakeTransport())
        state_path = self.root / "roll_state.json"
        first = client.resolve_contracts(
            [crude],
            now=NOW,
            dump=dump,
            include_volume=False,
            state_path=state_path,
        )["crude"]
        self.assertEqual(first.front.tradingsymbol, "CRUDEOIL26DECFUT")
        second = client.resolve_contracts(
            [crude],
            now=NOW,
            dump=dump,
            include_volume=False,
            state_path=state_path,
        )["crude"]
        self.assertEqual(second.front.tradingsymbol, "CRUDEOIL26DECFUT")
        self.assertEqual(second.decision.action, "hold")
        self.assertEqual(second.decision.reason, "hold_active")

    def test_cache_only_requires_a_cache_and_never_calls_the_network(self) -> None:
        transport = FakeTransport()
        client = make_client(self.root, transport)
        with self.assertRaises(KiteError):
            client.fetch_instruments(now=NOW, cache_only=True)
        self.assertEqual(transport.requests, [])

    def test_cache_only_uses_a_stale_cache_with_a_warning(self) -> None:
        transport = FakeTransport(response(200, self.csv, ETag='W/"abc"'))
        client = make_client(self.root, transport)
        client.fetch_instruments(now=NOW)
        later = NOW + timedelta(hours=23)
        dump = client.fetch_instruments(now=later, cache_only=True)
        self.assertEqual(dump.source, "cache")
        self.assertIn("offline mode", dump.warning)
        self.assertEqual(len(transport.requests), 1)

    def test_stock_dump_and_usdinr_monthly(self) -> None:
        all_csv = (FIXTURES / "instruments_all.csv").read_bytes()
        all_rows = parse_instruments_csv(all_csv)
        contract = select_usdinr_contract(all_rows, today=TODAY)
        self.assertIsNotNone(contract)
        assert contract is not None
        self.assertEqual(contract.tradingsymbol, "USDINR26NOVFUT")
        self.assertEqual(contract.exchange, CDS)

    def test_quote_usdinr_returns_a_tick_or_none(self) -> None:
        all_csv = (FIXTURES / "instruments_all.csv").read_bytes()
        success = FakeTransport(
            response(200, all_csv, ETag='W/"all"'),
            json_response(
                {
                    "status": "success",
                    "data": {
                        "CDS:USDINR26NOVFUT": {
                            "instrument_token": 405507,
                            "timestamp": "2026-11-18 14:05:12",
                            "last_price": 88.75,
                        }
                    },
                }
            ),
        )
        client = make_client(self.root, success)
        tick = client.quote_usdinr(now=NOW)
        self.assertIsInstance(tick, Tick)
        assert tick is not None
        self.assertEqual(tick.instrument, "usdinr")
        self.assertEqual(tick.price, 88.75)
        self.assertEqual(tick.source, "kite:USDINR26NOVFUT")

        failure = FakeTransport(*[TransportError("down") for _ in range(4)])
        self.assertIsNone(make_client(self.root / "failure", failure).quote_usdinr(now=NOW))


class UnderlyingMappingTests(unittest.TestCase):
    def test_config_placeholders_map_to_exact_names(self) -> None:
        self.assertEqual(
            underlying_for(SimpleNamespace(name="gold", kite_symbol="GOLD_FRONT")), "GOLD"
        )
        self.assertEqual(
            underlying_for(SimpleNamespace(name="silver", kite_symbol="SILVER_FRONT")), "SILVER"
        )
        self.assertEqual(
            underlying_for(SimpleNamespace(name="copper", kite_symbol="COPPER_FRONT")), "COPPER"
        )
        self.assertEqual(
            underlying_for(SimpleNamespace(name="crude", kite_symbol="CRUDE_FRONT")), "CRUDEOIL"
        )

    def test_explicit_underlying_wins(self) -> None:
        config = SimpleNamespace(name="crude", kite_symbol="CRUDE_FRONT", kite_underlying="CRUDEOIL")
        self.assertEqual(underlying_for(config), "CRUDEOIL")


class KiteProviderAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = load_config(
            support.write_config(self.root, support.config_dict()),
            load_env=False,
        )
        rows = fixture_rows()
        self.chain = filter_contracts(rows, "GOLD", today=TODAY)
        self.resolution = FrontMonthResolution(
            instrument="gold",
            underlying="GOLD",
            front=self.chain[0],
            next=self.chain[1],
            decision=None,
            dump_source="provided",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _provider(self, candles: dict[int, list[KiteCandle]]):
        resolution = self.resolution

        class FakeClient:
            def __init__(self) -> None:
                self.historical_calls: list[tuple] = []
                self.ltp_calls: list[list[str]] = []

            def resolve_contracts(self, instruments, *, now=None, include_volume=False, state_path=None):
                return {"gold": resolution}

            def historical(self, token, from_utc, to_utc, interval):
                self.historical_calls.append((token, from_utc, to_utc, interval))
                return list(candles.get(token, []))

            def ltp(self, keys):
                self.ltp_calls.append(list(keys))
                return {
                    key: Quote(
                        key=key,
                        instrument_token=1,
                        last_price=60000.0,
                        timestamp_utc=NOW,
                    )
                    for key in keys
                }

            def quote_usdinr(self, now=None):
                return None

        client = FakeClient()
        provider = KiteProvider(
            api_key="k",
            access_token="t",
            config=self.config,
            client=client,
            clock=lambda: NOW,
            state_dir=self.root / "state",
        )
        return provider, client

    def test_latest_ticks_uses_the_resolved_front_contract(self) -> None:
        provider, client = self._provider({})
        ticks = provider.latest_ticks(["gold"])
        self.assertEqual(len(ticks), 1)
        self.assertEqual(ticks[0].instrument, "gold")
        self.assertEqual(ticks[0].price, 60000.0)
        self.assertEqual(ticks[0].source, "kite:GOLD26DECFUT")
        self.assertEqual(client.ltp_calls, [["MCX:GOLD26DECFUT"]])

    def test_bars_are_session_filtered_and_tagged_with_the_contract(self) -> None:
        in_session = KiteCandle(
            ts_utc=parse_utc("2026-11-18T04:00:00Z"),
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.5,
            volume=5.0,
        )
        at_close = KiteCandle(
            ts_utc=parse_utc("2026-11-18T18:00:00Z"),
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.5,
            volume=5.0,
        )
        provider, client = self._provider({126774535: [in_session, at_close]})
        bars = provider.bars(
            "gold",
            start_utc=parse_utc("2026-11-18T03:30:00Z"),
            end_utc=parse_utc("2026-11-18T18:30:00Z"),
            interval_minutes=5,
        )
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0].ts_utc, in_session.ts_utc)
        self.assertEqual(bars[0].source, "kite:GOLD26DECFUT")
        self.assertEqual(client.historical_calls[0][3], "5minute")

    def test_bars_by_contract_fetches_front_and_next(self) -> None:
        candle = KiteCandle(
            ts_utc=parse_utc("2026-11-18T04:00:00Z"),
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.5,
            volume=5.0,
        )
        provider, client = self._provider(
            {126774535: [candle], 126774536: [candle]}
        )
        grouped = provider.bars_by_contract(
            "gold",
            start_utc=parse_utc("2026-11-18T03:30:00Z"),
            end_utc=parse_utc("2026-11-18T05:00:00Z"),
        )
        self.assertEqual(set(grouped), {"kite:GOLD26DECFUT", "kite:GOLD27FEBFUT"})
        self.assertEqual({call[0] for call in client.historical_calls}, {126774535, 126774536})

    def test_quote_usdinr_is_none_when_the_client_has_none(self) -> None:
        provider, _ = self._provider({})
        self.assertIsNone(provider.quote_usdinr())


if __name__ == "__main__":
    unittest.main()
