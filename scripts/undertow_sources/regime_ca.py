"""Ported from Undertow engine/datamap_fetch*.py (2026-12-15), run by scripts.undertow_sources.collect --groups regime.
Pull the Canadian sources named in docs/Undertow-Regime-Data-Map.md into compact files.

    python3 datamap_fetch.py <history dir>      -> <history dir>/regime/ca/*.csv + manifest.json

Statistics Canada full-table zips, Bank of Canada Valet series and the Bank's press release
listing (every fixed announcement date since December 2000). Nothing here is a model: it
only stores what was published, with release dates where the source keeps them.
Uses a plain client UA (StatCan and the Bank both refuse some browser strings).
"""
import csv, io, json, os, re, subprocess, sys, time, zipfile, tempfile

from datetime import timedelta
from pathlib import Path

from scripts.undertow_sources import fetch as F
from scripts.undertow_sources.catalog_collect import observation_period, observations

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


def statcan_validator(pid):
    result = subprocess.run(
        ['curl', '--fail', '--silent', '--location', '--head', '--max-time', '12', '-A', UA, SC % pid],
        capture_output=True, text=True,
    )
    if result.returncode:
        return None
    # Curl includes redirect/proxy headers. Use the final response only.
    response = re.split(r'(?m)^HTTP/[^\n]+\n', result.stdout)[-1]
    headers = {key.lower(): value.strip() for key, value in re.findall(r'(?m)^([^:\n]+): ([^\n]+)', response)}
    return headers.get('etag') or headers.get('last-modified')


def rows(tmp, pid):
    z = os.path.join(tmp, pid + '.zip')
    F.download_to(SC % pid, z)
    with zipfile.ZipFile(z) as zf:
        with zf.open(pid + '.csv') as f:
            yield from csv.DictReader(io.TextIOWrapper(f, encoding='utf-8-sig'))


def wide(out, path, first='date'):
    """out: {date: {col: value}} -> csv, columns sorted, dates sorted."""
    if not out:
        raise ValueError('no observations to write')
    cols = sorted({c for d in out.values() for c in d})
    F.write_csv(path, [first] + cols, [
        [day] + [out[day].get(col, '') for col in cols] for day in sorted(out)
    ])
    return len(out), cols


def main(hist, only=None, *, refresh=None):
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

    mp = os.path.join(dst, 'manifest.json')
    man['statcan'] = {}
    if refresh is not None and os.path.isfile(mp):
        with open(mp, encoding='utf-8') as f:
            previous = json.load(f)
        man['files'].update(previous['files'])
        man['errors'].update(previous.get('errors', {}))
        man['statcan'].update(previous.get('statcan', {}))

    def step(name, fn, *, table=None):
        if only and name not in only:
            return
        def related(key):
            return key == name or key.startswith(name + '_') or (
                name in ('decisions', 'media_statements') and key.startswith(('fomc_', 'media_'))
            )
        key = f'regime/ca/{name}'
        path = os.path.join(dst, ('decisions_raw' if name == 'decisions' else name) + '.csv')
        if (refresh is not None and name in man['files'] and os.path.isfile(path)
                and not any(related(k) for k in man['errors'])
                and not refresh.should_run(key)):
            return
        for error in list(man['errors']):
            if related(error):
                man['errors'].pop(error)
        try:
            validator = statcan_validator(table) if refresh is not None and table else None
            cached = man['files'].get(name)
            if validator and cached and os.path.isfile(path) and man['statcan'].get(table) == validator:
                n, last = cached['rows'], cached['last']
            else:
                n, last = fn()
                if table:
                    if validator:
                        man['statcan'][table] = validator
                    else:
                        man['statcan'].pop(table, None)
            man['files'][name] = {'rows': n, 'last': last}
            if refresh is not None and not any(related(k) for k in man['errors']):
                refresh.record(key, [n, last])
            print('ok', name, n, last, flush=True)
        except Exception as e:
            man['errors'][name] = repr(e)[:200]
            print('FAILED', name, repr(e)[:200], flush=True)
        F.write_json(mp, man)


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
        if not values:
            raise ValueError('no core CPI vintages to write')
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
        def regime_label(label):
            # The derived wide file uses ISO dates for daily and monthly data.
            # Quarterly source labels stay distinct for the Undertow reader.
            return label + '-01' if re.fullmatch(r'\d{4}-\d{2}', label) else label

        out = {}
        if os.path.isfile(path):
            with open(path, newline='', encoding='utf-8-sig') as f:
                for row in csv.DictReader(f):
                    label = regime_label(row.pop('date'))
                    out.setdefault(label, {}).update({sid: value for sid, value in row.items() if value})
        bad = []
        for sid in VALET_IDS:
            p = os.path.join(tmp, sid + '.csv')
            url = VALET % sid
            stored = [observation_period(ref, "boc_valet") for ref, series in out.items() if series.get(sid)]
            if refresh is not None and stored:
                start = max(stored) - timedelta(days=5 * 366)
                url = url.replace('1980-01-01', max(start.isoformat(), '1980-01-01'))
            if not get(url, p, 2):
                bad.append(sid)
                continue
            try:
                _, header, values = observations(Path(p).read_bytes(), "boc_valet", [sid])
                if header[0].lower() != "date":
                    raise ValueError("expected a dated Valet series")
                valid = {period: row for period, row in values.items() if row[1] not in ("", ".")}
                if not valid or (stored and max(valid) < max(stored)):
                    raise ValueError("Valet response predates saved observations")
            except (OSError, UnicodeError, ValueError, csv.Error):
                bad.append(sid)
                continue
            for ref, value in valid.values():
                out.setdefault(regime_label(ref), {})[sid] = value
        if bad:
            man['errors']['valet_missing'] = bad
        if len(bad) == len(VALET_IDS):
            raise RuntimeError('no Valet series returned')
        n, _ = wide(out, path)
        return n, max(out, key=lambda label: (observation_period(label, 'boc_valet'), label))

    def decisions():
        path = os.path.join(dst, 'decisions_raw.csv')
        seen = {}
        if os.path.isfile(path):
            with open(path, newline='', encoding='utf-8-sig') as f:
                seen = {r['date']: (r['title'], r['url']) for r in csv.DictReader(f)}
        previous = max(seen, default='')
        # Scan only the latest release pages once the historical file exists.
        pages_seen = set()
        bootstrap = os.path.join(dst, 'decisions-bootstrap.json')
        completed = os.path.isfile(bootstrap)
        resume = 1
        if completed:
            with open(bootstrap, encoding='utf-8') as f:
                state = json.load(f)
            completed = state['complete']
            # Revisit a little overlap because new publications can move the page boundary.
            resume = max(1, state.get('next_page', 1) - 2)
        # Pull the head page even when an interrupted backfill is deep in the archive.
        budget = 75 if refresh is not None else 400
        deadline = time.monotonic() + 180
        pages = range(resume, resume + budget)
        if resume > 1:
            pages = (1, *pages)
        for page in pages:
            p = os.path.join(tmp, 'pr.html')
            if not get('https://www.bankofcanada.ca/press/press-releases/?mt_page=%d' % page, p, 2):
                raise RuntimeError(f'press releases page {page} unavailable')
            with open(p, encoding='utf8', errors='ignore') as f:
                h = f.read()
            if not re.search(r'Press releases', h, re.I):
                raise RuntimeError(f'Bank of Canada page {page} did not contain the press releases listing')
            links = list(re.finditer(r'<a[^>]+href="(https://www\.bankofcanada\.ca/(\d{4})/(\d{2})/([^"/]+)/)"[^>]*>(.*?)</a>', h, flags=re.S))
            fingerprint = tuple(m.group(1) for m in links)
            if fingerprint and fingerprint in pages_seen:
                raise RuntimeError('Bank of Canada repeated a press releases page')
            pages_seen.add(fingerprint)
            for m in links:
                url, y, mo, slug, txt = m.groups(); txt = re.sub('<[^>]+>', '', txt).strip()
                if not ('fad-press-release' in slug or re.search(r'overnight rate|bank rate|policy rate|policy interest rate', txt, re.I)): continue
                if re.search(r'schedule|announces dates|dates for|publication dates', txt, re.I): continue
                ctx = h[max(0, m.start() - 600):m.end() + 600]
                d = re.findall(r'((?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4})', ctx)
                ds = re.search(r'(\d{4}-\d{2}-\d{2})$', slug)
                date = ds.group(1) if ds else (time.strftime('%Y-%m-%d', time.strptime(d[0], '%B %d, %Y')) if d else None)
                if date and date[:7] == '%s-%s' % (y, mo):
                    seen[date] = (txt, url)
            if seen:
                F.write_csv(path, ['date', 'title', 'url'], [[d, *seen[d]] for d in sorted(seen)])
            if completed and previous and any(date <= previous and url in h for date, (_, url) in seen.items()):
                break
            next_page = re.search(r'class="next page-numbers"[^>]*href="[^"]*mt_page=(\d+)', h)
            if not next_page:
                break
            if int(next_page.group(1)) != page + 1:
                raise RuntimeError(f'Bank of Canada page {page} returned an unexpected next page')
            if not completed and refresh is not None and page >= resume:
                F.write_json(bootstrap, {'complete': False, 'next_page': page + 1})
                if time.monotonic() >= deadline and page > resume + 2:
                    raise RuntimeError('Bank of Canada bootstrap paused at its time budget')
        else:
            raise RuntimeError('Bank of Canada history paused at the page budget')
        if not seen:
            raise RuntimeError('no Bank of Canada decisions parsed')
        if refresh is not None:
            F.write_json(bootstrap, {'complete': True})
        F.write_csv(path, ['date', 'title', 'url'], [[d, *seen[d]] for d in sorted(seen)])
        return len(seen), max(seen)

    step('lfs', lfs, table='14100287')
    step('vacancies', simple('14100432', 'vacancies.csv', lambda r: {'Job vacancies': 'vac', 'Payroll employees': 'payroll', 'Job vacancy rate': 'vac_rate'}.get(r['Statistics']), lambda r: r['GEO'] == 'Canada'), table='14100432')
    step('core_vintages', core_vintages, table='18100259')
    def core_key(r):
        a = r['Alternative measures']
        if 'percent change' in a: return next((v for k, v in {'CPI-trim': 'trim', 'CPI-median': 'median', 'CPI-common': 'common'}.items() if k in a), None)
        if 'excluding eight' in a: return ('cpix' if 'indirect taxes' in a else 'cpi_ex8') + ('_sa' if 'seasonally adjusted' in a else '')
        return None
    step('core_current', simple('18100256', 'core_current.csv', core_key, lambda r: r['GEO'] == 'Canada' and r['REF_DATE'] >= '1984'), table='18100256')
    step('cpi_sa', simple('18100006', 'cpi_sa.csv', lambda r: r['Products and product groups'], lambda r: r['GEO'] == 'Canada'), table='18100006')
    step('cpi_parts', simple('18100004', 'cpi_parts.csv', lambda r: r['Products and product groups'], lambda r: r['GEO'] == 'Canada' and r['UOM'] == '2002=100' and r['REF_DATE'] >= '1984'), table='18100004')
    step('cpi_weights', weights, table='18100007')
    step('ippi', simple('18100265', 'ippi.csv', lambda r: r['North American Product Classification System (NAPCS)'] if r['North American Product Classification System (NAPCS)'].startswith('Total') else None, lambda r: r.get('GEO', 'Canada') == 'Canada'), table='18100265')
    step('rmpi', simple('18100268', 'rmpi.csv', lambda r: r['North American Product Classification System (NAPCS)'] if r['North American Product Classification System (NAPCS)'].startswith(('Total', 'Crude energy')) else None, lambda r: r.get('GEO', 'Canada') == 'Canada'), table='18100268')
    step('retail', simple('20100067', 'retail.csv', lambda r: {'Retail sales in current prices': 'nominal', 'Retail sales Chained Fisher volume index (scaled to equal 100 in 2017)': 'volume'}.get(r['Sales, price and volume']), lambda r: r['GEO'] == 'Canada' and r['North American Industry Classification System (NAICS)'].startswith('Retail trade [44')), table='20100067')
    step('accounts', simple('36100104', 'accounts.csv', lambda r: r['Estimates'], lambda r: r['GEO'] == 'Canada' and r['Prices'] == 'Chained (2017) dollars' and r['Seasonal adjustment'] == 'Seasonally adjusted at annual rates'), table='36100104')
    step('population', simple('17100009', 'population.csv', lambda r: 'pop', lambda r: r['GEO'] == 'Canada'), table='17100009')
    step('valet', valet)
    step('decisions', decisions)
    F.write_json(os.path.join(dst, 'manifest.json'), man)
    scratch.cleanup()
    return man


if __name__ == '__main__':
    main(sys.argv[1])

