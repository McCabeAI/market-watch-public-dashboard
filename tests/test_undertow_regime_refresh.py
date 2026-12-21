from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.undertow_sources import regime_ca, regime_us
from scripts.undertow_sources.progress import Refresh


class RegimeRefreshTests(unittest.TestCase):
    def refresh(self, day):
        return Refresh(self.root / 'weekly-manifest.json', 'weekly', {'regime'}, today=day)

    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)

    def test_fred_resume_then_merge_recent_revisions(self):
        urls = []
        observations = ['2001-01-01,9\n2026-11-01,4\n', '2026-11-01,3\n2026-12-01,2\n']

        def fake_get(url, destination):
            urls.append(url)
            Path(destination).write_text('observation_date,UNRATE\n' + observations.pop(0))
            return True

        with patch.object(regime_us, 'get', fake_get):
            first = date(2026, 12, 15)
            self.assertFalse(regime_us.main(self.root, ['fred_UNRATE'], refresh=self.refresh(first))['failed'])
            regime_us.main(self.root, ['fred_UNRATE'], refresh=self.refresh(first))
            self.assertEqual(len(urls), 1)
            self.assertFalse(regime_us.main(self.root, ['fred_UNRATE'], refresh=self.refresh(date(2026, 12, 16)))['failed'])

        self.assertIn('cosd=1960-01-01', urls[0])
        self.assertNotIn('cosd=1960-01-01', urls[1])
        series = self.root / 'regime/us/fred/UNRATE.csv'
        self.assertEqual(series.read_text(), 'date,value\n2001-01-01,9\n2026-11-01,3\n2026-12-01,2\n')

    def test_fred_truncated_refresh_preserves_old_file_and_stays_due(self):
        def fake_get(url, destination):
            Path(destination).write_text('observation_date,UNRATE\n2026-10-01,9\n')
            return True

        series = self.root / 'regime/us/fred/UNRATE.csv'
        series.parent.mkdir(parents=True)
        old = 'date,value\n2026-11-01,4\n'
        series.write_text(old)
        refresh = self.refresh(date(2026, 12, 15))
        with patch.object(regime_us, 'get', fake_get):
            report = regime_us.main(self.root, ['fred_UNRATE'], refresh=refresh)
        self.assertIn('truncated', report['failed']['fred_UNRATE'])
        self.assertEqual(series.read_text(), old)
        self.assertTrue(refresh.should_run('regime/us/fred_UNRATE'))

    def test_boc_valet_updates_mixed_periods_without_mistaking_revision_flags_for_values(self):
        urls = []

        def fake_get(url, destination, tries):
            urls.append(url)
            sid = next(sid for sid in ("QUARTER", "MONTH", "DAILY", "MISSING") if f"/{sid}/" in url)
            rows = {
                "QUARTER": "2026Q3,2\n2026Q4,3\n",
                "MONTH": "2026-11,1.5\n",
                "DAILY": "2026-12-14,2.75\n2026-12-18,2.75\n\nREVISIONS\ndate,DAILY\n2026-12-14,R\n",
                "MISSING": "2026-12-18,not-a-value\n",
            }
            Path(destination).write_text(f"OBSERVATIONS\ndate,{sid}\n{rows[sid]}")
            return True

        path = self.root / "regime/ca/valet.csv"
        path.parent.mkdir(parents=True)
        path.write_text("date,QUARTER,MONTH,DAILY,MISSING\n2018Q1,0.5,,,\n2026Q3,1,,,\n2026-10,,1,,\n"
                        "2026-12-14,,,2.50,\n2026-12-15,,,,10\n")
        with patch.object(regime_ca, "VALET_IDS", ["QUARTER", "MONTH", "DAILY", "MISSING"]), \
             patch.object(regime_ca, "get", fake_get):
            report = regime_ca.main(self.root, ["valet"], refresh=self.refresh(date(2026, 12, 21)))
        self.assertEqual(report["errors"], {"valet_missing": ["MISSING"]})
        self.assertEqual(report["files"]["valet"]["last"], "2026-12-18")
        self.assertIn("2018Q1,,,,0.5", path.read_text())
        self.assertIn("2026Q3,,,,2", path.read_text())
        self.assertIn("2026Q4,,,,3", path.read_text())
        self.assertIn("2026-10-01,,,1,", path.read_text())
        self.assertIn("2026-11-01,,,1.5,", path.read_text())
        self.assertIn("2026-12-14,2.75,,,", path.read_text())
        self.assertIn("2026-12-15,,10,,", path.read_text())
        self.assertTrue(all("start_date=1980-01-01" not in url for url in urls))

    def test_boc_uses_last_page_and_preserves_prior_decisions(self):
        urls = []
        day = date(2026, 12, 15)

        def fake_get(url, destination, tries):
            urls.append(url)
            page = int(url.rsplit('=', 1)[1])
            dt = '2026-12-09' if page == 1 else '2026-10-28'
            html = (
                'Press releases <a href="https://www.bankofcanada.ca/'
                f'{dt[:4]}/{dt[5:7]}/fad-press-release-{dt}/">Policy interest rate</a>'
            )
            if page == 1:
                html += '<a class="next page-numbers" href="?mt_page=2">Next</a>'
            Path(destination).write_text(html)
            return True

        with patch.object(regime_ca, 'get', fake_get):
            self.assertFalse(regime_ca.main(self.root, ['decisions'], refresh=self.refresh(day))['errors'])
            self.assertEqual(len(urls), 2)
            self.assertFalse(regime_ca.main(self.root, ['decisions'], refresh=self.refresh(date(2026, 12, 16)))['errors'])
            self.assertEqual(len(urls), 3)
        decisions = (self.root / 'regime/ca/decisions_raw.csv').read_text()
        self.assertIn('2026-10-28,Policy interest rate,', decisions)
        self.assertIn('2026-12-09,Policy interest rate,', decisions)

    def test_alfred_resumes_after_interrupted_batch(self):
        vintages = [f'2026-{month:02d}-28' for month in range(1, 13)] + ['2027-01-28']
        requests = []

        def fake_get(url, destination, tries, timeout):
            chunk = url.rsplit('=', 1)[1].split(',')
            requests.append(chunk)
            if len(requests) == 2:
                raise KeyboardInterrupt
            headers = ','.join('PCEPILFE_' + d.replace('-', '') for d in chunk)
            values = ','.join(['100'] * len(chunk))
            Path(destination).write_text(f'observation_date,{headers}\n2025-01-01,{values}\n')
            return True

        today = date(2027, 2, 1)
        with patch.object(regime_us, 'get', fake_get), patch.object(regime_us, 'month_ends', return_value=vintages):
            with self.assertRaises(KeyboardInterrupt):
                regime_us.main(self.root, ['vint_pcepilfe'], refresh=self.refresh(today))
            result = regime_us.main(self.root, ['vint_pcepilfe'], refresh=self.refresh(today))
        self.assertEqual(requests, [vintages[:12], vintages[12:], vintages[12:]])
        self.assertFalse(result['failed'])
        self.assertEqual(result['files']['vint_pcepilfe']['rows'], 13)

    def test_alfred_backs_off_old_gaps_and_keeps_polling_new_vintages(self):
        old = [f'2021-{month:02d}-28' for month in range(1, 9)]
        new = '2026-11-30'
        requests = []

        def incomplete(url, destination, tries, timeout):
            chunk = url.rsplit('=', 1)[1].split(',')
            requests.append((chunk, timeout))
            if chunk == [new]:
                return False
            Path(destination).write_text('observation_date,PCEPILFE_20200131\n2020-01-01,100\n')
            return True

        with patch.object(regime_us, 'get', incomplete), patch.object(
            regime_us, 'month_ends', return_value=[*old, new]
        ), patch.object(regime_us.time, 'sleep'):
            for day in range(15, 19):
                report = regime_us.main(self.root, ['vint_pcepilfe'], refresh=self.refresh(date(2026, 12, day)))
            self.assertIn('8 old gaps awaiting monthly retry', report['failed']['vint_pcepilfe_dates'])
            self.assertIn('8 date missing from response', report['failed']['vint_pcepilfe_dates'])
            self.assertIn('1 request failed', report['failed']['vint_pcepilfe_dates'])
            regime_us.main(self.root, ['vint_pcepilfe'], refresh=self.refresh(date(2027, 1, 16)))
        self.assertEqual(
            requests, [([*old, new], 10), ([new], 25), (old[:6], 25), (old[6:], 25),
                       ([new], 25), (old[:6], 25), (old[6:], 25), ([new], 25),
                       ([new], 25), (old[:6], 25), (old[6:], 25)]
        )
        self.assertFalse((self.root / 'regime/us/vint_pcepilfe.csv').exists())

    def test_statcan_daily_metadata_drives_refresh_and_retains_good_extract(self):
        table = '17100009'
        day = date(2026, 12, 15)
        file = self.root / 'regime/ca/population.csv'
        with patch.object(regime_ca, 'statcan_validator', return_value='v1') as metadata:
            with patch.object(regime_ca, 'rows', return_value=[{'GEO': 'Canada', 'REF_DATE': '2026-10', 'VALUE': '4'}]) as source:
                regime_ca.main(self.root, ['population'], refresh=self.refresh(day))
                regime_ca.main(self.root, ['population'], refresh=self.refresh(date(2026, 12, 16)))
                self.assertEqual(source.call_count, 1)
                self.assertEqual(metadata.call_count, 2)
        old = file.read_bytes()
        with patch.object(regime_ca, 'statcan_validator', return_value='v2'), patch.object(regime_ca, 'rows', return_value=[]):
            report = regime_ca.main(self.root, ['population'], refresh=self.refresh(date(2026, 12, 17)))
            self.assertIn('no observations', report['errors']['population'])
            self.assertEqual(report['statcan'][table], 'v1')
            self.assertEqual(file.read_bytes(), old)
        with patch.object(regime_ca, 'statcan_validator', return_value='v2'), patch.object(
            regime_ca, 'rows', return_value=[{'GEO': 'Canada', 'REF_DATE': '2026-11', 'VALUE': '5'}]
        ):
            report = regime_ca.main(self.root, ['population'], refresh=self.refresh(date(2026, 12, 17)))
        self.assertEqual(report['statcan'][table], 'v2')
        self.assertIn(b'2026-11,5', file.read_bytes())
