"""Ported from Undertow engine/datamap_fetch*.py (2026-12-15), unchanged except this line: run by scripts.undertow_sources.collect --groups regime.
Pull the United States sources for the data map read into compact files.

    python3 datamap_fetch_us.py <history dir> [step,step]   -> <history dir>/regime/us/*.csv + manifest.json

FRED (current revised data, one file per series in regime/us/fred/), ALFRED month-end vintages of
real consumer spending and core PCE prices (as published), the Philadelphia Fed's Greenbook output gap
file (the Fed staff's own estimate, benchmark only), and FOMC meeting dates from federalreserve.gov.
Nothing here is a model: it only stores what was published.
Uses a plain client UA (FRED resets HTTP/2 for browser strings). Polite: one request at a time, short sleeps.
"""
import csv, io, json, os, re, subprocess, sys, time, tempfile, glob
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


def get(url, path, tries=3, timeout=180):
    for i in range(tries):
        r = subprocess.run(['curl', '-s', '-L', '-m', str(timeout), '-A', UA, '-o', path, '-w', '%{http_code}', url], capture_output=True, text=True)
        if r.stdout.strip() == '200' and os.path.exists(path) and os.path.getsize(path) > 100: return True
        if r.stdout.strip() == '404': return False
        time.sleep(2 * (i + 1))
    return False


def month_ends(start, end):
    y, m = int(start[:4]), int(start[5:7]); out = []
    while True:
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1); d = date(ny, nm, 1) - timedelta(days=1)
        if d > end: return out
        out.append(d.isoformat()); y, m = ny, nm


def main(hist, only=None):
    dst = os.path.join(hist, 'regime', 'us'); fdir = os.path.join(dst, 'fred'); os.makedirs(fdir, exist_ok=True)
    man = {'pulled': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'files': {}, 'failed': {}}
    tmp = tempfile.mkdtemp(prefix='datamap_us')

    def step(name, fn):
        try:
            n, last = fn(); man['files'][name] = {'rows': n, 'last': last}; print('ok', name, n, last, flush=True)
        except Exception as e:
            man['failed'][name] = repr(e)[:200]; print('FAILED', name, repr(e)[:200], flush=True)

    def fred(sid):
        def go():
            p = os.path.join(tmp, sid + '.csv')
            if not get(FRED % sid, p): raise RuntimeError('download failed ' + sid)
            txt = open(p, encoding='utf-8-sig').read()
            if not txt.startswith('observation_date'): raise RuntimeError('not a FRED csv ' + sid)
            rows = [r for r in csv.reader(io.StringIO(txt))][1:]; rows = [r for r in rows if len(r) == 2 and r[1] not in ('', '.')]
            with open(os.path.join(fdir, sid + '.csv'), 'w', newline='') as f:
                w = csv.writer(f); w.writerow(['date', 'value']); w.writerows(rows)
            time.sleep(0.5); return len(rows), rows[-1][0]
        return go

    def vintages(sid, first):
        """Month-end vintages: the series as it stood on each month-end (ALFRED serves at most 12 vintages a request)."""
        def go():
            dates = month_ends(first, date.today()); out = []; bad = []
            for i in range(0, len(dates), 12):
                chunk = dates[i:i + 12]; p = os.path.join(tmp, 'alf.csv')
                ok = get(ALFRED % (','.join([sid] * len(chunk)), ','.join(chunk)), p, 2)
                parts = [(chunk, p)] if ok else []
                if not ok:                                                  # one date before the first vintage spoils the request: ask one at a time
                    for d in chunk:
                        q = os.path.join(tmp, 'alf_%s.csv' % d); time.sleep(1)
                        if get(ALFRED % (sid, d), q, 2): parts.append(([d], q))
                        else: bad.append(d)
                for ch, q in parts:
                    rows = list(csv.reader(open(q, encoding='utf-8-sig')))
                    if not rows or rows[0][0] != 'observation_date': bad.extend(ch); continue
                    hdr = rows[0][1:]
                    for j, col in enumerate(hdr):
                        vd = col.split('_')[-1]; vd = '%s-%s-%s' % (vd[:4], vd[4:6], vd[6:8])
                        obs = [(r[0], r[j + 1]) for r in rows[1:] if len(r) > j + 1 and r[j + 1] not in ('', '.')]
                        for ref, v in obs[-KEEP:]: out.append((vd, ref[:7], v))
                time.sleep(1.5)
            if not out: raise RuntimeError('no vintages ' + sid)
            with open(os.path.join(dst, 'vint_%s.csv' % sid.lower()), 'w', newline='') as f:
                w = csv.writer(f); w.writerow(['vintage', 'ref', 'value']); w.writerows(out)
            if bad: man['failed']['vint_%s_dates' % sid.lower()] = '%d month-ends not served (first %s, last %s)' % (len(bad), bad[0], bad[-1])
            return len(out), max(r[0] for r in out)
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
        with open(os.path.join(dst, 'greenbook_gap.csv'), 'w', newline='') as f:
            w = csv.writer(f); w.writerow(['greenbook', 'quarter', 'gap']); w.writerows(out)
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
        rows = {}
        for yr in range(1994, 2021):                                       # historical pages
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
            time.sleep(1)
        p = os.path.join(tmp, 'cal.html')
        if not get(FOMC_NOW, p): raise RuntimeError('download failed calendar')
        h = open(p, encoding='utf8', errors='ignore').read()
        heads = [(int(m.group(1)), m.start()) for m in re.finditer(r'(\d{4}) FOMC Meetings', h)]
        for k, (yr, pos) in enumerate(heads):
            end = min([q for _, q in heads if q > pos] + [len(h)]); seg = h[pos:end]
            for m in re.finditer(r'fomc-meeting__month[^>]*>\s*<strong>(.*?)</strong>.*?fomc-meeting__date[^>]*>(.*?)</div>', seg, re.S):
                mon_txt = re.sub('<[^>]+>', '', m.group(1)).strip(); day_txt = re.sub(r'\s+', ' ', re.sub('<[^>]+>', ' ', m.group(2))).strip()
                d = last_day(yr, mon_txt, day_txt.split('(')[0])
                if not d: continue
                sched = 0 if re.search(r'unscheduled|notation|conference call', day_txt, re.I) else 1
                rows[d] = (sched, '%s %s %d' % (mon_txt, day_txt, yr), FOMC_NOW)
        sd = sorted(d for d in rows if rows[d][0] == 1)                    # two 'meetings' a day or so apart (2003-09-15/16): the later one is the decision
        for a, b in zip(sd, sd[1:]):
            if (date.fromisoformat(b) - date.fromisoformat(a)).days <= 3: rows[a] = (0, rows[a][1] + ' (followed by the scheduled meeting)', rows[a][2])
        with open(os.path.join(dst, 'decisions_raw.csv'), 'w', newline='') as f:
            w = csv.writer(f); w.writerow(['date', 'scheduled', 'title', 'url'])
            for d in sorted(rows): w.writerow([d, rows[d][0], rows[d][1], rows[d][2]])
        return len(rows), max(rows)

    plan = [('fred_' + sid, fred(sid)) for sid in FRED_IDS] + [('vint_' + sid.lower(), vintages(sid, first)) for sid, first in VINTAGES] + [('greenbook_gap', greenbook), ('decisions', decisions)]
    if only:                                                                # refresh some steps, keep the rest of the manifest
        mp = os.path.join(dst, 'manifest.json')
        if os.path.exists(mp):
            old = json.load(open(mp)); old['files'].update(man['files']); man['files'] = old['files']
            man['failed'] = {k: v for k, v in old.get('failed', {}).items() if not any(k.startswith(o) for o in only)}
        plan = [(n, fn) for n, fn in plan if n in only]
    for name, fn in plan: step(name, fn)
    json.dump(man, open(os.path.join(dst, 'manifest.json'), 'w'), indent=1)
    for f in glob.glob(os.path.join(tmp, '*')): os.remove(f)
    os.rmdir(tmp); print('failed', man['failed'])


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2].split(',') if len(sys.argv) > 2 else None)     # optional: comma-separated step names, e.g. decisions,greenbook_gap
