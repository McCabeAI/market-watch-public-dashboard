"""Which timely readings describe how fast the economy is growing as it happens? United States and Canada.
Description only: no forecast, no market. Every reading is used only from the month-end by which it had been published.
Three questions, each answered outside recessions as well as in them:
  slow   growth under 1.5% against over 2.5% (expansion months only)
  accel  growth speeding up against slowing (expansion months only)
  rec    recession months against the rest
Score = share of (in-state, not-in-state) month pairs the reading ranks the right way. 50 is a coin.
Limits: today's revised data stand in for what was published at the time (no first-release files could be fetched)."""
import sys, os, json, re, warnings; warnings.filterwarnings('ignore')
import numpy as np, pandas as pd
H = os.path.dirname(os.path.abspath(__file__)); D = [os.path.join(H, 'data')]
me = pd.date_range('1980-01-01', pd.Timestamp.today().to_period('M').to_timestamp() - pd.DateOffset(months=1), freq='MS')   # through the last complete month
def _m(s): s = s.copy(); s.index = s.index.to_period('M').to_timestamp(); return s[~s.index.duplicated(keep='last')]
def F(sid, monthly=True):
    for d in D:
        f = os.path.join(d, f'fred_{sid}.csv')
        if os.path.exists(f) and 'observation_date' in open(f).readline():
            x = pd.read_csv(f); x.columns = ['d', 'v']
            s = pd.Series(pd.to_numeric(x.v, errors='coerce').values, index=pd.to_datetime(x.d, errors='coerce')).dropna()
            return _m(s) if monthly else s
    return None
def V(sid):
    """Bank of Canada Valet quarterly file -> series indexed on the quarter's first month."""
    for d in D:
        f = os.path.join(d, f'valet_{sid}.csv')
        if os.path.exists(f):
            L = open(f, encoding='utf-8-sig').read().splitlines(); out = {}
            for l in L:
                m = re.match(r'"?(\d{4})Q(\d)"?,"?(-?[\d.]+)"?', l)
                if m: out[pd.Timestamp(int(m.group(1)), 3 * int(m.group(2)) - 2, 1)] = float(m.group(3))
                m = re.match(r'"?(\d{4})-(\d\d)-(\d\d)"?,"?(-?[\d.]+)"?', l)
                if m: out[pd.Timestamp(int(m.group(1)), int(m.group(2)), 1)] = float(m.group(4))
            if out: return pd.Series(out).sort_index()
    return None
def SC(fn, **flt):
    """Statistics Canada extract (data/statcan_*.csv) -> monthly series for the rows matching every column=value filter."""
    for d in D:
        f = os.path.join(d, fn)
        if os.path.exists(f):
            x = pd.read_csv(f, low_memory=False)
            for k, v in flt.items():
                col = [c for c in x.columns if c.lower().startswith(k.lower())]
                if not col: return None
                x = x[x[col[0]].astype(str).str.startswith(v)]
            if x.empty: return None
            s = pd.Series(pd.to_numeric(x.VALUE, errors='coerce').values, index=pd.to_datetime(x.REF_DATE.astype(str) + '-01', errors='coerce')).dropna()
            return _m(s.sort_index())
    return None
def RT(fn, fun, quarterly=False):
    """Philadelphia Fed real-time file -> the reading as it could be computed from each month's vintage (the data as published by mid-month),
    indexed on that month. `fun` takes the vintage's history and returns one number."""
    for d in D:
        f = os.path.join(d, fn)
        if os.path.exists(f):
            x = pd.read_csv(f, na_values=['#N/A'], low_memory=False); out = {}
            if quarterly: idx = [pd.Timestamp(int(v[:4]), 3 * int(v[-1]) - 2, 1) for v in x.DATE]
            else: idx = [pd.Timestamp(int(v[:4]), int(v[5:7]), 1) for v in x.DATE]
            for col in x.columns[1:]:
                m = re.search(r'(\d\d)M(\d+)$', col)
                if not m: continue
                yy = int(m.group(1)); vd = pd.Timestamp((1900 if yy > 40 else 2000) + yy, int(m.group(2)), 1)
                h = pd.Series(pd.to_numeric(x[col], errors='coerce').values, index=idx).dropna()
                if len(h) > 30:
                    try: out[vd] = fun(h)
                    except Exception: pass
            return pd.Series(out).sort_index().reindex(me).ffill(limit=2) if out else None
    return None
def av(s, k, lim=3):
    """Reading as known at each month-end: data for month m is first usable k months later; carried at most `lim` months."""
    if s is None: return None
    s = s.copy(); s.index = s.index + pd.DateOffset(months=k); return s.reindex(me).ffill(limit=lim)
ann = lambda ix, n, f=12: ((ix / ix.shift(n)) ** (f / n) - 1) * 100
z = lambda x: (x - x.rolling(120, min_periods=60).mean()) / x.rolling(120, min_periods=60).std()
def auc(x, t):
    j = pd.concat([x, t], axis=1).dropna(); j.columns = ['x', 't']; a = j[j.t == 1].x.values; b = j[j.t == 0].x.values
    return None if len(a) < 8 or len(b) < 8 else round(100 * float((a[:, None] > b[None, :]).mean() + 0.5 * (a[:, None] == b[None, :]).mean()))
def rho(x, y):
    j = pd.concat([x, y], axis=1).dropna(); return None if len(j) < 40 else round(float(j.iloc[:, 0].rank().corr(j.iloc[:, 1].rank())), 2)
def weekly(sid):
    w = F(sid, monthly=False)
    if w is None: return None
    w.index = w.index + pd.Timedelta(days=5)          # week ending Saturday is published the following Thursday
    return w.resample('MS').mean()
def truth(level_q_or_m, rec):
    g = level_q_or_m.resample('MS').interpolate()
    G = ((g.shift(-6) / g.shift(6) - 1) * 100).reindex(me)                 # growth over the year centred on the month
    h = ((g.shift(-3) / g.shift(3)) ** 2 - 1) * 100
    GA = (h - h.shift(6)).reindex(me)                                      # six months centred here against six months centred half a year earlier
    ex = (rec == 0)
    slow = (G < 1.5).astype(float).where(G.notna() & ((G < 1.5) | (G > 2.5)) & ex)
    acc = (GA > 1.0).astype(float).where(GA.notna() & ((GA > 1.0) | (GA < -1.0)) & ex)
    return dict(G=G, slow=slow, acc=acc, rec=rec.astype(float), ex=ex)
PER = (('early', slice('1985', '2005')), ('held', slice('2006', None)))
COVID = slice('2020-01', '2021-12')
def score(name, x, T, fam, kind='level', timely=None):
    """kind level: the reading is a growth-rate-like level. For accel we test the reading against its own last 12 months (short against long)."""
    r = dict(fam=fam, name=name, last=str(x.dropna().index[-1].date())[:7] if x is not None and x.notna().any() else None, timely=timely)
    if x is None: return r
    mom = x - x.shift(1).rolling(12).mean()                                 # the reading against its own previous twelve months
    for per, sl in PER:
        xs = x.loc[sl]; r['n_' + per] = int(xs.notna().sum())
        r['rank_' + per] = rho(xs.where(T['ex'].loc[sl]), T['G'].loc[sl])
        r['slow_' + per] = auc(-xs, T['slow'].loc[sl])
        r['rec_' + per] = auc(-xs, T['rec'].loc[sl])
        r['accel_' + per] = auc(mom.loc[sl], T['acc'].loc[sl])
        r['accel6_' + per] = auc((x - x.shift(6)).loc[sl], T['acc'].loc[sl])
    xc = x.copy(); xc.loc[COVID] = np.nan; xs = xc.loc[slice('2006', None)]
    for per, sl in PER:
        j = pd.concat([x.loc[sl], T['slow'].loc[sl]], axis=1).dropna(); r['ns_' + per] = [int((j.iloc[:, 1] == 1).sum()), int((j.iloc[:, 1] == 0).sum())]
    r['slow_heldx'] = auc(-xs, T['slow'].loc['2006':]); r['accel_heldx'] = auc((xc - xc.shift(1).rolling(12).mean()).loc['2006':], T['acc'].loc['2006':])
    return r
def blend(parts):
    """Equal-footing blend: each part in units of its own trailing ten years, weights as given, over the parts present that month."""
    num = 0; den = 0
    for w, x in parts:
        if x is None: continue
        zz = z(x); num = num + (w * zz).fillna(0); den = den + w * zz.notna()
    return (num / den.replace(0, np.nan)).where(den >= 0.5 * sum(w for w, x in parts if x is not None))
sc = lambda x, a, s_: (50 + (x - a) * s_).clip(1, 100)
m3 = lambda ix: (ix.pct_change().rolling(3).mean() * 100)
def run(dirs=None):
    """Build every reading from the files in `dirs`, score each one, and return (results, the monthly series themselves)."""
    global D
    if dirs: D = list(dirs)
    rows = []; series = {}

    # ------------------------------------------------------------------ United States
    gdp = F('GDPC1'); gq = ann(gdp, 1, 4); rec = F('USREC').reindex(me)
    pce = F('PCE'); pi = F('PCEPI'); rpce = (pce / pi).dropna()
    TA = truth(gdp, rec); TC = truth(rpce, rec)
    pay = F('PAYEMS'); priv = F('USPRIV'); hrs = F('AWHI'); tmp = F('TEMPHELPS'); ip = F('INDPRO'); ipm = F('IPMAN'); tcu = F('TCU')
    cf = F('CFNAIMA3'); ph = F('GACDFSA066MSFRBPHI'); pho = F('NOCDFSA066MSFRBPHI'); ny = F('GACDISA066MSFRBNY'); dal = F('BACTSAMFRBDAL')
    ic = weekly('ICSA'); cc = weekly('CCSA'); wei = weekly('WEI'); mts = F('CMRMTSPL'); ko = F('NEWORDER'); dg = F('DGORDER'); per = F('PERMIT'); jol = F('JTSJOL')
    bci = F('BSCICP03USM665S'); inc = F('DSPIC96'); rs = F('RSAFS'); rxf = F('RSXFS'); rrs = F('RRSFS'); um = F('UMCSENT'); wx = F('W875RX1'); veh = F('TOTALSA'); un = F('UNRATE')
    lab = lambda s: s  # readability
    A = {}
    A['GDP, latest quarter annualised'] = (av(gq, 3), 'slow')
    A['GDP, last two quarters'] = (av(gq.rolling(2).mean(), 3), 'slow')
    A['Chicago Fed national activity index, 3-month average'] = (av(cf, 1), 'month')
    A['Philadelphia Fed factory survey, 3-month average'] = (av(ph.rolling(3).mean(), 0), 'same month')
    A['Philadelphia Fed new orders, 3-month average'] = (av(pho.rolling(3).mean(), 0), 'same month')
    if ny is not None: A['Philadelphia and New York Fed surveys, 3-month average'] = (av(((ph + ny) / 2).rolling(3).mean(), 0), 'same month')
    A['Business survey (OECD stand-in for ISM)'] = (av(bci, 1), 'month')
    A['Payrolls, three months annualised'] = (av(ann(pay, 3), 1), 'week')
    A['Payrolls, six months annualised'] = (av(ann(pay, 6), 1), 'week')
    A['Private payrolls, three months annualised'] = (av(ann(priv, 3), 1), 'week')
    A['Hours worked across the economy, three months annualised'] = (av(ann(hrs, 3), 1), 'week')
    A['Hours worked across the economy, six months annualised'] = (av(ann(hrs, 6), 1), 'week')
    A['Temporary help jobs, six months annualised'] = (av(ann(tmp, 6), 1), 'week')
    A['New jobless claims, 4-week level against the last year (inverted)'] = (-(np.log(av(ic, 0)) - np.log(av(ic, 0)).shift(1).rolling(12).mean()) * 100, 'same month')
    A['Continuing jobless claims, change on a year (inverted)'] = (-(np.log(av(cc, 0)).diff(12)) * 100, 'same month')
    A['Unemployment rate, 3-month average against its last 12 months (inverted)'] = (-av(un.rolling(3).mean() - un.shift(1).rolling(12).mean(), 1), 'week')
    A['Industrial production, three months annualised'] = (av(ann(ip, 3), 1), 'month')
    A['Industrial production, six months annualised'] = (av(ann(ip, 6), 1), 'month')
    A['Factory output, six months annualised'] = (av(ann(ipm, 6), 1), 'month')
    A['Real business sales (manufacturing and trade), six months annualised'] = (av(ann(mts, 6), 2), 'two months')
    A['Real income excluding transfers, six months annualised'] = (av(ann(wx, 6), 1), 'month')
    A['Core capital goods orders, six months annualised (not inflation adjusted)'] = (av(ann(ko, 6), 1), 'month')
    A['Building permits, change on six months'] = (av(np.log(per).diff(6) * 100, 1), 'month')
    A['Job openings, change on a year'] = (av(np.log(jol).diff(12) * 100, 2), 'two months')
    if wei is not None: A['New York Fed weekly economic index (from 2008)'] = (av(wei, 0), 'same month')
    SV = ((A['Business survey (OECD stand-in for ISM)'][0] - 100) * 5 + 50).clip(1, 100)
    g2 = A['GDP, last two quarters'][0]
    A['STAND-IN for the Activity score as built (GDP 60, survey 40)'] = (0.6 * sc(g2, 2, 10) + 0.4 * SV, 'slow')
    P = lambda k: A[k][0]
    # composites, weights set beforehand by family, never fitted
    A['Timely activity: surveys, jobs, claims, output (equal families, no GDP)'] = (blend([(1, pd.concat([z(P('Philadelphia Fed factory survey, 3-month average')), z(P('Business survey (OECD stand-in for ISM)'))], axis=1).mean(axis=1)),
        (1, (z(P('Payrolls, three months annualised')) + z(P('Hours worked across the economy, three months annualised'))) / 2),
        (1, P('New jobless claims, 4-week level against the last year (inverted)')),
        (1, (z(P('Industrial production, three months annualised')) + z(P('Real business sales (manufacturing and trade), six months annualised'))) / 2)]), 'month')
    A['Timely activity plus the Chicago Fed index (half each)'] = (blend([(1, A['Timely activity: surveys, jobs, claims, output (equal families, no GDP)'][0]), (1, P('Chicago Fed national activity index, 3-month average'))]), 'month')
    A['Chicago Fed 40, surveys 30, jobs 20, GDP 10 (earlier blend)'] = (.40 * z(P('Chicago Fed national activity index, 3-month average')) + .30 * z(P('Business survey (OECD stand-in for ISM)')) + .20 * z(P('Payrolls, six months annualised')) + .10 * z(g2), 'month')
    A['Same-month only: Philadelphia Fed survey and jobless claims'] = (blend([(1, P('Philadelphia Fed factory survey, 3-month average')), (1, P('New jobless claims, 4-week level against the last year (inverted)'))]), 'same month')
    for k, (x, tm) in A.items(): rows.append(dict(c='US', **score(k, x, TA, 'act', timely=tm))); series['US|act|' + k] = x

    ninc = (inc * pi / 100).dropna()
    C = {}
    C['Retail sales, 3-month average change (not inflation adjusted; scoreboard input)'] = (av(m3(rs), 1), 'month')
    C['Retail sales after inflation, three months annualised'] = (av(ann(rrs, 3), 1), 'month')
    C['Retail sales after inflation, six months annualised'] = (av(ann(rrs, 6), 1), 'month')
    C['Consumer spending after inflation, three months annualised'] = (av(ann(rpce, 3), 1), 'month')
    C['Consumer spending after inflation, six months annualised'] = (av(ann(rpce, 6), 1), 'month')
    C['Income after inflation, six months annualised'] = (av(ann(inc, 6), 1), 'month')
    C['Income excluding transfers after inflation, six months annualised'] = (av(ann(wx, 6), 1), 'month')
    C['Income, 3-month average change (not inflation adjusted; scoreboard input)'] = (av(m3(ninc), 1), 'month')
    C['Retail sales after inflation, three months against the last year'] = (av(ann(rrs, 3) - ann(rrs, 12).shift(3), 1), 'month')
    C['Vehicle sales against their last 12 months'] = (av((np.log(veh.rolling(3).mean()) - np.log(veh).shift(1).rolling(12).mean()) * 100, 1), 'week')
    C['Confidence level (Michigan; scoreboard input)'] = (av(um, 0), 'same month')
    C['Confidence against its own last 12 months'] = (av(um.rolling(3).mean() - um.shift(1).rolling(12).mean(), 0), 'same month')
    C['Payrolls, three months annualised'] = A['Payrolls, three months annualised']
    C['Hours worked across the economy, three months annualised'] = A['Hours worked across the economy, three months annualised']
    C['New jobless claims, 4-week level against the last year (inverted)'] = A['New jobless claims, 4-week level against the last year (inverted)']
    Q = lambda k: C[k][0]
    parts = [sc(Q('Retail sales, 3-month average change (not inflation adjusted; scoreboard input)'), .3333, 40), sc(Q('Income, 3-month average change (not inflation adjusted; scoreboard input)'), .3333, 40),
             sc(av(m3(rpce), 1), .1667, 40), sc(Q('Confidence level (Michigan; scoreboard input)'), 80, 1)]
    C['STAND-IN for the Consumer score as built (four equal parts)'] = (sum(parts) / 4, 'month')
    C['Timely consumer: retail and spending after inflation, jobs and hours, claims, vehicles, confidence change (equal families)'] = (blend([
        (1, (z(Q('Retail sales after inflation, six months annualised')) + z(Q('Consumer spending after inflation, six months annualised'))) / 2),
        (1, (z(Q('Payrolls, three months annualised')) + z(Q('Hours worked across the economy, three months annualised')) + z(Q('New jobless claims, 4-week level against the last year (inverted)'))) / 3),
        (1, Q('Vehicle sales against their last 12 months')), (1, Q('Confidence against its own last 12 months'))]), 'month')
    C['Real retail 35, real spending 35, confidence change 20, real income 10 (current blend)'] = (.35 * z(Q('Retail sales after inflation, six months annualised')) + .35 * z(Q('Consumer spending after inflation, six months annualised')) + .20 * z(Q('Confidence against its own last 12 months')) + .10 * z(Q('Income after inflation, six months annualised')), 'month')
    C['No spending data at all: real retail, jobs and hours, claims, vehicles, confidence change'] = (blend([(1, Q('Retail sales after inflation, six months annualised')),
        (1, (z(Q('Payrolls, three months annualised')) + z(Q('Hours worked across the economy, three months annualised')) + z(Q('New jobless claims, 4-week level against the last year (inverted)'))) / 3),
        (1, Q('Vehicle sales against their last 12 months')), (1, Q('Confidence against its own last 12 months'))]), 'month')
    for k, (x, tm) in C.items(): rows.append(dict(c='US', **score(k, x, TC, 'con', timely=tm))); series['US|con|' + k] = x

    # ---- the same readings from first releases (what had actually been published by each month), graded against the same truth
    lastann = lambda n, f=12: (lambda h: ((h.iloc[-1] / h.iloc[-1 - n]) ** (f / n) - 1) * 100)
    R_ = {}
    rg1 = RT('routputmvqd.csv', lastann(1, 4), True); rg2 = RT('routputmvqd.csv', lambda h: (((h.iloc[-1] / h.iloc[-3]) ** 2 - 1) * 100), True)
    rp3 = RT('employmvmd.csv', lastann(3)); rp6 = RT('employmvmd.csv', lastann(6)); ri3 = RT('iptmvmd.csv', lastann(3)); ri6 = RT('iptmvmd.csv', lastann(6))
    if rg1 is not None and rp3 is not None and ri3 is not None:
        ph3 = P('Philadelphia Fed factory survey, 3-month average'); clm = P('New jobless claims, 4-week level against the last year (inverted)')
        pairs = [('GDP, latest quarter annualised', rg1, P('GDP, latest quarter annualised')), ('GDP, last two quarters', rg2, P('GDP, last two quarters')),
                 ('Payrolls, three months annualised', rp3, P('Payrolls, three months annualised')), ('Payrolls, six months annualised', rp6, P('Payrolls, six months annualised')),
                 ('Industrial production, three months annualised', ri3, P('Industrial production, three months annualised')), ('Industrial production, six months annualised', ri6, P('Industrial production, six months annualised')),
                 ('STAND-IN for the Activity score as built (GDP 60, survey 40)', 0.6 * sc(rg2, 2, 10) + 0.4 * SV, P('STAND-IN for the Activity score as built (GDP 60, survey 40)')),
                 ('Surveys, jobs, claims, output (equal families, no GDP, no Chicago Fed index)', blend([(1, ph3), (1, rp3), (1, clm), (1, ri3)]), blend([(1, ph3), (1, P('Payrolls, three months annualised')), (1, clm), (1, P('Industrial production, three months annualised'))]))]
        for nm, first, revised in pairs:
            a_ = score(nm, first, TA, 'rt', timely='first release'); b_ = score(nm, revised, TA, 'rt')
            a_['rev'] = {k: b_.get(k) for k in ('slow_early', 'slow_held', 'slow_heldx', 'rec_early', 'rec_held', 'accel_held')}
            rows.append(dict(c='US', **a_)); series['US|rt|' + nm] = first
    # ------------------------------------------------------------------ Canada
    cg = F('NGDPRSAXDCCAQ'); cgq = ann(cg, 1, 4)
    crec = pd.Series(0, index=me)
    for a, b in [('1981-07', '1982-10'), ('1990-04', '1992-04'), ('2008-11', '2009-05'), ('2020-03', '2020-04')]: crec.loc[a:b] = 1   # C.D. Howe Institute dates
    TCA = truth(cg, crec)
    cc_ = F('NAEXKP02CAQ189S'); TCC = truth(cc_, crec) if cc_ is not None else None
    emp = F('LFEMTTTTCAM647S'); er = F('LREMTTTTCAM156S'); cu = F('LRUNTTTTCAM156S'); cip = F('CANPROINDMISMEI'); crt = F('CANSARTMISMEI'); cex = F('XTEXVA01CAM667S'); cper = F('CANODCNPI03GPSAM')
    K = {}
    K['GDP, latest quarter annualised'] = (av(cgq, 4), 'slow')
    K['GDP, last two quarters'] = (av(cgq.rolling(2).mean(), 4), 'slow')
    K['Employment, three months annualised'] = (av(ann(emp, 3), 1), 'week')
    K['Employment, six months annualised'] = (av(ann(emp, 6), 1), 'week')
    K['Employment rate, change on six months'] = (av(er.diff(6), 1), 'week')
    K['Unemployment rate, 3-month average against its last 12 months (inverted)'] = (-av(cu.rolling(3).mean() - cu.shift(1).rolling(12).mean(), 1), 'week')
    K['Industrial production, six months annualised (file ends early 2024)'] = (av(ann(cip, 6), 2), 'two months')
    K['Exports, six months annualised (not inflation adjusted)'] = (av(ann(cex, 6), 2), 'two months')
    mg = SC('statcan_gdp_monthly.csv', industry='All industries'); mr = SC('statcan_gdp_monthly.csv', industry='Retail trade [44-45]'); hw = SC('statcan_hours.csv', Statistics='Estimate')
    if mg is not None:     # monthly GDP by industry: month m is published at the end of month m+2
        K['Monthly GDP, three months annualised'] = (av(ann(mg, 3), 2), 'two months')
        K['Monthly GDP, six months annualised'] = (av(ann(mg, 6), 2), 'two months')
        K['Monthly GDP, latest month annualised'] = (av(ann(mg, 1), 2), 'two months')
        for nm_, st_ in (('goods industries', 'Goods-producing'), ('manufacturing', 'Manufacturing ['), ('wholesale trade', 'Wholesale trade'), ('retail trade', 'Retail trade [44-45]')):
            x_ = SC('statcan_gdp_monthly.csv', industry=st_)
            if x_ is not None: K[f'Monthly GDP of {nm_}, six months annualised'] = (av(ann(x_, 6), 2), 'two months')
    if hw is not None:
        K['Hours worked, three months annualised'] = (av(ann(hw.rolling(3).mean(), 3), 1), 'week')
        K['Hours worked, six months annualised'] = (av(ann(hw.rolling(3).mean(), 6), 1), 'week')
    bos = {}
    for sid, nm in (('FUTURESALES', 'Bank of Canada business survey: future sales'), ('EMPLOY', 'Bank of Canada business survey: hiring plans'), ('INVESTMACHEQUIP', 'Bank of Canada business survey: investment plans'),
                    ('PASTSALES', 'Bank of Canada business survey: past sales'), ('CAPACITYSIGNIF', 'Bank of Canada business survey: firms at capacity'), ('BOS_ACTIVITY_INDICATOR', 'Bank of Canada business survey: the Bank\'s own summary indicator')):
        s = V(sid)
        if s is not None: bos[sid] = s; K[nm] = (av(s, 3, lim=4), 'two weeks, quarterly')
    fi, fd = V('FSIIMPROVED'), V('FSIDETERIORATED')
    if fi is not None and fd is not None: bos['FSI'] = fi - fd; K['Bank of Canada business survey: order books against a year ago'] = (av(fi - fd, 3, lim=4), 'two weeks, quarterly')
    if bos:
        core = [k for k in ('FUTURESALES', 'EMPLOY', 'INVESTMACHEQUIP', 'FSI') if k in bos]   # past sales was dropped from the survey after 2022
        K['Bank of Canada business survey: four forward questions averaged'] = (blend([(1, av(bos[k], 3, lim=4)) for k in core]), 'two weeks, quarterly')
    # the United States as an input to Canada (the US drives Canada, never the reverse)
    K['United States: Chicago Fed activity index, 3-month average'] = (av(cf, 1), 'month')
    K['United States: timely activity blend'] = A['Timely activity: surveys, jobs, claims, output (equal families, no GDP)']
    gk = K['GDP, last two quarters'][0]
    PK = lambda k: K[k][0]
    if bos:
        K['STAND-IN for the Activity score as built (GDP 60, Bank of Canada survey 40)'] = (0.6 * sc(gk, 2, 10) + 0.4 * (50 + 10 * z(PK('Bank of Canada business survey: four forward questions averaged'))).clip(1, 100), 'slow')
        K['Timely Canada: jobs, Bank of Canada survey, unemployment turn (equal)'] = (blend([(1, (z(PK('Employment, three months annualised')) + z(PK('Employment, six months annualised'))) / 2),
            (1, PK('Bank of Canada business survey: four forward questions averaged')), (1, PK('Unemployment rate, 3-month average against its last 12 months (inverted)'))]), 'week')
        K['Timely Canada plus the United States (jobs, survey, unemployment turn, US activity; equal)'] = (blend([(1, (z(PK('Employment, three months annualised')) + z(PK('Employment, six months annualised'))) / 2),
            (1, PK('Bank of Canada business survey: four forward questions averaged')), (1, PK('Unemployment rate, 3-month average against its last 12 months (inverted)')), (1, PK('United States: Chicago Fed activity index, 3-month average'))]), 'week')
    K['Canada\'s own readings 60, United States activity 40'] = (blend([(0.6, K.get('Timely Canada: jobs, Bank of Canada survey, unemployment turn (equal)', (None,))[0]), (0.4, A['Timely activity plus the Chicago Fed index (half each)'][0])]), 'week')
    if mg is not None and bos:
        own4 = [(1, (z(PK('Employment, three months annualised')) + z(PK('Employment, six months annualised'))) / 2), (1, PK('Bank of Canada business survey: four forward questions averaged')),
                (1, PK('Unemployment rate, 3-month average against its last 12 months (inverted)')), (1, (z(PK('Monthly GDP, three months annualised')) + z(PK('Monthly GDP, six months annualised'))) / 2)]
        K['Canada with monthly GDP: jobs, survey, unemployment turn, monthly GDP (equal)'] = (blend(own4), 'week to two months')
        K['Canada with monthly GDP 60, United States activity 40'] = (blend([(0.6, K['Canada with monthly GDP: jobs, survey, unemployment turn, monthly GDP (equal)'][0]), (0.4, A['Timely activity plus the Chicago Fed index (half each)'][0])]), 'week to two months')
        K['Monthly GDP and the United States only (half each)'] = (blend([(1, own4[3][1]), (1, A['Timely activity plus the Chicago Fed index (half each)'][0])]), 'two months')
        K['STAND-IN for the Activity score with monthly GDP in the GDP slot (GDP 60, survey 40)'] = (0.6 * sc(PK('Monthly GDP, three months annualised'), 2, 10) + 0.4 * (50 + 10 * z(PK('Bank of Canada business survey: four forward questions averaged'))).clip(1, 100), 'two months')
    K['Jobs and unemployment turn only (monthly, no survey)'] = (blend([(1, (z(PK('Employment, three months annualised')) + z(PK('Employment, six months annualised'))) / 2), (1, PK('Unemployment rate, 3-month average against its last 12 months (inverted)'))]), 'week')
    K['Jobs, unemployment turn and US activity (monthly, no survey)'] = (blend([(1, (z(PK('Employment, three months annualised')) + z(PK('Employment, six months annualised'))) / 2), (1, PK('Unemployment rate, 3-month average against its last 12 months (inverted)')), (1, PK('United States: Chicago Fed activity index, 3-month average'))]), 'week')
    for k, (x, tm) in K.items(): rows.append(dict(c='CA', **score(k, x, TCA, 'act', timely=tm))); series['CA|act|' + k] = x
    if TCC is not None:
        KC = {'Retail sales volume, six months annualised (file ends early 2024)': (av(ann(crt, 6), 2), 'two months'),
              'Employment, six months annualised': K['Employment, six months annualised'], 'Employment rate, change on six months': K['Employment rate, change on six months'],
              'Unemployment rate, 3-month average against its last 12 months (inverted)': K['Unemployment rate, 3-month average against its last 12 months (inverted)'],
              'United States: timely consumer blend': C['Timely consumer: retail and spending after inflation, jobs and hours, claims, vehicles, confidence change (equal families)']}
        cci = F('CSCICP03CAM665S')
        if cci is not None: KC['Consumer confidence against its last 12 months (file ends 2017)'] = (av(cci.rolling(3).mean() - cci.shift(1).rolling(12).mean(), 1), 'month')
        KC['Retail volume and jobs (half each; ends early 2024)'] = (blend([(1, KC['Retail sales volume, six months annualised (file ends early 2024)'][0]), (1, (z(KC['Employment, six months annualised'][0]) + z(KC['Unemployment rate, 3-month average against its last 12 months (inverted)'][0])) / 2)]), 'two months')
        if mr is not None:
            KC['Retail trade output after inflation, six months annualised'] = (av(ann(mr, 6), 2), 'two months')
            KC['Retail trade output after inflation, three months annualised'] = (av(ann(mr, 3), 2), 'two months')
            KC['Retail trade output after inflation, three months against the last year'] = (av(ann(mr, 3) - ann(mr, 12).shift(3), 2), 'two months')
        if hw is not None: KC['Hours worked, six months annualised'] = K['Hours worked, six months annualised']
        KC['Jobs and unemployment turn (Canada only)'] = (blend([(1, KC['Employment, six months annualised'][0]), (1, KC['Employment rate, change on six months'][0]), (1, KC['Unemployment rate, 3-month average against its last 12 months (inverted)'][0])]), 'week')
        KC['Canadian jobs and unemployment turn 60, United States consumer 40'] = (blend([(0.6, KC['Jobs and unemployment turn (Canada only)'][0]), (0.4, KC['United States: timely consumer blend'][0])]), 'week')
        KC['United States: retail 35, spending 35, confidence change 20, income 10'] = C['Real retail 35, real spending 35, confidence change 20, real income 10 (current blend)']
        if mr is not None:
            KC['Canada alone: retail output half, jobs and unemployment turn half'] = (blend([(1, KC['Retail trade output after inflation, six months annualised'][0]), (1, KC['Jobs and unemployment turn (Canada only)'][0])]), 'week to two months')
            KC['Canada alone (retail output, jobs) 60, United States consumer 40'] = (blend([(0.6, KC['Canada alone: retail output half, jobs and unemployment turn half'][0]), (0.4, KC['United States: timely consumer blend'][0])]), 'week to two months')
        for k, (x, tm) in KC.items(): rows.append(dict(c='CA', **score(k, x, TCC, 'con', timely=tm))); series['CA|con|' + k] = x

    # latest standing of every reading (own ten-year units) so the page can show where each sits today
    for r in rows:
        x = series[f"{r['c']}|{r['fam']}|{r['name']}"]
        if x is not None and x.notna().any():
            zz = z(x).dropna(); r['z_now'] = None if zz.empty or zz.index[-1] < me[-3] else round(float(zz.iloc[-1]), 2)
            mm = (x - x.shift(1).rolling(12).mean()); sd = x.rolling(120, min_periods=60).std()
            v = (mm / sd).dropna(); r['mom_now'] = None if v.empty or v.index[-1] < me[-3] else round(float(v.iloc[-1]), 2)
    out = dict(rows=rows, counts={c: {k: int(T[k].loc['2006':].sum()) for k in ('slow', 'acc', 'rec')} | {'n_slow': int(T['slow'].loc['2006':].notna().sum()), 'n_acc': int(T['acc'].loc['2006':].notna().sum())} for c, T in (('US', TA), ('CA', TCA), ('UScon', TC), ('CAcon', TCC))},
               note='Early = 1985 to 2005, held = 2006 on, heldx = 2006 on without 2020 and 2021. Slow and accel use expansion months only.')
    return out, series


if __name__ == '__main__':
    out, series = run(sys.argv[1].split(',') if len(sys.argv) > 1 else None); rows = out['rows']
    json.dump(out, open(sys.argv[2] if len(sys.argv) > 2 else 'timely.json', 'w'))
    for c in ('US', 'CA'):
        for fam in ('act', 'con'):
            print(f'\n== {c} {fam}   slow e/h/hx | accel e/h/hx | accel6 e/h | rec e/h | rank e/h | last')
            for r in rows:
                if r['c'] == c and r['fam'] == fam:
                    g = lambda k: '--' if r.get(k) is None else r[k]
                    print(f"{r['name'][:62]:62s} {g('slow_early'):>3} {g('slow_held'):>3} {g('slow_heldx'):>3} | {g('accel_early'):>3} {g('accel_held'):>3} {g('accel_heldx'):>3} | {g('accel6_early'):>3} {g('accel6_held'):>3} | {g('rec_early'):>3} {g('rec_held'):>3} | {g('rank_early')} {g('rank_held')} | {r.get('last')} {r.get('z_now')}")
    print(out['counts'])
