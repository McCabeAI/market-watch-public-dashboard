"""Ported from Undertow engine/datamap_fetch*.py (2026-12-15), run by scripts.undertow_sources.collect --groups regime.
Pull the Canadian sources named in docs/Undertow-Regime-Data-Map.md into compact files.

    python3 datamap_fetch.py <history dir>      -> <history dir>/regime/ca/*.csv + manifest.json

Statistics Canada full-table zips, Bank of Canada Valet series and the Bank's press release
listing (every fixed announcement date since December 2000). Nothing here is a model: it
only stores what was published, with release dates where the source keeps them.
Uses a plain client UA (StatCan and the Bank both refuse some browser strings).
"""
import csv, io, json, os, re, subprocess, sys, time, zipfile, tempfile

from scripts.undertow_sources import fetch as F

UA = 'curl/8.5.0'
SC = 'https://www150.statcan.gc.ca/n1/tbl/csv/%s-eng.zip'
VALET = 'https://www.bankofcanada.ca/valet/observations/%s/csv?start_date=1980-01-01'
VALET_IDS = ['INDINF_OUTGAPR_Q', 'INDINF_OUTGAPMPR_Q', 'INDINF_OUTGAPI_Q', 'INDINF_OUTGAPM_Q', 'INDINF_WC_Q', 'INDINF_LFSWC_M',
             'INDINF_LFSMICRO_M', 'INDINF_SEPHWC_M', 'INDINF_BOS_LSI_Q', 'INDINF_SLSALLSEC_Q', 'INDINF_BOSOVER3_Q', 'INDINF_BOS2TO3_Q',
             'INDINF_ULCTE_Q', 'INDINF_CPI_TRIM_M', 'INDINF_CPI_MEDIAN_M', 'INDINF_CPI_COMMON_M', 'INDINF_CPI_M', 'INDINF_CPIENER_M',
             'CES_C1_MID_TERM', 'CES_C1_SHORT_TERM', 'CES_C1_LONG_TERM', 'BUSEFFRATE', 'HHEFFRATE', 'SLOS_BUS_LEND', 'SLOS_ML_LEND',
             'SLOS_NML_LEND', 'CAPACITYSIGNIF', 'CAPACITYSOME', 'FUTURESALES', 'EMPLOY', 'INVESTMACHEQUIP', 'OUTPUTPRICES', 'INPUTPRICES',
             'V39079', 'V122530', 'V122531', 'V122533', 'V122538', 'V122539', 'V122540', 'V122541', 'V80691335', 'V80691311', 'FXUSDCAD']


def get(url, path, tries=3):
    for i in range(tries):
        r = subprocess.run(['curl', '-s', '-L', '-m', '30', '-A', UA, '-o', path, '-w', '%{http_code}', url], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip() == '200' and os.path.getsize(path) > 200: return True
        if r.stdout.strip() in ('400', '404'): return False
        if i + 1 < tries: time.sleep(1)
    return False


def rows(tmp, pid):
    z = os.path.join(tmp, pid + '.zip')
    F.download_to(SC % pid, z)
    with zipfile.ZipFile(z) as zf:
        with zf.open(pid + '.csv') as f:
            yield from csv.DictReader(io.TextIOWrapper(f, encoding='utf-8-sig'))


def wide(out, path, first='date'):
    """out: {date: {col: value}} -> csv, columns sorted, dates sorted."""
    cols = sorted({c for d in out.values() for c in d})
    F.write_csv(path, [first] + cols, [
        [day] + [out[day].get(col, '') for col in cols] for day in sorted(out)
    ])
    return len(out), cols


def main(hist, only=None):
    dst = os.path.join(hist, 'regime', 'ca'); os.makedirs(dst, exist_ok=True); man = {'pulled': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'files': {}, 'errors': {}}
    scratch = tempfile.TemporaryDirectory(prefix='datamap_ca')
    tmp = scratch.name

    if only:
        manifest_path = os.path.join(dst, 'manifest.json')
        if os.path.exists(manifest_path):
            with open(manifest_path, encoding='utf-8') as f:
                previous = json.load(f)
            man['files'] = previous['files']
            man['errors'] = {
                key: reason for key, reason in previous.get('errors', {}).items()
                if key not in only and not any(key.startswith(name + '_') for name in only)
            }
            if 'media_statements' in only:
                man['errors'] = {key: reason for key, reason in man['errors'].items()
                                    if not key.startswith('media_')}

    def step(name, fn):
        if only and name not in only:
            return
        man['files'].pop(name, None)
        try:
            n, last = fn(); man['files'][name] = {'rows': n, 'last': last}; print('ok', name, n, last, flush=True)
        except Exception as e:
            man['errors'][name] = repr(e)[:200]; print('FAILED', name, repr(e)[:200], flush=True)

    def lfs():
        want = {('Unemployment rate', '15 years and over'): 'ur', ('Employment rate', '25 to 54 years'): 'er_prime', ('Employment rate', '15 years and over'): 'er',
                ('Participation rate', '15 years and over'): 'pr', ('Participation rate', '25 to 54 years'): 'pr_prime', ('Population', '15 years and over'): 'pop',
                ('Employment', '15 years and over'): 'emp', ('Unemployment', '15 years and over'): 'unemp', ('Full-time employment', '15 years and over'): 'ft'}
        out = {}
        for r in rows(tmp, '14100287'):
            if r['GEO'] != 'Canada' or r['Statistics'] != 'Estimate' or r['Data type'] != 'Seasonally adjusted' or r['Gender'] != 'Total - Gender': continue
            k = want.get((r['Labour force characteristics'], r['Age group']))
            if k and r['VALUE']: out.setdefault(r['REF_DATE'], {})[k] = r['VALUE']
        n, _ = wide(out, os.path.join(dst, 'lfs.csv')); return n, max(out)

    def simple(pid, fname, keyf, flt):
        def go():
            out = {}
            for r in rows(tmp, pid):
                if not flt(r) or not r['VALUE']: continue
                k = keyf(r)
                if k: out.setdefault(r['REF_DATE'], {})[k] = r['VALUE']
            n, _ = wide(out, os.path.join(dst, fname)); return n, max(out)
        return go

    def core_vintages():
        values = []
        for r in rows(tmp, '18100259'):
            measure = r['Alternative measures']
            if not r['VALUE'] or 'percent change' not in measure:
                continue
            name = next((key for key in ('trim', 'median', 'common') if 'CPI-' + key in measure), None)
            if name:
                release = time.strftime('%Y-%m-%d', time.strptime(r['Release'], '%B %d, %Y'))
                values.append([r['REF_DATE'], name, release, r['VALUE']])
        F.write_csv(os.path.join(dst, 'core_vintages.csv'), ['ref', 'measure', 'release', 'value'], values)
        return len(values), max(row[2] for row in values)

    def weights():
        out = {}
        for r in rows(tmp, '18100007'):
            if r['GEO'] != 'Canada' or r['Price period of weight'] != 'Weight at basket link month prices' or r['Geographic distribution of weight'] != 'Distribution to selected geographies' or not r['VALUE']: continue
            out.setdefault(r['REF_DATE'], {})[r['Products and product groups']] = r['VALUE']
        n, _ = wide(out, os.path.join(dst, 'cpi_weights.csv'), 'basket'); return n, max(out)

    def valet():
        path = os.path.join(dst, 'valet.csv')
        out = {}
        if os.path.isfile(path):
            with open(path, newline='', encoding='utf-8-sig') as f:
                out = {r.pop('date'): r for r in csv.DictReader(f)}
        bad = []
        for sid in VALET_IDS:
            p = os.path.join(tmp, sid + '.csv')
            if not get(VALET % sid, p, 2):
                bad.append(sid)
                continue
            with open(p, encoding='utf-8-sig') as f:
                txt = f.read()
            i = txt.find('"date"')
            values = {} if i < 0 else {
                r['date']: r[sid] for r in csv.DictReader(io.StringIO(txt[i:])) if r.get(sid)
            }
            if not values:
                bad.append(sid)
                continue
            for ref, value in values.items():
                out.setdefault(ref, {})[sid] = value
        if bad:
            man['errors']['valet_missing'] = bad
        if len(bad) == len(VALET_IDS):
            raise RuntimeError('no Valet series returned')
        n, _ = wide(out, path)
        return n, max(out)

    def decisions():
        path = os.path.join(dst, 'decisions_raw.csv')
        seen = {}
        if os.path.isfile(path):
            with open(path, newline='', encoding='utf-8-sig') as f:
                seen = {r['date']: (r['title'], r['url']) for r in csv.DictReader(f)}
        previous = max(seen, default='')
        # Scan only the latest release pages once the historical file exists.
        empty = 0
        for page in range(1, 400):
            p = os.path.join(tmp, 'pr.html')
            if not get('https://www.bankofcanada.ca/press/press-releases/?mt_page=%d' % page, p, 2):
                raise RuntimeError(f'press releases page {page} unavailable')
            h = open(p, encoding='utf8', errors='ignore').read(); hit = 0
            for m in re.finditer(r'<a[^>]+href="(https://www\.bankofcanada\.ca/(\d{4})/(\d{2})/([^"/]+)/)"[^>]*>(.*?)</a>', h, flags=re.S):
                url, y, mo, slug, txt = m.groups(); txt = re.sub('<[^>]+>', '', txt).strip(); hit += 1
                if not ('fad-press-release' in slug or re.search(r'overnight rate|bank rate|policy rate|policy interest rate', txt, re.I)): continue
                if re.search(r'schedule|announces dates|dates for|publication dates', txt, re.I): continue
                ctx = h[max(0, m.start() - 600):m.end() + 600]
                d = re.findall(r'((?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4})', ctx)
                ds = re.search(r'(\d{4}-\d{2}-\d{2})$', slug)
                date = ds.group(1) if ds else (time.strftime('%Y-%m-%d', time.strptime(d[0], '%B %d, %Y')) if d else None)
                if date and date[:7] == '%s-%s' % (y, mo):
                    seen[date] = (txt, url)
            if previous and any(date <= previous and url in h for date, (_, url) in seen.items()):
                break
            empty = empty + 1 if hit == 0 else 0
            if empty >= 2: break
        else:
            raise RuntimeError('press release history exceeded the page limit')
        F.write_csv(path, ['date', 'title', 'url'], [[d, *seen[d]] for d in sorted(seen)])
        return len(seen), max(seen)

    step('lfs', lfs)
    step('vacancies', simple('14100432', 'vacancies.csv', lambda r: {'Job vacancies': 'vac', 'Payroll employees': 'payroll', 'Job vacancy rate': 'vac_rate'}.get(r['Statistics']), lambda r: r['GEO'] == 'Canada'))
    step('core_vintages', core_vintages)
    def core_key(r):
        a = r['Alternative measures']
        if 'percent change' in a: return next((v for k, v in {'CPI-trim': 'trim', 'CPI-median': 'median', 'CPI-common': 'common'}.items() if k in a), None)
        if 'excluding eight' in a: return ('cpix' if 'indirect taxes' in a else 'cpi_ex8') + ('_sa' if 'seasonally adjusted' in a else '')
        return None
    step('core_current', simple('18100256', 'core_current.csv', core_key, lambda r: r['GEO'] == 'Canada' and r['REF_DATE'] >= '1984'))
    step('cpi_sa', simple('18100006', 'cpi_sa.csv', lambda r: r['Products and product groups'], lambda r: r['GEO'] == 'Canada'))
    step('cpi_parts', simple('18100004', 'cpi_parts.csv', lambda r: r['Products and product groups'], lambda r: r['GEO'] == 'Canada' and r['UOM'] == '2002=100' and r['REF_DATE'] >= '1984'))
    step('cpi_weights', weights)
    step('ippi', simple('18100265', 'ippi.csv', lambda r: r['North American Product Classification System (NAPCS)'] if r['North American Product Classification System (NAPCS)'].startswith('Total') else None, lambda r: r.get('GEO', 'Canada') == 'Canada'))
    step('rmpi', simple('18100268', 'rmpi.csv', lambda r: r['North American Product Classification System (NAPCS)'] if r['North American Product Classification System (NAPCS)'].startswith(('Total', 'Crude energy')) else None, lambda r: r.get('GEO', 'Canada') == 'Canada'))
    step('retail', simple('20100067', 'retail.csv', lambda r: {'Retail sales in current prices': 'nominal', 'Retail sales Chained Fisher volume index (scaled to equal 100 in 2017)': 'volume'}.get(r['Sales, price and volume']), lambda r: r['GEO'] == 'Canada' and r['North American Industry Classification System (NAICS)'].startswith('Retail trade [44')))
    step('accounts', simple('36100104', 'accounts.csv', lambda r: r['Estimates'], lambda r: r['GEO'] == 'Canada' and r['Prices'] == 'Chained (2017) dollars' and r['Seasonal adjustment'] == 'Seasonally adjusted at annual rates'))
    step('population', simple('17100009', 'population.csv', lambda r: 'pop', lambda r: r['GEO'] == 'Canada'))
    step('valet', valet)
    step('decisions', decisions)
    F.write_json(os.path.join(dst, 'manifest.json'), man)
    scratch.cleanup()
    return man


if __name__ == '__main__':
    main(sys.argv[1])
