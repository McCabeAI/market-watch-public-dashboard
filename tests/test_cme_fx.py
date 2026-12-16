"""Offline tests for CME FX futures settlements and the IMM roll.

The fixtures are synthetic: they reproduce the live CME settlements payload
shape (same keys as tests/fixtures/cme_esr) with plausible prices, because the
CME endpoint could not be reached from the environment that wrote them.
"""

from __future__ import annotations

import csv
import json
import os
import tempfile
import unittest
from unittest import mock
from datetime import date, datetime, timezone
from pathlib import Path

from scripts.rates import cme_fx
from scripts.rates.cme_fx import (
    PRODUCTS,
    acquire_currency,
    append_history,
    collect_fx_futures,
    compute_roll,
    last_trade_date,
    parse_settlements,
    settlements_url,
)
from scripts.undertow_sources import collect as C

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cme_fx"
SESSION = date(2026, 12, 15)
BODIES = {
    ccy: (FIXTURES / f"settlement_final_{PRODUCTS[ccy]['product']}_2026-12-15_synthetic.json").read_text()
    for ccy in ("EUR", "JPY", "CAD")
}


def _parse(ccy: str, body: str | None = None, session: date = SESSION) -> list[dict]:
    return parse_settlements(body or BODIES[ccy], currency=ccy, session_date=session, source_url="https://example.test")


def _fake_fetch(bodies_by_product_id: dict[str, str]):
    calls: list[str] = []

    def fetch(url: str, **_kw) -> bytes:
        calls.append(url)
        pid = url.rsplit("/Settlements/", 1)[1].split("/")[0]
        trade = url.split("tradeDate=")[1].split("&")[0]
        body = bodies_by_product_id.get(pid)
        if body is None or trade != "12/15/2026":
            raise OSError("HTTP Error 404")
        return body.encode()

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


class ContractCalendarTests(unittest.TestCase):
    def test_last_trade_two_business_days_before_imm(self) -> None:
        # March 2027 IMM date is Wednesday 17 March; 6E/6J stop on Monday 15 March.
        self.assertEqual(last_trade_date("EUR", "2027-03"), date(2027, 3, 15))
        self.assertEqual(last_trade_date("JPY", "2026-12"), date(2026, 12, 14))

    def test_cad_last_trade_one_business_day_before_imm(self) -> None:
        self.assertEqual(last_trade_date("CAD", "2027-03"), date(2027, 3, 16))
        self.assertEqual(last_trade_date("CAD", "2026-12"), date(2026, 12, 15))

    def test_url_uses_product_id(self) -> None:
        self.assertEqual(
            settlements_url("JPY", SESSION),
            "https://www.cmegroup.com/CmeWS/mvc/Settlements/Futures/Settlements/69/FUT"
            "?tradeDate=12/15/2026&strategy=DEFAULT&pageSize=500",
        )
        self.assertEqual(
            {c: p["product_id"] for c, p in PRODUCTS.items()},
            {"EUR": "58", "JPY": "69", "GBP": "42", "CHF": "86", "CAD": "48", "AUD": "37", "NZD": "78"},
        )


class ParseTests(unittest.TestCase):
    def test_quarterly_only_with_fields(self) -> None:
        rows = _parse("EUR")
        self.assertEqual([r["code"] for r in rows], ["6EH7", "6EM7", "6EU7", "6EZ7"])
        front = rows[0]
        self.assertEqual(front["named_month"], "2027-03")
        self.assertEqual(front["month_label"], "MAR 2027")
        self.assertEqual(front["settlement"], 1.1785)
        self.assertEqual(front["volume"], 184512)
        self.assertEqual(front["open_interest"], 702331)
        self.assertEqual(front["last_trade_date"], "2027-03-15")
        self.assertEqual(front["value_date"], "2027-03-17")
        self.assertTrue(front["trade_date_verified"])
        self.assertEqual(front["mark_kind"], "official_settlement")

    def test_contract_on_its_last_trade_day_is_kept(self) -> None:
        rows = _parse("CAD")
        self.assertEqual(rows[0]["code"], "6CZ6")
        self.assertEqual(rows[0]["last_trade_date"], "2026-12-15")

    def test_trade_date_mismatch_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "does not match"):
            _parse("EUR", session=date(2026, 12, 14))

    def test_non_final_rejected(self) -> None:
        payload = json.loads(BODIES["EUR"])
        payload["reportType"] = "Preliminary"
        with self.assertRaisesRegex(ValueError, "non-final"):
            _parse("EUR", json.dumps(payload))

    def test_wrong_product_header_rejected(self) -> None:
        payload = json.loads(BODIES["EUR"])
        payload["dsHeader"] = "E-mini Euro FX Futures"
        with self.assertRaisesRegex(ValueError, "dsHeader"):
            _parse("EUR", json.dumps(payload))
        with self.assertRaisesRegex(ValueError, "dsHeader"):
            _parse("JPY", BODIES["EUR"])

    def test_update_time_contradiction_rejected(self) -> None:
        payload = json.loads(BODIES["EUR"])
        payload["updateTime"] = "Monday, 14 Dec 2026 06:30 PM"
        with self.assertRaisesRegex(ValueError, "contradicts"):
            _parse("EUR", json.dumps(payload))

    def test_price_outside_quote_range_rejected(self) -> None:
        payload = json.loads(BODIES["JPY"])
        payload["settlements"][0]["settle"] = "66.450"
        with self.assertRaisesRegex(ValueError, "outside"):
            _parse("JPY", json.dumps(payload))


class RollTests(unittest.TestCase):
    def test_non_inverted_pair_sign(self) -> None:
        roll = compute_roll("EUR", _parse("EUR"), SESSION)
        self.assertEqual(roll["rule"], "front_to_next")
        self.assertEqual(roll["pair_used"], ["6EH7", "6EM7"])
        self.assertEqual(roll["days"], 91)  # 17 Mar 2027 to 16 Jun 2027
        self.assertAlmostEqual(roll["points_futures"], 0.0057, places=10)
        # EURUSD: futures terms are market terms; +57 pips when USD yields more.
        self.assertAlmostEqual(roll["pair_forward_points"], 57.0, places=4)
        expected_gap = (1.1842 / 1.1785 - 1) * 360 / 91 * 100
        self.assertAlmostEqual(roll["implied_rate_gap_pct"], expected_gap, places=6)
        self.assertGreater(roll["implied_rate_gap_pct"], 0)
        self.assertEqual(roll["implied_rate_gap_sign"], "USD minus foreign")

    def test_inverted_pair_sign(self) -> None:
        roll = compute_roll("JPY", _parse("JPY"), SESSION)
        self.assertEqual(roll["pair"], "USDJPY")
        self.assertGreater(roll["points_futures"], 0)
        # USDJPY = 1/F; USD yielding more gives negative USDJPY forward points.
        self.assertAlmostEqual(roll["pair_front_outright"], 1 / 0.006645, places=6)
        self.assertAlmostEqual(roll["pair_forward_points"], (1 / 0.0066985 - 1 / 0.006645) / 0.01, places=3)
        self.assertLess(roll["pair_forward_points"], 0)
        self.assertAlmostEqual(roll["pair_forward_points"], -120.19, places=1)
        # Rate gap is the same in futures or pair terms and positive (USD above JPY).
        pair_gap = (roll["pair_front_outright"] / roll["pair_next_outright"] - 1) * 360 / roll["days"] * 100
        self.assertAlmostEqual(roll["implied_rate_gap_pct"], pair_gap, places=5)
        self.assertGreater(roll["implied_rate_gap_pct"], 0)

    def test_front_near_expiry_switches_to_next_pair(self) -> None:
        roll = compute_roll("CAD", _parse("CAD"), SESSION)
        self.assertEqual(roll["rule"], "next_to_following")
        self.assertEqual(roll["pair_used"], ["6CH7", "6CM7"])
        self.assertIn("6CZ6 is 0 business days from last trade", roll["switch_reason"])
        self.assertLess(roll["pair_forward_points"], 0)  # USDCAD inverted

    def test_switch_window_boundary(self) -> None:
        rows = _parse("EUR")
        # Last trade Mon 15 Mar 2027: 5 business days after Mon 8 Mar, 6 after Fri 5 Mar.
        self.assertEqual(compute_roll("EUR", rows, date(2027, 3, 8))["rule"], "next_to_following")
        self.assertEqual(compute_roll("EUR", rows, date(2027, 3, 5))["rule"], "front_to_next")

    def test_zero_volume_front_switches(self) -> None:
        rows = _parse("EUR")
        rows[0]["volume"] = 0
        roll = compute_roll("EUR", rows, SESSION)
        self.assertEqual(roll["pair_used"], ["6EM7", "6EU7"])
        self.assertIn("zero volume", roll["switch_reason"])
        rows[0]["volume"] = None  # not reported is not zero
        self.assertEqual(compute_roll("EUR", rows, SESSION)["rule"], "front_to_next")

    def test_roll_unavailable_without_two_contracts(self) -> None:
        rows = _parse("EUR")[:1]
        self.assertEqual(compute_roll("EUR", rows, SESSION)["status"], "unavailable")


class AcquireTests(unittest.TestCase):
    NOW = datetime(2026, 12, 16, 1, 0, tzinfo=timezone.utc)  # 20:00 New York on 15 Dec

    def test_currency_block_and_freshness(self) -> None:
        fetch = _fake_fetch({"69": BODIES["JPY"]})
        block = acquire_currency(fetch, "JPY", today=SESSION, now=self.NOW)
        self.assertEqual(block["status"], "ok")
        self.assertEqual(block["freshness"], "fresh")
        self.assertEqual(block["session_date"], "2026-12-15")
        self.assertTrue(block["inverted"])
        self.assertEqual(block["futures_quote"], "USD per JPY")
        self.assertEqual(block["roll"]["pair_used"], ["6JH7", "6JM7"])
        self.assertEqual([c["roll_leg"] for c in block["contracts"]], ["front", "next", "", ""])
        self.assertTrue(all(c["freshness"] == "fresh" for c in block["contracts"]))

    def test_unavailable_is_reported_not_filled(self) -> None:
        fetch = _fake_fetch({})
        block = acquire_currency(fetch, "GBP", today=SESSION, now=self.NOW)
        self.assertEqual(block["status"], "unavailable")
        self.assertEqual(block["contracts"], [])
        self.assertIn("no verified CME 6B settlement", block["error"])
        # weekdays only in the 8-day lookback: 15, 14, 11, 10, 9, 8 Dec
        self.assertEqual(len(fetch.calls), 6)

    def test_collect_block_partial(self) -> None:
        fetch = _fake_fetch({"58": BODIES["EUR"], "69": BODIES["JPY"], "48": BODIES["CAD"]})
        block = collect_fx_futures(fetch, today=SESSION, now=self.NOW)
        self.assertEqual(block["status"], "partial")
        self.assertEqual(block["session_date"], "2026-12-15")
        self.assertEqual(block["unavailable"], ["AUD", "CHF", "GBP", "NZD"])
        self.assertEqual(set(block["currencies"]), set(PRODUCTS))
        json.dumps(block)  # serialisable into market state


class MatchedCarryTests(unittest.TestCase):
    def setUp(self) -> None:
        fetch = _fake_fetch({PRODUCTS[c]["product_id"]: body for c, body in BODIES.items()})
        self.payload = collect_fx_futures(fetch, today=SESSION, now=AcquireTests.NOW)

    def test_missing_quarter_is_rejected(self) -> None:
        rows = _parse("EUR")
        self.assertEqual(compute_roll("EUR", [rows[0], rows[2]], SESSION)["status"], "unavailable")

    def test_cross_uses_correctly_matched_inverted_and_direct_legs(self) -> None:
        pairs = cme_fx.carry_pairs(self.payload, pairs=("EURCAD", "CADEUR"))
        window = pairs["EURCAD"]["forward_windows"][0]
        self.assertEqual(window["start_value_date"], "2027-03-17")
        self.assertEqual(window["end_value_date"], "2027-06-16")
        self.assertAlmostEqual(window["start_outright"], 1.1785 / _parse("CAD")[1]["settlement"])
        self.assertAlmostEqual(window["long_base_carry_pct"],
                               -pairs["CADEUR"]["forward_windows"][0]["long_base_carry_pct"])
        self.assertIsNotNone(pairs["EURCAD"]["forward_carry_slope_bps"])
        self.assertEqual(pairs["EURCAD"]["spot_carry"]["status"], "unavailable")

    def test_cross_fails_on_different_session_or_missing_quarter(self) -> None:
        leg = self.payload["currencies"]["CAD"]
        leg["session_date"] = "2026-12-14"
        rejected = cme_fx.carry_pairs(self.payload, pairs=("EURCAD",))
        self.assertEqual(rejected["EURCAD"]["status"], "unavailable")
        leg["session_date"] = "2026-12-15"
        leg["contracts"] = [row for row in leg["contracts"] if row["named_month"] != "2027-06"]
        rejected = cme_fx.carry_pairs(self.payload, pairs=("EURCAD",))
        self.assertEqual(rejected["EURCAD"]["forward_windows"], [])

    def test_spot_requires_matching_intraday_fix_and_actual_value_date(self) -> None:
        valid = {
            "mark_time": "2026-12-15T14:00:00-06:00", "source": "matched fixture",
            "value_date": "2026-12-16", "outright": 1.47,
        }
        accepted = cme_fx.carry_pairs(self.payload, pairs=("USDCAD",), spots={"USDCAD": valid})
        spot = accepted["USDCAD"]["spot_carry"]
        self.assertEqual(spot["status"], "ok")
        self.assertEqual(spot["start_value_date"], "2026-12-16")
        self.assertEqual(spot["end_value_date"], "2027-03-17")
        self.assertGreater(spot["long_base_carry_pct"], 0)
        early = {**valid, "mark_time": "2026-12-15T14:10:00+01:00"}
        rejected = cme_fx.carry_pairs(self.payload, pairs=("USDCAD",), spots={"USDCAD": early})
        self.assertEqual(rejected["USDCAD"]["spot_carry"]["status"], "unavailable")


class HistoryTests(unittest.TestCase):
    def test_append_only_history(self) -> None:
        fetch = _fake_fetch({"58": BODIES["EUR"], "69": BODIES["JPY"]})
        payload = collect_fx_futures(fetch, today=SESSION, now=AcquireTests.NOW, currencies=("EUR", "JPY"))
        with tempfile.TemporaryDirectory() as out:
            path = os.path.join(out, "fx", "cme_fx_futures.csv")
            status = append_history(path, payload)
            self.assertEqual(status, "written")
            with open(path, newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 8)
            self.assertEqual(tuple(rows[0]), cme_fx.HISTORY_HEADER)
            eur_front = next(r for r in rows if r["contract"] == "6EH7")
            self.assertEqual(eur_front["roll_leg"], "front")
            self.assertEqual(eur_front["session_date"], "2026-12-15")
            original = Path(path).read_bytes()
            calls_before = len(fetch.calls)
            self.assertEqual(append_history(path, payload), "unchanged")
            self.assertEqual(len(fetch.calls), calls_before)
            self.assertEqual(Path(path).read_bytes(), original)

    def test_no_data_is_failed_not_written(self) -> None:
        with tempfile.TemporaryDirectory() as out:
            path = os.path.join(out, "cme_fx_futures.csv")
            status = append_history(path, {"currencies": {}})
            self.assertTrue(status.startswith("failed"))
            self.assertFalse(os.path.exists(path))

    def test_catalog_entry_requires_shared_packet(self) -> None:
        entry = next(e for e in C.load_catalog() if e["path"] == "fx/cme_fx_futures.csv")
        self.assertEqual(entry["kind"], "cme_fx_futures")
        self.assertEqual(entry["cadence"], "daily")
        fetch = _fake_fetch({"58": BODIES["EUR"]})
        payload = collect_fx_futures(fetch, today=SESSION, now=AcquireTests.NOW, currencies=("EUR",))
        with tempfile.TemporaryDirectory() as out:
            shared = Path(out, "shared.json")
            with mock.patch.dict(os.environ, {cme_fx.STAGED_SETTLEMENTS_ENV: str(shared)}):
                initial = C.collect_files(out, "daily", only="fx/cme_fx", get=fetch, pause=0)
                self.assertTrue(initial[entry["path"]].startswith("failed"))
                shared.write_text(json.dumps(payload))
                calls_before = len(fetch.calls)
                report = C.collect_files(out, "daily", only="fx/cme_fx", get=fetch, pause=0)
                self.assertEqual(report, {entry["path"]: "written"})
                self.assertEqual(len(fetch.calls), calls_before)

if __name__ == "__main__":
    unittest.main()
