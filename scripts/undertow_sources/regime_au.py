"""Ported from Undertow engine/datamap_fetch*.py (2026-12-15), run by scripts.undertow_sources.collect --groups regime.
Pull the Australian sources for the data-map regime read into compact files.

    python3 datamap_fetch_au.py <history dir>      -> <history dir>/regime/au/*.csv + manifest.json

Reserve Bank of Australia statistical tables (CSV, plus the historical XLS files for the two-year
bond yield before 2013 and the trade-weighted index before 2010), the ABS Data API (SDMX, csv),
the RBA media-release index (dates of every monetary policy decision statement) and the RBA's
historical forecasts archive (stored only; it is never an input). Nothing here is a model.
Uses a plain client UA, three tries per request, and one failed source does not stop the pull.
"""
import calendar, csv, datetime as dt, io, json, os, re, subprocess, sys, tempfile, time

from scripts.undertow_sources import fetch as F

UA = 'curl/8.5.0'
RBA = 'https://www.rba.gov.au/statistics/tables/csv/%s-data.csv'
RBA_XLS = 'https://www.rba.gov.au/statistics/tables/xls-hist/%s.xls'
ABS = 'https://data.api.abs.gov.au/rest/data/ABS,%s/%s'
RBA_TABLES = ['g1', 'g2', 'g3', 'g4', 'h1', 'h2', 'h4', 'h5', 'f1.1', 'f2.1', 'f5', 'f6', 'f7', 'f11', 'a2', 'i2']


def get(url, path, tries=3, hdr=None):
    for i in range(tries):
        cmd = ['curl', '-s', '-L', '-m', '30', '-A', UA, '-o', path, '-w', '%{http_code}']
        if hdr: cmd += ['-H', hdr]
        r = subprocess.run(cmd + [url], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip() == '200' and os.path.getsize(path) > 200: return True
        if r.stdout.strip() in ('400', '404'): return False
        if i + 1 < tries: time.sleep(1)
    return False


def wide(out, path, first='date'):
    cols = sorted({c for d in out.values() for c in d})
    F.write_csv(path, [first] + cols, [
        [day] + [out[day].get(col, '') for col in cols] for day in sorted(out)
    ])
    return len(out), cols


def pdate(s):
    s = s.strip()
    for fmt in ('%d/%m/%Y', '%d-%b-%Y', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try: return dt.datetime.strptime(s, fmt).strftime('%Y-%m-%d')
        except ValueError: pass
    return None


def num(v):
    try: return float(str(v).replace(',', ''))
    except ValueError: return None


def main(hist, only=None, *, refresh=None):
    dst = os.path.join(hist, 'regime', 'au'); os.makedirs(dst, exist_ok=True)
    man = {'pulled': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'files': {}, 'failed': {}}
    scratch = tempfile.TemporaryDirectory(prefix='datamap_au')
    tmp = scratch.name

    if only:
        manifest_path = os.path.join(dst, 'manifest.json')
        if os.path.exists(manifest_path):
            with open(manifest_path, encoding='utf-8') as f:
                previous = json.load(f)
            man['files'] = previous['files']
            man['failed'] = {
                key: reason for key, reason in previous.get('failed', {}).items()
                if key not in only and not any(key.startswith(name + '_') for name in only)
            }
            if 'media_statements' in only:
                man['failed'] = {key: reason for key, reason in man['failed'].items()
                                    if not key.startswith('media_')}

    mp = os.path.join(dst, 'manifest.json')
    if refresh is not None and os.path.isfile(mp):
        with open(mp, encoding='utf-8') as f:
            previous = json.load(f)
        man['files'].update(previous['files'])
        man['failed'].update(previous.get('failed', {}))

    def step(name, fn):
        if only and name not in only:
            return
        def related(key):
            return key == name or key.startswith(name + '_') or (
                name in ('decisions', 'media_statements') and key.startswith(('fomc_', 'media_'))
            )
        key = f'regime/au/{name}'
        interval = 36500 if name in {'rba_f2_hist', 'rba_f11_hist'} else (7 if name == 'abs_cpi_codes' else 1)
        path = os.path.join(dst, ({'decisions': 'decisions_raw', 'abs_jv': 'abs_jv'}.get(name, name)) + '.csv')
        if (refresh is not None and name in man['files'] and os.path.isfile(path)
                and not any(related(k) for k in man['failed'])
                and not refresh.should_run(key, interval_days=interval)):
            return
        for error in list(man['failed']):
            if related(error):
                man['failed'].pop(error)
        try:
            n, last = fn()
            man['files'][name] = {'rows': n, 'last': last}
            if refresh is not None and not any(related(k) for k in man['failed']):
                refresh.record(key, [n, last])
            print('ok', name, n, last, flush=True)
        except Exception as e:
            man['failed'][name] = repr(e)[:200]
            print('FAILED', name, repr(e)[:200], flush=True)
        F.write_json(mp, man)

    # ---------------- RBA statistical tables: one tidy wide file per table, columns = RBA series ids
    def rba(t):
        def go():
            p = os.path.join(tmp, t + '.csv')
            if not get(RBA % t, p): raise RuntimeError('download failed ' + t)
            rows = list(csv.reader(open(p, encoding='utf-8-sig', errors='ignore')))
            i = next(k for k, r in enumerate(rows) if r and r[0] == 'Series ID'); ids = rows[i][1:]
            titles = next((r[1:] for r in rows[:i] if r and r[0] == 'Title'), ids)
            out = {}
            for r in rows[i + 1:]:
                d = pdate(r[0]) if r else None
                if not d: continue
                for sid, v in zip(ids, r[1:]):
                    if t == 'a2' and v.strip(): out.setdefault(d, {})[sid] = v.strip()      # A2 keeps text ('17.00 to 17.50')
                    elif num(v) is not None: out.setdefault(d, {})[sid] = v.strip()
            n, _ = wide(out, os.path.join(dst, 'rba_%s.csv' % t.replace('.', '_')))
            F.write_csv(os.path.join(dst, 'rba_%s_titles.csv' % t.replace('.', '_')),
                        ['id', 'title'], list(zip(ids, titles)))
            return n, max(out)
        return go

    # ---------------- RBA historical XLS (monthly): two-year yield to 2013, exchange rates 1969-2009
    def rba_xls(name, fname):
        def go():
            import pandas as pd
            p = os.path.join(tmp, name + '.xls')
            if not get(RBA_XLS % name, p): raise RuntimeError('download failed ' + name)
            d = pd.read_excel(p, sheet_name=0, header=None)
            i = next(k for k in range(len(d)) if str(d.iloc[k, 0]).strip() in ('Series ID', 'Mnemonic'))
            ids = [str(x).strip() for x in d.iloc[i, 1:]]; out = {}
            for k in range(i + 1, len(d)):
                x = d.iloc[k, 0]
                if not hasattr(x, 'year'): continue
                for sid, v in zip(ids, d.iloc[k, 1:]):
                    if sid != 'nan' and num(v) is not None and v == v: out.setdefault(x.strftime('%Y-%m-%d'), {})[sid] = v
            n, _ = wide(out, os.path.join(dst, fname)); return n, max(out)
        return go

    # ---------------- ABS Data API (SDMX csv)
    def abs_(flow, key, fname, colfn, extra=''):
        def go():
            p = os.path.join(tmp, flow + '.csv')
            path = os.path.join(dst, fname)
            previous = {}
            if refresh is not None and os.path.isfile(path):
                with open(path, encoding='utf-8', newline='') as f:
                    previous = {r.pop('date'): r for r in csv.DictReader(f)}
            url = ABS % (flow, key) + extra
            if previous:
                start = int(max(previous)[:4]) - 5
                url += ('&' if '?' in url else '?') + f'startPeriod={start}'
            if not get(url, p, hdr='Accept: application/vnd.sdmx.data+csv'): raise RuntimeError('download failed %s %s' % (flow, key))
            out = {}
            for r in csv.DictReader(open(p, encoding='utf-8-sig')):
                c = colfn(r)
                if c and r['OBS_VALUE'] not in ('', None): out.setdefault(r['TIME_PERIOD'], {})[c] = r['OBS_VALUE']
            if not out: raise RuntimeError('no rows ' + flow)
            for period, observations in out.items():
                previous.setdefault(period, {}).update(observations)
            n, _ = wide(previous, path)
            return n, max(previous)
        return go

    # ---------------- RBA media releases: every monetary policy decision statement
    def media():
        path = os.path.join(dst, 'media_statements.csv')
        seen = {}
        if os.path.isfile(path):
            with open(path, newline='', encoding='utf-8-sig') as f:
                seen = {r['date']: (r['title'], r['url']) for r in csv.DictReader(f)}
        this = dt.date.today().year
        years = {int(d[:4]) for d in seen}
        for y in range(1997, this + 1):
            if y < this and y in years:
                continue
            p = os.path.join(tmp, 'mr.html')
            if not get('https://www.rba.gov.au/media-releases/%d/' % y, p, 2):
                man['failed'][f'media_{y}'] = 'download failed'
                continue
            h = open(p, encoding='utf8', errors='ignore').read()
            for u, t, d in re.findall(r'<a href="(/media-releases/[^"]+)"[^>]*>\s*<span itemprop="headline">(.*?)</span>.*?datetime="(\d{4}-\d{2}-\d{2})[^"]*"', h, re.S):
                t = re.sub(r'\s+', ' ', t.replace('&nbsp;', ' ')).strip()
                if re.search(r'^Statement by .*Monetary Policy', t, re.I) and not re.search(r'Semi-Annual|Statement on Monetary Policy', t, re.I):
                    seen[d] = (t, 'https://www.rba.gov.au' + u)
            if seen and refresh is not None:
                F.write_csv(path, ['date', 'title', 'url'], [[d, *seen[d]] for d in sorted(seen)])
        F.write_csv(path, ['date', 'title', 'url'], [[d, *seen[d]] for d in sorted(seen)])
        return len(seen), max(seen)

    def decisions():
        """Scheduled decisions. Before December 2007 the RBA announced only moves, so the schedule is constructed by rule:
        the Board met on the first Tuesday of each month February to December and announced on the Wednesday morning.
        From December 2007 every decision has a statement: dates come from the media-release index. Unscheduled
        statements (not on a Tuesday from 2008, e.g. 19 March 2020) are dropped. Changes come from table A2."""
        if any(key == 'media_statements' or key.startswith('media_') or key == 'rba_a2' for key in man['failed']):
            raise RuntimeError('RBA media or rate history is incomplete')
        with open(os.path.join(dst, 'media_statements.csv'), newline='') as f:
            ms = list(csv.DictReader(f))
        with open(os.path.join(dst, 'rba_a2.csv'), newline='') as f:
            a2 = list(csv.DictReader(f))
        moves = []
        for r in a2:
            c = r.get('ARBAMPCCCR', '').replace('+', '')
            lv = r.get('ARBAMPCNCRT', '')
            if ' to ' in c or not c: continue
            try: moves.append((dt.date.fromisoformat(r['date']), float(c), float(lv)))
            except ValueError: continue
        rows = []
        for y in range(1998, 2008):
            for m in range(2, 13):
                if y == 2007 and m == 12: continue
                d = dt.date(y, m, 1); tue = d + dt.timedelta(days=(1 - d.weekday()) % 7)
                rows.append((tue + dt.timedelta(days=1), 'rule: first Tuesday, announced Wednesday', ''))
        drop = []
        for r in ms:
            d = dt.date.fromisoformat(r['date'])
            if d < dt.date(2007, 12, 1): continue
            if d >= dt.date(2008, 2, 1) and d.weekday() != 1: drop.append(r['date']); continue
            rows.append((d, r['title'], r['url']))
        rows.sort(); out = []; used = set(); lvl = None
        for d, t, u in rows:
            hit = [k for k, mv in enumerate(moves) if k not in used and 0 <= (mv[0] - d).days <= 2]
            if hit:
                k = hit[0]; used.add(k); chg, lvl = moves[k][1], moves[k][2]
            else:
                prev = [mv for mv in moves if mv[0] <= d]; lvl = prev[-1][2] if prev else lvl; chg = 0.0
            out.append([d.isoformat(), t, u, chg, lvl])
        unmatched = [(mv[0].isoformat(), mv[1]) for k, mv in enumerate(moves) if k not in used and mv[0] >= dt.date(1998, 1, 1) and mv[1] != 0]
        F.write_csv(os.path.join(dst, 'decisions_raw.csv'), ['date', 'title', 'url', 'chg', 'lev'], out)
        man['decisions_unscheduled_moves'] = unmatched; man['decisions_dropped_statements'] = drop
        return len(out), out[-1][0]

    # ---------------- RBA historical forecasts (benchmark archive only, never an input)
    def forecasts():
        import pandas as pd
        p = os.path.join(tmp, 'fc.xls')
        if not get('https://www.rba.gov.au/statistics/xls/forecast-date-by-event-date.xls', p): raise RuntimeError('download failed forecasts')
        x = pd.ExcelFile(p); rows = []
        for sh in x.sheet_names:
            if sh == 'Notes': continue
            d = x.parse(sh, header=None); dates = d.iloc[0, 1:]; src = d.iloc[2, 1:]
            for k in range(3, len(d)):
                ev = str(d.iloc[k, 0]).strip()
                if not re.match(r'^\d{4}Q\d$', ev): continue
                for fd, s, v in zip(dates, src, d.iloc[k, 1:]):
                    if num(v) is not None and v == v and hasattr(fd, 'year'): rows.append([sh, fd.strftime('%Y-%m-%d'), s, ev, v])
        F.write_csv(os.path.join(dst, 'rba_forecasts.csv'),
                    ['variable', 'forecast_date', 'source', 'event_quarter', 'value'], rows)
        return len(rows), max(r[1] for r in rows)

    for t in RBA_TABLES: step('rba_' + t.replace('.', '_'), rba(t))
    step('rba_f2_hist', rba_xls('f02histhist', 'rba_f2_hist.csv'))
    step('rba_f11_hist', rba_xls('f11hist-1969-2009', 'rba_f11_hist.csv'))
    step('abs_lf', abs_('LF', 'M13+M16+M12+M11+M3+M6+M9.3.1599.20.AUS.M', 'abs_lf.csv', lambda r: r['MEASURE']))
    step('abs_lf_under', abs_('LF_UNDER', 'M23+M22+M24+M3+M11+M16.3.1599+2534+3544+4554.20.AUS.M', 'abs_lf_under.csv', lambda r: r['PARM_ITEM'] + '_' + r['AGE']))
    step('abs_pop_ages', abs_('LF_AGES', 'M11.3.1599+2534+3544+4554.10.AUS.M', 'abs_pop_ages.csv', lambda r: 'pop_' + r['AGE']))   # civilian population (original; not seasonal)
    step('abs_hours', abs_('LF_HOURS', 'M18.3.1599.TOT.20.AUS.M', 'abs_hours.csv', lambda r: 'hours'))
    step('abs_jv', abs_('JV', 'M1.7.TOT.20.AUS.Q', 'abs_jv.csv', lambda r: 'jv'))
    step('abs_cpi_q', abs_('CPI', '1..10+20.50.Q', 'abs_cpi_q.csv', lambda r: r['INDEX'] + ('_sa' if r['TSEST'] == '20' else '')))
    step('abs_cpi_m', abs_('CPI', '1+3.999902+999903+10001.10+20.50.M', 'abs_cpi_m.csv', lambda r: {'1': 'ix', '3': 'yoy'}[r['MEASURE']] + '_' + r['INDEX']))
    step('abs_cpi_weights', abs_('CPI_WEIGHTS', '1..50.Q', 'abs_cpi_weights.csv', lambda r: r['INDEX']))
    step('abs_import_prices', abs_('ITPI_IMP', '1.6011001..Q', 'abs_import_prices.csv', lambda r: 'imp'))
    step('abs_ppi_fd', abs_('PPI_FD', '1.TOT.TOT.TOTXE.Q', 'abs_ppi_fd.csv', lambda r: 'ppi_fd'))
    step('abs_retail_q', abs_('RT', 'M3.20.20.AUS.Q', 'abs_retail_q.csv', lambda r: 'retail_cvm'))
    step('abs_hsi_q', abs_('HSI_Q', '7.TOT.CVM.20.AUS.Q', 'abs_hsi_q.csv', lambda r: 'hsi_cvm'))
    # CPI expenditure-class hierarchy (which codes are the non-overlapping leaves)
    def hierarchy():
        p = os.path.join(tmp, 'cl.xml')
        if not get('https://data.api.abs.gov.au/rest/dataflow/ABS/CPI_WEIGHTS?references=all', p): raise RuntimeError('download failed codelist')
        x = open(p, encoding='utf8').read(); i = x.find('<structure:Codelist id="CL_CPI_WEIGHTS_INDEX'); j = x.find('</structure:Codelist>', i)
        rows = []
        for cid, body in re.findall(r'<structure:Code id="([^"]+)"[^>]*>(.*?)</structure:Code>', x[i:j], re.S):
            n = re.search(r'<common:Name xml:lang="en">([^<]*)', body); pa = re.search(r'<structure:Parent>.*?id="([^"]+)"', body, re.S)
            rows.append([cid, n.group(1) if n else '', pa.group(1) if pa else ''])
        F.write_csv(os.path.join(dst, 'abs_cpi_codes.csv'), ['code', 'name', 'parent'], rows)
        return len(rows), ''
    step('abs_cpi_codes', hierarchy)
    step('media_statements', media)
    step('decisions', decisions)
    step('rba_forecasts', forecasts)
    F.write_json(os.path.join(dst, 'manifest.json'), man)
    scratch.cleanup()
    return man


if __name__ == '__main__':
    main(sys.argv[1])

