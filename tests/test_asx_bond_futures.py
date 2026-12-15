"""ASX bond-futures bridge for the weekly RBA F2 Australian yields."""

from __future__ import annotations

import unittest
from datetime import date

from scripts.asx_bond_futures import bridge_au_rates, parse_bond_futures
from scripts.asx_eod import ASX_EOD_TEMPLATE


def _page(day: date, yt: list[tuple[str, str, str, str]], xt: list[tuple[str, str, str, str]]) -> bytes:
    """A trimmed copy of the ASX EOD report layout: expiry, open/high/low/last, sett, sett chg, op int, ..."""

    def block(code: str, title: str, rows) -> str:
        body = "".join(
            f"<tr><td>{exp}</td><td>-</td><td>-</td><td>-</td><td>{sett}</td><td>{sett}</td>"
            f"<td>{chg}</td><td>{oi}</td><td>0</td><td>10</td></tr>"
            for exp, sett, chg, oi in rows
        )
        return (
            f"<p>{code} - {title} (100 minus yield % p.a.)</p><table><tr><td>Expiry</td><td>Open</td><td>High</td>"
            f"<td>Low</td><td>Last</td><td>Sett</td><td>Sett Chg</td><td>Op Int</td><td>Op Int Chg</td>"
            f"<td>Volume</td></tr>{body}</table><a>Click here to view settlement price and volume graph</a>"
        )

    head = f"<h1>ASX Futures End of Day Data - Futures Day Traded at close of trade date {day:%d/%m/%y}</h1>"
    return (head + block("YT", "3 Year Bonds", yt) + block("XT", "10 Year Bonds", xt)).encode()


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

    def test_bridge_chains_changes_from_last_f2_level(self) -> None:
        pages = {
            date(2026, 12, 10): _page(date(2026, 12, 10), [("Mar 2027", "95.635", "-", "9")], [("Mar 2027", "95.26", "0.025", "9")]),
            date(2026, 12, 11): _page(date(2026, 12, 11), [("Mar 2027", "95.665", "0.030", "9")], [("Mar 2027", "95.31", "0.050", "9")]),
            date(2026, 12, 14): _page(date(2026, 12, 14), [("Mar 2027", "95.695", "0.030", "9")], [("Mar 2027", "95.325", "0.015", "9")]),
        }
        out, prov = bridge_au_rates(F2, date(2026, 12, 15), self._fetcher(pages))
        self.assertEqual(prov["f2_last_observation"], "2026-12-09")
        self.assertEqual(prov["bridged_dates"], ["2026-12-10", "2026-12-11", "2026-12-14"])
        self.assertIn("stopped", prov)  # the 15th is not published yet
        self.assertAlmostEqual(out["2Y"][date(2026, 12, 14)], 4.545 - 0.03 - 0.03)
        self.assertAlmostEqual(out["10Y"][date(2026, 12, 14)], 4.762 - 0.025 - 0.05 - 0.015)
        self.assertAlmostEqual(out["5Y"][date(2026, 12, 11)], 4.442 - 0.0125 - 0.04)
        # F2 itself is untouched
        self.assertEqual(out["2Y"][date(2026, 12, 9)], 4.545)

    def test_bridge_stops_at_first_missing_day_and_never_skips(self) -> None:
        pages = {
            date(2026, 12, 11): _page(date(2026, 12, 11), [("Mar 2027", "95.665", "0.030", "9")], [("Mar 2027", "95.31", "0.050", "9")]),
        }
        out, prov = bridge_au_rates(F2, date(2026, 12, 15), self._fetcher(pages))
        self.assertEqual(prov["bridged_dates"], [])
        self.assertNotIn(date(2026, 12, 11), out["2Y"])

    def test_page_for_another_day_is_rejected(self) -> None:
        stale = _page(date(2026, 12, 9), [("Mar 2027", "95.6", "0.010", "9")], [("Mar 2027", "95.2", "0.010", "9")])
        out, prov = bridge_au_rates(F2, date(2026, 12, 10), self._fetcher({date(2026, 12, 10): stale}))
        self.assertEqual(prov["bridged_dates"], [])
        self.assertIn("2026-12-09", prov["stopped"])

    def test_no_bridge_when_f2_is_current(self) -> None:
        out, prov = bridge_au_rates(F2, date(2026, 12, 9), self._fetcher({}))
        self.assertEqual(prov["bridged_dates"], [])
        self.assertEqual(out, {k: dict(v) for k, v in F2.items()})


if __name__ == "__main__":
    unittest.main()
