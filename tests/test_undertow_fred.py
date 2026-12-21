from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.undertow_sources import catalog_collect, fetch, fred, regime_us


def table(series):
    return f"""<table>
<tr><th>Series ID</th><td>{series}</td></tr>
<tr><th>Date Range</th><td>2022-01-01 to 2026-12-18</td></tr></table>
<table id="data-table-observations">
<tr><th>2022-01-01</th><td>4.50</td></tr>
<tr><th>2026-12-17</th><td>4.99</td></tr></table>
<div id="extra-rows">#2026-12-18| 5.00</div>""".encode()


def api(rows, vintage=None):
    return json.dumps({
        "count": len(rows),
        "offset": 0,
        "realtime_start": vintage,
        "realtime_end": vintage,
        "observations": [{"date": day, "value": value} for day, value in rows],
    }).encode()


class FredTests(unittest.TestCase):
    def test_single_b_rolling_window_preserves_history_and_rejects_truncation(self):
        from scripts.undertow_sources.progress import Refresh

        sid = "BAMLH0A2HYBEY"
        with TemporaryDirectory() as folder:
            dest = Path(folder) / "regime" / "us" / "fred" / (sid + ".csv")
            dest.parent.mkdir(parents=True)
            dest.write_text("date,value\n2023-12-18,7.69\n2025-02-03,7.12\n2026-12-16,9.07\n")

            def update(body, today):
                refresh = Refresh(Path(folder) / "progress.json", "weekly", ["regime"], today=today)
                reader = fred.Reader(lambda url, **kw: body, key="", interval=0, today=today)
                return regime_us.main(folder, only={"fred_" + sid}, refresh=refresh, fred_reader=reader)

            body = (b"observation_date,BAMLH0A2HYBEY\n2023-12-22,7.48\n"
                    b"2025-02-03,7.13\n2026-12-16,9.07\n2026-12-17,8.96\n2026-12-18,8.88\n")
            result = update(body, date(2026, 12, 21))
            self.assertEqual(result["failed"], {})
            good = dest.read_bytes()
            self.assertIn(b"2023-12-18,7.69", good)
            self.assertIn(b"2025-02-03,7.13", good)
            self.assertIn(b"2026-12-18,8.88", good)
            result = update(body.replace(b"2025-02-03,7.13\n", b""), date(2026, 12, 22))
            self.assertIn("truncated", result["failed"]["fred_" + sid])
            self.assertEqual(dest.read_bytes(), good)

    def test_authenticated_client_reuses_api_revision_range_across_aliases(self):
        requests = []

        def get(url, *, params, **kwargs):
            self.assertEqual(url, fred.API)
            self.assertEqual(params["series_id"], "DGS10")
            self.assertEqual(params["observation_start"], "2021-01-01")
            requests.append(params)
            return api([("2022-01-01", "4.50"), ("2026-12-18", "5.00")])

        reader = fred.Reader(get, key="fixture-key", interval=0, today=date(2026, 12, 21))
        self.assertIn(b"2022-01-01", reader.csv("DGS10", lower="2021-12-18"))
        self.assertNotIn(b"2022-01-01", reader.csv("DGS10", lower="2024-12-18"))
        self.assertEqual(len(requests), 1)

    def test_vintage_api_date_is_exact(self):
        def get(url, *, params, **kwargs):
            self.assertEqual(params["realtime_start"], params["realtime_end"])
            return api([("2009-10-01", "100")], vintage=params["realtime_start"])

        reader = fred.Reader(get, key="fixture-key", interval=0)
        self.assertIn(b"observation_date,GDPC1_20100115", reader.csv("GDPC1", vintage="2010-01-15"))
        with self.assertRaises(ValueError):
            fred._api_rows(api([("2009-10-01", "100")]), None, "2010-01-15")

    def test_public_table_fallback_refuses_wrong_series_and_incomplete_page(self):
        calls = []

        def get(url, **kwargs):
            calls.append(url)
            if url.startswith(fred.GRAPH):
                raise fetch.FetchError("HTTP Error 403: Forbidden")
            return table("DGS10")

        reader = fred.Reader(get, key="", interval=0)
        self.assertIn(b"2026-12-18,5.00", reader.csv("DGS10"))
        with self.assertRaises(fred.FredError):
            reader.csv("DGS2")
        with self.assertRaises(ValueError):
            fred._table_rows(table("DGS10").split(b'<div id=')[0], "DGS10")
        self.assertEqual(len(calls), 4)

    def test_broad_graph_denials_stop_further_graph_requests(self):
        calls = []

        def get(url, **kwargs):
            calls.append(url)
            if url.startswith(fred.GRAPH):
                raise fetch.FetchError("HTTP Error 403")
            return table(url.rsplit("/", 1)[1].removesuffix(".txt"))

        reader = fred.Reader(get, key="", interval=0)
        for series in ("DGS2", "DGS5", "DGS10", "DGS30"):
            reader.csv(series)
        self.assertEqual(sum(url.startswith(fred.GRAPH) for url in calls), 3)

    def test_key_is_absent_from_error_and_vintage_never_uses_current_data(self):
        def get(url, **kwargs):
            self.assertTrue(url == fred.API or url.startswith("https://alfred.stlouisfed.org/"))
            raise fetch.FetchError(f"HTTP Error 403: {kwargs.get('params', {}).get('api_key')}")

        reader = fred.Reader(get, key="fixture-test-secret", interval=0)
        with self.assertRaisesRegex(fred.FredError, "API HTTP 403, ALFRED CSV HTTP 403") as context:
            reader.csv("GDPC1", vintage="2010-01-15")
        self.assertNotIn("fixture-test-secret", str(context.exception))

    def test_treasury_fallback_coalesces_curve_downloads_and_keeps_alias_headers(self):
        calls = []

        def get(url, **kwargs):
            if not url.startswith("https://home.treasury.gov/"):
                raise fetch.FetchError("HTTP Error 403")
            calls.append(url)
            if url == fred.TREASURY_ARCHIVE:
                return ("Date,2 Yr,10 Yr\n01/02/90,3.00,4.00\n" + "".join(
                    f"12/28/{year % 100:02},3.25,4.25\n" for year in range(1990, 2025)
                )).encode()
            year = kwargs["params"]["field_tdr_date_value"]
            self.assertIn(f"/{year}/all", url)
            self.assertGreaterEqual(int(year), 2025)
            self.assertEqual(kwargs["retries"], 1)
            return (
                f'Date,10 Yr,2 Yr\n01/03/{year},4.00,3.00\n'
                f'12/28/{year},4.50,3.50\n12/29/{year},4.51,N/A\n'
            ).encode()

        reader = fred.Reader(get, key="", interval=0, today=date(2026, 12, 30))
        with self.assertLogs(fred.LOG, "WARNING") as log:
            self.assertEqual(reader.csv("DGS2", lower="2026-12-01"),
                             b"observation_date,DGS2\r\n2026-12-28,3.50\r\n2026-12-29,.\r\n")
            self.assertIn(b"2026-12-29,4.51", reader.csv("DGS10", lower="2026-12-01"))
        self.assertIn("U.S. Treasury", log.output[0])
        self.assertEqual([url.rsplit("/", 2)[-2] for url in calls[1:]], ["2025", "2026"])
        self.assertEqual(calls[0], fred.TREASURY_ARCHIVE)
        self.assertIn(b"2024-12-28,4.25", reader.csv("DGS10", lower="2024-12-01"))
        with self.assertRaises(fred.FredError):
            reader.csv("DGS2", lower="1980-01-01")
        self.assertEqual(len(calls), 3)

    def test_bls_fallback_uses_monthly_seasonally_adjusted_series(self):
        calls = []

        def get(url, **kwargs):
            if url != fred.BLS:
                raise fetch.FetchError("HTTP Error 403")
            calls.append(json.loads(kwargs["data"]))
            return json.dumps({
                "status": "REQUEST_SUCCEEDED", "message": [],
                "Results": {"series": [{"seriesID": "LNS14000000", "data": [
                    {"year": str(year), "period": period, "value": value}
                    for year in range(2021, 2027)
                    for period, value in (("M11", "4.0"), ("M13", "4.1"))
                ]}]},
            }).encode()

        reader = fred.Reader(get, key="", interval=0, today=date(2026, 12, 21))
        with self.assertLogs(fred.LOG, "WARNING"):
            self.assertEqual(reader.csv("UNRATE", lower="2026-01-01"),
                             b"observation_date,UNRATE\r\n2026-11-01,4.0\r\n")
        self.assertEqual(calls, [{"seriesid": ["LNS14000000"], "startyear": "2021", "endyear": "2026"}])
        for series, vintage in (("UNRATE", "2026-12-01"), ("GDPC1", None), ("PCEPILFE", None)):
            with self.assertRaises(fred.FredError):
                reader.csv(series, lower="2026-01-01", vintage=vintage)
        self.assertEqual(len(calls), 1)

    def test_direct_parsers_reject_wrong_identity(self):
        with self.assertRaises(ValueError):
            fred._treasury_rows(b"Date,2 Yr,10 Yr\n12/01/2025,3.00,4.00\n", 2026, 2026)
        wrong_bls_series = json.dumps({
            "status": "REQUEST_SUCCEEDED", "message": [],
            "Results": {"series": [{"seriesID": "LNU04000000", "data": []}]},
        }).encode()
        with self.assertRaises(ValueError):
            fred._bls_unemployment_rows(wrong_bls_series, 2021, 2026)

    def test_direct_fallback_error_redacts_credentials_and_response_text(self):
        calls = []

        def get(url, **kwargs):
            calls.append(url)
            key = kwargs.get("params", {}).get("api_key")
            self.assertEqual(key, "fixture-key" if url == fred.API else None)
            raise fetch.FetchError(f"HTTP Error 403 {key} private-response-text")

        reader = fred.Reader(get, key="fixture-key", interval=0, today=date(2026, 12, 21))
        with self.assertRaisesRegex(fred.FredError, "BLS HTTP 403") as context:
            reader.csv("UNRATE", lower="2026-01-01")
        self.assertEqual(calls[-1], fred.BLS)
        self.assertNotIn("fixture-key", str(context.exception))
        self.assertNotIn("private-response-text", str(context.exception))

    def test_incremental_public_fallback_repairs_catalog_and_regime(self):
        def get(url, **kwargs):
            if url.startswith(fred.GRAPH):
                raise fetch.FetchError("HTTP Error 403")
            return table("DGS2")

        reader = fred.Reader(get, key="", interval=0, today=date(2026, 12, 21))
        with TemporaryDirectory() as folder:
            path = Path(folder) / "fred_DGS2.csv"
            path.write_text("observation_date,DGS2\n2022-01-01,4.49\n2026-12-17,4.98\n")
            entry = {"kind": "fred", "id": "DGS2", "path": path.name, "url": fred.GRAPH + "?id=DGS2"}
            status = catalog_collect.refresh(entry, folder, reader.get_csv, cftc_where="")
            self.assertEqual(status, "written")
            self.assertIn("2022-01-01,4.49", path.read_text())
            self.assertIn("2026-12-17,4.99", path.read_text())
            self.assertIn("2026-12-18,5.00", path.read_text())
            report = regime_us.main(folder, only={"fred_DGS2"}, fred_reader=reader)
            self.assertEqual(report["files"]["fred_DGS2"]["last"], "2026-12-18")

    def test_health_dedupes_aliases_and_counts_regime_failures(self):
        self.assertEqual(fred.failed_series({
            "fred_DGS10.csv": "failed: HTTP 403",
            "regime/us/fred_DGS10": "failed: HTTP 403",
            "credit/fred_BAA.csv": "refused: missing data",
            "fred_DGS5.csv": "written",
            "regime/us/vint_pcepilfe_dates": "failed: date missing",
        }), {"DGS10", "BAA"})
        with TemporaryDirectory() as directory:
            history = Path(directory)
            (history / "fred_DGS10.csv").touch()
            self.assertEqual(fred.failed_series({
                "fred_DGS10.csv": "failed: HTTP 403",
                "fred_DGS2.csv": "failed: HTTP 404",
            }, history=history), {"DGS10"})


if __name__ == "__main__":
    unittest.main()
