"""ASX bond-futures bridge for the weekly RBA F2 Australian yields."""

from __future__ import annotations

import unittest
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from unittest import mock

from scripts.asx_bond_futures import bridge_au_rates, parse_bond_futures
from scripts.asx_eod import ASX_EOD_TEMPLATE, SYDNEY
from scripts.market_state import G10, RBA_URL, build_snapshot, fetch_au_rates, rate_metrics, validate_snapshot


def _page(
    day: date,
    yt: list[tuple[str, str, str, str]],
    xt: list[tuple[str, str, str, str]],
    *,
    generated: datetime | None = None,
) -> bytes:
    """A trimmed copy of the ASX EOD report layout: expiry, open/high/low/last, sett, sett chg, op int, ..."""

    def block(code: str, title: str, rows) -> str:
        body = "".join(
            f"<tr><td>{exp}</td><td>-</td><td>-</td><td>-</td><td>{sett}</td><td>{sett}</td>"
            f"<td>{chg}</td><td>{oi}</td><td>0</td><td>10</td></tr>"
            for exp, sett, chg, oi in rows
        )
        return (
            f"<table><tr><td>{code} - {title} (100 minus yield % p.a.)</td></tr>"
            "<tr><td>Expiry</td><td>Open</td><td>High</td>"
            f"<td>Low</td><td>Last</td><td>Sett</td><td>Sett Chg</td><td>Op Int</td><td>Op Int Chg</td>"
            f"<td>Volume</td></tr>{body}</table><a>Click here to view settlement price and volume graph</a>"
        )

    head = f"<h1>ASX Futures End of Day Data - Futures Day Traded at close of trade date {day:%d/%m/%y}</h1>"
    generated = generated or datetime.combine(day + timedelta(days=1), datetime.min.time()).replace(hour=5)
    publication = f"<p>Report Generation Time: {generated:%a, %d %b %Y %H:%M:%S}</p>"
    return (head + publication + block("YT", "3 Year Bonds", yt) + block("XT", "10 Year Bonds", xt)).encode()


F2 = {
    "2Y": {date(2026, 12, 8): 4.553, date(2026, 12, 9): 4.545},
    "5Y": {date(2026, 12, 8): 4.459, date(2026, 12, 9): 4.442},
    "10Y": {date(2026, 12, 8): 4.788, date(2026, 12, 9): 4.762},
}


class AsxBondFuturesTests(unittest.TestCase):
    def _fetcher(self, pages: dict[date, bytes]):
        by_url = {ASX_EOD_TEMPLATE.format(yymmdd=d.strftime("%y%m%d")): p for d, p in pages.items()}

        def fetch(url: str) -> bytes:
            if url not in by_url:
                raise RuntimeError("HTTP 404")
            return by_url[url]

        return fetch

    def test_f2_cash_freshness_is_independent_of_futures_and_other_markets(self):
        today = date(2026, 12, 28)
        days = [today - timedelta(days=i) for i in range(45)]
        daily = {d: 4.0 for d in days}
        fx = {a + b: dict(daily) for i, a in enumerate(G10) for b in G10[i + 1:]}
        with ExitStack() as stack:
            for name, extra in (("us", "30Y"), ("ca", "LONG"), ("nz", None), ("ea_bund", "30Y"),
                                ("jp_jgb", "30Y")):
                rates = {t: daily for t in ("2Y", "5Y", "10Y", extra) if t}
                stack.enter_context(mock.patch("scripts.market_state.fetch_" + name + "_rates", return_value=rates))
            stack.enter_context(mock.patch("scripts.market_state.fetch_fx", return_value=fx))
            for age, status in ((8, "ok"), (9, "stale"), (12, "stale"), (22, "unavailable")):
                def fetch(*args, bridge, **kwargs):
                    bridge.update(evidence_class="proxy", trade_eligible=False, bridged_dates=[today.isoformat()])
                    # A later isolated tenor must not hide a stale common curve.
                    return {"2Y": daily, "5Y": {d: 4.1 for d in days[age:]}, "10Y": {d: 4.2 for d in days[age:]}}
                with self.subTest(age=age), mock.patch("scripts.market_state.fetch_au_rates", side_effect=fetch):
                    result = build_snapshot(today=today, include_cross_assets=False)
                    validate_snapshot(result)
                    block, source = result["rates"]["AU"], result["sources"]["AU_rates"]
                    self.assertEqual(block["status"], status)
                    self.assertEqual(source["status"], status)
                    self.assertEqual(result["rates"]["US"]["status"], "ok")
                    if status == "unavailable":
                        self.assertIn("AU_rates", result["unavailable_sources"])
                        continue
                    self.assertEqual(block["age_days"], age)
                    self.assertEqual(source["observation_date"], days[age].isoformat())
                    self.assertEqual(block["tenors"]["10Y"]["value"], 4.2)
                    self.assertEqual("AU_rates" in result["preflight_stale_sources"], status == "stale")
                    self.assertEqual(result["preflight_status"], status)
                    if status == "stale":
                        self.assertIn(days[age].isoformat(), source["note"])
                        self.assertIn("AU_rates", result["stale_sources"])

    def test_parse_picks_most_held_contract_and_signs_yield_change(self) -> None:
        page = _page(
            date(2026, 12, 10),
            [("Dec 2026", "95.580", "-", "863,844"), ("Mar 2027", "95.635", "0.020", "1,135,601")],
            [("Dec 2026", "95.250", "0.015", "900,000"), ("Mar 2027", "95.260", "0.025", "1,242,050")],
        )
        day, legs = parse_bond_futures(page.decode())
        self.assertEqual(day, date(2026, 12, 10))
        self.assertEqual(legs["YT"]["expiry"], "Mar 2027")
        self.assertAlmostEqual(legs["YT"]["yield_change"], -0.02)  # price up = yield down
        self.assertAlmostEqual(legs["XT"]["yield_change"], -0.025)

    def test_unchanged_settlement_is_zero(self) -> None:
        page = _page(date(2026, 12, 10), [("Mar 2027", "95.635", "-", "10")], [("Mar 2027", "95.26", "-", "10")])
        _, legs = parse_bond_futures(page.decode())
        self.assertEqual(legs["YT"]["yield_change"], 0.0)
        self.assertEqual(legs["XT"]["yield_change"], 0.0)

    def _bridge(self, pages, *, f2=F2, end=date(2026, 12, 15), as_of=None):
        return bridge_au_rates(
            f2, end, self._fetcher(pages),
            as_of=as_of or datetime(2026, 12, 16, 7, tzinfo=SYDNEY),
        )

    def test_bridge_chains_fixed_expiries_as_separate_proxy(self) -> None:
        pages = {
            date(2026, 12, 10): _page(
                date(2026, 12, 10), [("Mar 2027", "95.635", "-", "9")],
                [("Mar 2027", "95.26", "0.025", "9")],
            ),
            date(2026, 12, 11): _page(
                date(2026, 12, 11),
                [("Jun 2027", "97.0", "1.0", "99"), ("Mar 2027", "95.665", "0.030", "9")],
                [("Mar 2027", "95.31", "0.050", "9")],
            ),
            date(2026, 12, 14): _page(
                date(2026, 12, 14), [("Mar 2027", "95.695", "0.030", "9")],
                [("Mar 2027", "95.325", "0.015", "9")],
            ),
        }
        proxy = self._bridge(pages)
        self.assertEqual(proxy["evidence_class"], "proxy")
        self.assertFalse(proxy["trade_eligible"])
        self.assertEqual(proxy["f2_last_observation"], "2026-12-09")
        self.assertEqual(proxy["bridged_dates"], ["2026-12-10", "2026-12-11", "2026-12-14"])
        self.assertEqual(proxy["contracts"]["2026-12-11"]["YT"], "Mar 2027")
        self.assertEqual(proxy["source_reports"]["2026-12-11"]["report_generated_at"],
                         "2026-12-12T05:00:00+11:00")
        self.assertIn("stopped", proxy)
        self.assertAlmostEqual(proxy["series"]["2Y"]["2026-12-14"], 4.545 - 0.03 - 0.03)
        self.assertAlmostEqual(proxy["series"]["10Y"]["2026-12-14"], 4.762 - 0.025 - 0.05 - 0.015)
        self.assertAlmostEqual(proxy["series"]["5Y"]["2026-12-11"], 4.442 - 0.0125 - 0.04)
        self.assertNotIn("2026-12-09", proxy["series"]["2Y"])

    def test_bridge_stops_at_first_missing_day_and_never_skips(self) -> None:
        day = date(2026, 12, 11)
        pages = {day: _page(day, [("Mar 2027", "95.665", "0.030", "9")],
                            [("Mar 2027", "95.31", "0.050", "9")])}
        proxy = self._bridge(pages)
        self.assertEqual(proxy["bridged_dates"], [])
        self.assertEqual(proxy["series"]["2Y"], {})

    def test_page_for_another_day_is_rejected(self) -> None:
        stale = _page(date(2026, 12, 9), [("Mar 2027", "95.6", "0.010", "9")],
                      [("Mar 2027", "95.2", "0.010", "9")])
        proxy = self._bridge({date(2026, 12, 10): stale})
        self.assertEqual(proxy["bridged_dates"], [])
        self.assertIn("2026-12-09", proxy["stopped"])

    def test_no_fetch_when_f2_is_current_or_asx_report_is_not_due(self) -> None:
        fetch = mock.Mock()
        for end, cutoff in (
            (date(2026, 12, 9), datetime(2026, 12, 11, 7, tzinfo=SYDNEY)),
            (date(2026, 12, 11), datetime(2026, 12, 11, 5, 59, tzinfo=SYDNEY)),
        ):
            proxy = bridge_au_rates(F2, end, fetch, as_of=cutoff)
            self.assertEqual(proxy["bridged_dates"], [])
        fetch.assert_not_called()

    def test_future_report_timestamp_is_rejected(self) -> None:
        day = date(2026, 12, 10)
        report_time = datetime(2026, 12, 11, 7, tzinfo=SYDNEY)
        legs = [("Mar 2027", "95.6", "0.010", "9")]
        proxy = self._bridge(
            {day: _page(day, legs, legs, generated=report_time)},
            as_of=report_time - timedelta(minutes=10),
        )
        self.assertEqual(proxy["bridged_dates"], [])
        self.assertIn("generation time", proxy["stopped"])

    def test_expiry_loss_or_inconsistent_settlement_stops_the_chain(self) -> None:
        day1, day2 = date(2026, 12, 10), date(2026, 12, 11)
        legs = [("Mar 2027", "95.6", "0.010", "9")]
        for yt, reason in (
            ([("Jun 2027", "95.6", "-", "9")], "expiries"),
            ([("Mar 2027", "95.7", "0.010", "9")], "settlement changes"),
        ):
            with self.subTest(reason=reason):
                proxy = self._bridge({day1: _page(day1, legs, legs), day2: _page(day2, yt, legs)})
                self.assertEqual(proxy["bridged_dates"], ["2026-12-10"])
                self.assertIn(reason, proxy["stopped"])

    def test_partial_rba_publication_skips_proxy(self) -> None:
        f2 = {**F2, "2Y": {**F2["2Y"], date(2026, 12, 10): 4.5}}
        proxy = self._bridge({}, f2=f2)
        self.assertIn("skipped", proxy)
        self.assertNotIn("stopped", proxy)

    def test_au_fetch_returns_official_values_with_proxy_out_of_band(self) -> None:
        day = date(2026, 12, 10)
        legs = [("Mar 2027", "95.6", "0.010", "9")]
        url = ASX_EOD_TEMPLATE.format(yymmdd="261210")

        def fetch(source, **kwargs):
            return {RBA_URL: b"F2", url: _page(day, legs, legs)}[source]

        proxy = {}
        with mock.patch("scripts.market_state.fetch_bytes", side_effect=fetch), mock.patch(
            "scripts.market_state.parse_rba_csv", return_value=F2,
        ), mock.patch("scripts.market_state.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 11, 7, tzinfo=SYDNEY)
            official = fetch_au_rates(date(2026, 12, 1), date(2026, 12, 11), bridge=proxy)

        self.assertEqual(official, F2)
        self.assertEqual(rate_metrics(official["2Y"])["as_of"], "2026-12-09")
        self.assertEqual(proxy["series"]["2Y"]["2026-12-10"], 4.535)

    def test_historical_cutoff_excludes_newer_f2_vintage(self) -> None:
        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 15, 7, tzinfo=SYDNEY).astimezone(tz)

        proxy = {}
        with mock.patch(
            "scripts.market_state.fetch_bytes", return_value=b"Publication date,11-Dec-2026",
        ) as fetch, mock.patch(
            "scripts.market_state.parse_rba_csv", return_value=F2,
        ), mock.patch("scripts.market_state.datetime", FixedClock):
            official = fetch_au_rates(
                date(2026, 12, 1), date(2026, 12, 12), bridge=proxy,
                as_of=datetime(2026, 12, 11, 7, tzinfo=SYDNEY),
            )
        fetch.assert_called_once_with(RBA_URL)
        self.assertEqual(official, F2)
        self.assertIn("vintage", proxy["skipped"])

    def test_proxy_exception_preserves_official_fetch(self) -> None:
        proxy = {}
        with mock.patch("scripts.market_state.fetch_bytes", return_value=b"F2"), mock.patch(
            "scripts.market_state.parse_rba_csv", return_value=F2,
        ), mock.patch("scripts.asx_bond_futures.bridge_au_rates", side_effect=ValueError("unexpected report")):
            official = fetch_au_rates(date(2026, 12, 1), date(2026, 12, 11), bridge=proxy)
        self.assertEqual(official, F2)
        self.assertFalse(proxy["trade_eligible"])
        self.assertEqual(proxy["error"], "unexpected report")


if __name__ == "__main__":
    unittest.main()
