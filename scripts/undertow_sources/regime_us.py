"""Ported from Undertow engine/datamap_fetch*.py (2026-12-15), run by scripts.undertow_sources.collect --groups regime.
Pull the United States sources for the data map read into compact files.

    python3 datamap_fetch_us.py <history dir> [step,step]   -> <history dir>/regime/us/*.csv + manifest.json

FRED (current revised data, one file per series in regime/us/fred/), ALFRED month-end vintages of
real consumer spending and core PCE prices (as published), the Philadelphia Fed's Greenbook output gap
file (the Fed staff's own estimate, benchmark only), and FOMC meeting dates from federalreserve.gov.
Nothing here is a model: it only stores what was published.
Uses a plain client UA (FRED resets HTTP/2 for browser strings). Polite: one request at a time, short sleeps.
"""
import csv, io, json, math, os, re, subprocess, sys, time, tempfile
from concurrent.futures import ThreadPoolExecutor

from scripts.undertow_sources import fetch as F
from datetime import date, timedelta

UA = 'curl/8.5.0'
FRED = 'https://fred.stlouisfed.org/graph/fredgraph.csv?id=%s&cosd=1960-01-01'
ALFRED = 'https://alfred.stlouisfed.org/graph/alfredgraph.csv?id=%s&vintage_date=%s'
GB = 'https://www.philadelphiafed.org/-/media/FRBP/Assets/Surveys-And-Data/greenbook-data/Greenbook_Output_Gap_DH_Web.xlsx'
FOMC_NOW = 'https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm'
FOMC_OLD = 'https://www.federalreserve.gov/monetarypolicy/fomchistorical%d.htm'

# every FRED id the module reads (see datamap_us.py for what each is used for)
FRED_IDS = [
    # spare capacity
    'UNRATE', 'LNS12300060', 'JTSJOL', 'UNEMPLOY', 'TCU', 'AWHI', 'AWHAETP', 'PAYEMS', 'CNP16OV', 'CIVPART',
    # demand
    'PCEC96', 'PCECC96', 'LB0000031Q020SBEA', 'FINSLC1', 'RRSFS', 'GDPC1', 'GDPPOT',
    # inflation
    'PCEPILFE', 'PCEPI', 'PCETRIM12M159SFRBDAL', 'MEDCPIM094SFRBCLE', 'CPIAUCSL', 'CUSR0000SAS', 'CUSR0000SAC', 'CUSR0000SAH1', 'CUSR0000SEHA',
    'CPIENGSL', 'CUSR0000SETB01', 'CUSR0000SASL2RS',
    # breadth components (non-overlapping CPI groups)
    'CUSR0000SAF11', 'CUSR0000SEFV', 'CUSR0000SAF116', 'CUSR0000SEHC', 'CUSR0000SEHB', 'CUSR0000SAH21', 'CUSR0000SEHG', 'CUSR0000SAH3',
    'CPIAPPSL', 'CUSR0000SETB', 'CUSR0000SETG', 'CUSR0000SAM1', 'CUSR0000SAM2', 'CPIRECSL', 'CPIEDUSL', 'CUSR0000SAG1',
    # shock
    'IR', 'PPIACO', 'DTWEXBGS', 'TWEXBMTH', 'AHETPI', 'MICH', 'WPSFD4131', 'PPILFE',
    # policy and credit
    'DFEDTARU', 'DFEDTAR', 'DGS2', 'DGS1', 'MORTGAGE30US', 'BAMLH0A2HYBEY', 'DRTSCILM',
]
# as-published vintages from ALFRED: (id, first month-end to ask for)
VINTAGES = [('PCEPILFE', '2000-07-31'), ('PCEC96', '1994-01-31')]
KEEP = 30          # observations kept from the end of each vintage (enough for 12-month and 3-on-3 growth)


def get(url, path, tries=2, timeout=15):
    for i in range(tries):
        r = subprocess.run(['curl', '-s', '-L', '-m', str(timeout), '-A', UA, '-o', path, '-w', '%{http_code}', url], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip() == '200' and os.path.exists(path) and os.path.getsize(path) > 100: return True
        if r.stdout.strip() in ('400', '404'): return False
        if i + 1 < tries: time.sleep(1)
    return False


def month_ends(start, end):
    y, m = int(start[:4]), int(start[5:7]); out = []
    while True:
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1); d = date(ny, nm, 1) - timedelta(days=1)
        if d > end: return out
        out.append(d.isoformat()); y, m = ny, nm


def main(hist, only=None, *, refresh=None, fred_reader=None):
    dst = os.path.join(hist, 'regime', 'us'); fdir = os.path.join(dst, 'fred'); os.makedirs(fdir, exist_ok=True)
    man = {'pulled': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'files': {}, 'failed': {}, 'vintage_attempts': {}}
    scratch = tempfile.TemporaryDirectory(prefix='datamap_us')
    tmp = scratch.name

    mp = os.path.join(dst, 'manifest.json')
    if refresh is not None and os.path.isfile(mp):
        with open(mp, encoding='utf-8') as f:
            previous = json.load(f)
        man['files'].update(previous['files'])
        man['failed'].update(previous.get('failed', {}))
        man['vintage_attempts'].update(previous.get('vintage_attempts', {}))

    def related(name, key):
        return key == name or key.startswith(name + '_') or (
            name == 'decisions' and key.startswith('fomc_')
        )

    def due(name):
        if refresh is None or name not in man['files'] or any(related(name, k) for k in man['failed']):
            return True
        if name.startswith('fred_'):
            path = os.path.join(fdir, name.removeprefix('fred_') + '.csv')
        else:
            path = os.path.join(dst, ('decisions_raw' if name == 'decisions' else name) + '.csv')
        if not os.path.isfile(path):
            return True
        # These discontinued FRED series have no new releases.
        interval = 36500 if name == 'greenbook_gap' else 90 if name in {
            'fred_DFEDTAR', 'fred_PPILFE', 'fred_TWEXBMTH',
        } else 1
        return refresh.should_run(f'regime/us/{name}', interval_days=interval)

    def step(name, fn):
        if not due(name):
            return
        key = f'regime/us/{name}'
        for error in list(man['failed']):
            if related(name, error):
                man['failed'].pop(error)
        try:
            n, last = fn()
            man['files'][name] = {'rows': n, 'last': last}
            if refresh is not None and not any(related(name, k) for k in man['failed']):
                refresh.record(key, [n, last])
            print('ok', name, n, last, flush=True)
        except Exception as e:
            man['failed'][name] = repr(e)[:200]
            print('FAILED', name, repr(e)[:200], flush=True)
        F.write_json(mp, man)


    def fred(sid):
        def go():
            p = os.path.join(tmp, sid + '.csv')
            path = os.path.join(fdir, sid + '.csv')
            previous = {}
            if refresh is not None and os.path.isfile(path):
                with open(path, encoding='utf-8', newline='') as f:
                    previous = {r['date']: r['value'] for r in csv.DictReader(f)}
            url = FRED % sid
            if previous:
                # FRED rolls the single-B yield off after three years. Request two
                # years of overlap so the oldest saved dates can age out at the
                # source without weakening the truncation checks below.
                years = 2 if sid == 'BAMLH0A2HYBEY' else 5
                start = date.fromisoformat(max(previous)) - timedelta(days=years * 366)
                url = url.replace('1960-01-01', max(start.isoformat(), '1960-01-01'))
            if fred_reader is not None:
                F.atomic_write(p, fred_reader.get_csv(url))
            elif not get(url, p):
                raise RuntimeError('download failed ' + sid)
            with open(p, encoding='utf-8-sig', newline='') as f:
                reader = csv.reader(f, strict=True)
                if next(reader, None) != ['observation_date', sid]:
                    raise ValueError('unexpected FRED series ' + sid)
                rows = {}
                for row in reader:
                    obs_date, value = row
                    if date.fromisoformat(obs_date).isoformat() != obs_date or obs_date in rows:
                        raise ValueError('invalid or duplicate FRED date ' + obs_date)
                    if value in ('', '.'):
                        continue
                    if not math.isfinite(float(value)):
                        raise ValueError('non-finite FRED observation ' + sid)
                    rows[obs_date] = value
            if not rows:
                raise ValueError('missing or truncated FRED observations ' + sid)
            if previous:
                overlap = {day for day in previous if day >= start.isoformat()}
                if min(rows) > min(overlap) or max(previous) not in rows or len(overlap.intersection(rows)) < len(overlap) * 0.9:
                    raise ValueError('missing or truncated FRED observations ' + sid)
            previous.update(rows)
            F.write_csv(path, ['date', 'value'], sorted(previous.items()))
            return len(previous), max(previous)
        return go

    def vintages(sid, first):
        """Month-end vintages: the series as it stood on each month-end (ALFRED serves at most 12 vintages a request)."""
        def go():
            path = os.path.join(dst, 'vint_%s.csv' % sid.lower())
            # Vintage observations are immutable. Retry gaps and collect newly
            # completed month-ends, retaining every previously stored vintage.
            storage = {}
            if os.path.isfile(path):
                with open(path, encoding='utf-8-sig', newline='') as f:
                    for r in csv.DictReader(f):
                        storage.setdefault(r['vintage'], {})[r['ref']] = r['value']
            as_of = refresh.today if refresh is not None else date.today()
            gaps = [d for d in month_ends(first, as_of) if d not in storage]
            attempts = man['vintage_attempts'].setdefault(sid, {})
            recent = (as_of - timedelta(days=93)).isoformat()
            day = as_of.isoformat()

            def deferred(vintage):
                state = attempts.get(vintage, {})
                return vintage < recent and state.get('count', 0) >= 3 and (
                    as_of - date.fromisoformat(state['last'])
                ).days < 30

            def eligible(vintage):
                return attempts.get(vintage, {}).get('last') != day and not deferred(vintage)

            def save_vintages():
                F.write_csv(path, ['vintage', 'ref', 'value'], [
                    (v, ref, value) for v in sorted(storage)
                    for ref, value in sorted(storage[v].items())
                ])

            def parse_vintages(p, chunk):
                with open(p, encoding='utf-8-sig', newline='') as f:
                    rows = list(csv.reader(f, strict=True))
                if not rows or not rows[0] or rows[0][0] not in ('observation_date', 'DATE'):
                    raise ValueError('invalid ALFRED CSV header')
                parsed = {}
                for j, col in enumerate(rows[0][1:], start=1):
                    match = re.fullmatch(re.escape(sid) + r'_(\d{4})(\d{2})(\d{2})', col)
                    if not match:
                        continue
                    vintage = '-'.join(match.groups())
                    if vintage not in chunk:
                        continue
                    obs = [(r[0][:7], r[j]) for r in rows[1:] if len(r) > j and r[j] not in ('', '.')]
                    if obs and all(re.fullmatch(r'\d{4}-\d{2}', ref) and math.isfinite(float(value))
                                   for ref, value in obs):
                        parsed[vintage] = dict(obs[-KEEP:])
                return parsed

            requested = [v for v in gaps if eligible(v)]
            resuming = bool(storage or attempts)
            if resuming:
                # Fetch new month-ends before retrying historical gaps.
                requested = sorted(requested, key=lambda v: (v < recent, v in attempts, v))
            while requested:
                retry = requested[0] in attempts
                size = 6 if retry else 12
                timeout = 25 if retry else 10
                chunk = requested[:size]
                older = chunk[0] < recent
                for index, vintage in enumerate(chunk):
                    same_attempt = (vintage in attempts) == retry
                    same_priority = not resuming or (vintage < recent) == older
                    if not (same_attempt and same_priority):
                        chunk = chunk[:index]
                        break
                requested = requested[len(chunk):]
                path_tmp = os.path.join(tmp, 'alf.csv')
                url = ALFRED % (','.join([sid] * len(chunk)), ','.join(chunk))
                reason = 'request failed'
                if get(url, path_tmp, 1, timeout):
                    try:
                        parsed = parse_vintages(path_tmp, chunk)
                    except (ValueError, csv.Error, UnicodeError):
                        reason = 'invalid CSV'
                    else:
                        storage.update(parsed)
                        reason = 'date missing from response'
                if any(v in storage for v in chunk):
                    save_vintages()
                if refresh is not None:
                    for vintage in chunk:
                        if vintage in storage:
                            attempts.pop(vintage, None)
                        else:
                            count = attempts.get(vintage, {}).get('count', 0) + 1
                            attempts[vintage] = {'last': day, 'count': count, 'reason': reason}
                    F.write_json(mp, man)
                time.sleep(0.3)
            missing = [v for v in gaps if v not in storage]
            if missing:
                reasons = {}
                for vintage in missing:
                    reason = attempts.get(vintage, {}).get('reason', 'no recorded attempt')
                    reasons[reason] = reasons.get(reason, 0) + 1
                details = ', '.join(f'{n} {reason}' for reason, n in sorted(reasons.items()))
                man['failed']['vint_%s_dates' % sid.lower()] = (
                    f'{len(missing)} unavailable month-ends ({missing[0]} to {missing[-1]}), '
                    f'{sum(map(deferred, missing))} old gaps awaiting monthly retry ({details})'
                )
            if not storage:
                raise ValueError('no valid ALFRED vintage observations')
            return sum(map(len, storage.values())), max(storage)
        return go

    def greenbook():
        import pandas as pd
        p = os.path.join(tmp, 'gb.xlsx')
        if not get(GB, p): raise RuntimeError('download failed greenbook')
        d = pd.read_excel(p, header=None); out = []
        for j in range(1, d.shape[1]):
            h = str(d.iloc[0, j]); m = re.search(r'(\d{2})(\d{2})(\d{2})$', h)
            if not m: continue
            yy = int(m.group(1)); gbd = '%d-%s-%s' % (1900 + yy if yy > 50 else 2000 + yy, m.group(2), m.group(3))
            for i in range(1, d.shape[0]):
                q, v = str(d.iloc[i, 0]), d.iloc[i, j]
                if pd.notna(v) and re.match(r'\d{4}:0[1-4]$', q): out.append((gbd, q.replace(':0', 'Q'), float(v)))
        F.write_csv(os.path.join(dst, 'greenbook_gap.csv'), ['greenbook', 'quarter', 'gap'], out)
        return len(out), max(r[0] for r in out)

    MON = {m: i + 1 for i, m in enumerate(['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'])}
    ABB = {k[:3]: v for k, v in MON.items()}

    def last_day(year, mon_txt, day_txt):
        """'March', '17-18*' -> 2026-03-18; 'Apr/May', '30-1' -> May 1; 'January 31-February 1' handled by caller."""
        ms = [ABB[x.strip()[:3]] for x in mon_txt.split('/') if x.strip()[:3] in ABB]
        ds = [int(x) for x in re.findall(r'\d+', day_txt)]
        if not ms or not ds: return None
        return date(year, ms[-1], ds[-1]).isoformat()

    def decisions():
        path = os.path.join(dst, 'decisions_raw.csv')
        rows = {}
        if os.path.isfile(path):
            with open(path, encoding='utf-8-sig', newline='') as f:
                rows = {r['date']: (int(r['scheduled']), r['title'], r['url']) for r in csv.DictReader(f)}
        loaded = {v[2] for v in rows.values()}
        for yr in range(1994, 2021):                                       # historical pages
            if FOMC_OLD % yr in loaded:
                continue
            p = os.path.join(tmp, 'h%d.html' % yr)
            if not get(FOMC_OLD % yr, p, 2): man['failed']['fomc_%d' % yr] = 'download failed'; continue
            h = open(p, encoding='utf8', errors='ignore').read()
            for m in re.finditer(r'<h5[^>]*>(.*?)</h5>', h, re.S):
                t = re.sub(r'\s+', ' ', re.sub('<[^>]+>', '', m.group(1))).strip()
                mm = re.match(r'([A-Z][a-z]+(?:/[A-Z][a-z]+)?)\s+(\d+)(?:\s*-\s*(?:([A-Z][a-z]+)\s+)?(\d+))?\s+(.*?)\s*-\s*(\d{4})$', t)
                if not mm: continue
                mon1, d1, mon2, d2, kind, y = mm.groups()
                dd = last_day(int(y), mon2 or mon1, d2 or d1)                  # 'April/May 30-1' -> May 1; 'January 31-February 1' -> February 1
                if not dd: continue
                sched = 1 if re.fullmatch(r'Meeting', kind.strip()) else 0
                rows[dd] = (sched, t, FOMC_OLD % yr)
            if not any(r[2] == FOMC_OLD % yr for r in rows.values()):
                man['failed']['fomc_%d' % yr] = 'no historical meeting dates parsed'
            elif refresh is not None:
                F.write_csv(path, ['date', 'scheduled', 'title', 'url'], [[d, *rows[d]] for d in sorted(rows)])
            time.sleep(0.3)
        p = os.path.join(tmp, 'cal.html')
        if not get(FOMC_NOW, p): raise RuntimeError('download failed calendar')
        h = open(p, encoding='utf8', errors='ignore').read()
        heads = [(int(m.group(1)), m.start()) for m in re.finditer(r'(\d{4}) FOMC Meetings', h)]
        fresh = {}
        for yr, pos in heads:
            end = min([q for _, q in heads if q > pos] + [len(h)]); seg = h[pos:end]
            for m in re.finditer(r'fomc-meeting__month[^>]*>\s*<strong>(.*?)</strong>.*?fomc-meeting__date[^>]*>(.*?)</div>', seg, re.S):
                mon_txt = re.sub('<[^>]+>', '', m.group(1)).strip(); day_txt = re.sub(r'\s+', ' ', re.sub('<[^>]+>', ' ', m.group(2))).strip()
                d = last_day(yr, mon_txt, day_txt.split('(')[0])
                if not d: continue
                sched = 0 if re.search(r'unscheduled|notation|conference call', day_txt, re.I) else 1
                fresh[d] = (sched, '%s %s %d' % (mon_txt, day_txt, yr), FOMC_NOW)
        if not fresh:
            raise RuntimeError('no current FOMC meeting dates parsed')
        rows.update(fresh)
        sd = sorted(d for d in rows if rows[d][0] == 1)                    # two 'meetings' a day or so apart (2003-09-15/16): the later one is the decision
        for a, b in zip(sd, sd[1:]):
            if (date.fromisoformat(b) - date.fromisoformat(a)).days <= 3: rows[a] = (0, rows[a][1] + ' (followed by the scheduled meeting)', rows[a][2])
        F.write_csv(path, ['date', 'scheduled', 'title', 'url'], [[d, *rows[d]] for d in sorted(rows)])
        return len(rows), max(rows)

    plan = [('fred_' + sid, fred(sid)) for sid in FRED_IDS] + [('vint_' + sid.lower(), vintages(sid, first)) for sid, first in VINTAGES] + [('greenbook_gap', greenbook), ('decisions', decisions)]
    if only:                                                                # refresh some steps, keep the rest of the manifest
        mp = os.path.join(dst, 'manifest.json')
        if os.path.exists(mp):
            with open(mp, encoding='utf-8') as f:
                old = json.load(f)
            man['files'] = old['files']
            man['failed'] = {
                k: v for k, v in old.get('failed', {}).items()
                if k not in only and not any(k.startswith(o + '_') for o in only)
                and not ('decisions' in only and k.startswith('fomc_'))
            }
        plan = [(n, fn) for n, fn in plan if n in only]
    if refresh is not None:
        # Series write distinct files. Keep manifest and checkpoints on this thread.
        with ThreadPoolExecutor(max_workers=4) as pool:
            pending = [(name, pool.submit(fn)) for name, fn in plan if name.startswith('fred_') and due(name)]
            for name, future in pending:
                step(name, future.result)
        plan = [(name, fn) for name, fn in plan if not name.startswith('fred_')]
    for name, fn in plan:
        step(name, fn)
    F.write_json(os.path.join(dst, 'manifest.json'), man)
    scratch.cleanup()
    return man


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2].split(',') if len(sys.argv) > 2 else None)     # optional: comma-separated step names, e.g. decisions,greenbook_gap

