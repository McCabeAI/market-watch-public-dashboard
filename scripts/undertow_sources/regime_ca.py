"""Ported from Undertow engine/datamap_fetch*.py (2026-12-15), unchanged except this line: run by scripts.undertow_sources.collect --groups regime.
Pull the Canadian sources named in docs/Undertow-Regime-Data-Map.md into compact files.

    python3 datamap_fetch.py <history dir>      -> <history dir>/regime/ca/*.csv + manifest.json

Statistics Canada full-table zips, Bank of Canada Valet series and the Bank's press release
listing (every fixed announcement date since December 2000). Nothing here is a model: it
only stores what was published, with release dates where the source keeps them.
Uses a plain client UA (StatCan and the Bank both refuse some browser strings).
"""
import csv, io, json, os, re, subprocess, sys, time, zipfile, tempfile, glob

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
        r = subprocess.run(['curl', '-s', '-L', '-m', '400', '-A', UA, '-o', path, '-w', '%{http_code}', url], capture_output=True, text=True)
        if r.stdout.strip() == '200' and os.path.getsize(path) > 200: return True
        time.sleep(2 * (i + 1))
    return False


def rows(tmp, pid):
    z = os.path.join(tmp, pid + '.zip')
    if not get(SC % pid, z): raise RuntimeError('download failed ' + pid)
    with zipfile.ZipFile(z) as zf:
        with zf.open(pid + '.csv') as f:
            yield from csv.DictReader(io.TextIOWrapper(f, encoding='utf-8-sig'))


def wide(out, path, first='date'):
    """out: {date: {col: value}} -> csv, columns sorted, dates sorted."""
    cols = sorted({c for d in out.values() for c in d})
    with open(path, 'w', newline='') as f:
        w = csv.writer(f); w.writerow([first] + cols)
        for d in sorted(out): w.writerow([d] + [out[d].get(c, '') for c in cols])
    return len(out), cols


def main(hist):
    dst = os.path.join(hist, 'regime', 'ca'); os.makedirs(dst, exist_ok=True); man = {'pulled': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'files': {}, 'errors': {}}
    tmp = tempfile.mkdtemp(prefix='datamap')

    def step(name, fn):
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
        short = {'trim': 'trim', 'median': 'median', 'common': 'common'}; n = 0; last = ''
        with open(os.path.join(dst, 'core_vintages.csv'), 'w', newline='') as f:
            w = csv.writer(f); w.writerow(['ref', 'measure', 'release', 'value'])
            for r in rows(tmp, '18100259'):
                if not r['VALUE']: continue
                m = next((v for k, v in short.items() if 'CPI-' + k in r['Alternative measures'] and 'percent change' in r['Alternative measures']), None)
                if not m: continue
                rel = time.strftime('%Y-%m-%d', time.strptime(r['Release'], '%B %d, %Y'))
                w.writerow([r['REF_DATE'], m, rel, r['VALUE']]); n += 1; last = max(last, rel)
        return n, last

    def weights():
        out = {}
        for r in rows(tmp, '18100007'):
            if r['GEO'] != 'Canada' or r['Price period of weight'] != 'Weight at basket link month prices' or r['Geographic distribution of weight'] != 'Distribution to selected geographies' or not r['VALUE']: continue
            out.setdefault(r['REF_DATE'], {})[r['Products and product groups']] = r['VALUE']
        n, _ = wide(out, os.path.join(dst, 'cpi_weights.csv'), 'basket'); return n, max(out)

    def valet():
        out = {}; bad = []
        for sid in VALET_IDS:
            p = os.path.join(tmp, sid + '.csv')
            if not get(VALET % sid, p, 2): bad.append(sid); continue
            txt = open(p, encoding='utf-8-sig').read(); i = txt.find('"date"')
            if i < 0: bad.append(sid); continue
            for r in csv.DictReader(io.StringIO(txt[i:])):
                v = r.get(sid)
                if v not in (None, ''): out.setdefault(r['date'], {})[sid] = v
        if bad: man['errors']['valet_missing'] = bad
        n, _ = wide(out, os.path.join(dst, 'valet.csv')); return n, max(out)

    def decisions():
        seen = {}; empty = 0
        for page in range(1, 400):
            p = os.path.join(tmp, 'pr.html')
            if not get('https://www.bankofcanada.ca/press/press-releases/?mt_page=%d' % page, p, 2): break
            h = open(p, encoding='utf8', errors='ignore').read(); hit = 0
            for m in re.finditer(r'<a[^>]+href="(https://www\.bankofcanada\.ca/(\d{4})/(\d{2})/([^"/]+)/)"[^>]*>(.*?)</a>', h, flags=re.S):
                url, y, mo, slug, txt = m.groups(); txt = re.sub('<[^>]+>', '', txt).strip(); hit += 1
                if not ('fad-press-release' in slug or re.search(r'overnight rate|bank rate|policy rate|policy interest rate', txt, re.I)): continue
                if re.search(r'schedule|announces dates|dates for|publication dates', txt, re.I): continue
                ctx = h[max(0, m.start() - 600):m.end() + 600]
                d = re.findall(r'((?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4})', ctx)
                ds = re.search(r'(\d{4}-\d{2}-\d{2})$', slug)
                date = ds.group(1) if ds else (time.strftime('%Y-%m-%d', time.strptime(d[0], '%B %d, %Y')) if d else None)
                if date and date[:7] == '%s-%s' % (y, mo): seen[date] = (txt, url)
            empty = empty + 1 if hit == 0 else 0
            if empty >= 2: break
        with open(os.path.join(dst, 'decisions_raw.csv'), 'w', newline='') as f:
            w = csv.writer(f); w.writerow(['date', 'title', 'url'])
            for d in sorted(seen): w.writerow([d, seen[d][0], seen[d][1]])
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
    json.dump(man, open(os.path.join(dst, 'manifest.json'), 'w'), indent=1)
    for f in glob.glob(os.path.join(tmp, '*')): os.remove(f)
    os.rmdir(tmp); print('errors', man['errors'])


if __name__ == '__main__':
    main(sys.argv[1])
