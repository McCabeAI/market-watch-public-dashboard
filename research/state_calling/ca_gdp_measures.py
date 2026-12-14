"""Canada: which GDP measurement should sit in the Activity GDP slot?

Compares, on the same question the rest of this folder asks (slow growth under 1.5% against fast growth over 2.5%,
expansion months only, each reading used only from the month-end by which it had been published):

  quarterly, average of the last two quarters (each at an annual rate)   what Market Watch scored before PR 411
  quarterly, latest quarter
  monthly GDP by industry, three months annualised                        PR 411 as first opened
  monthly GDP by industry, six months annualised
  monthly GDP by industry, equal blend of three and six months            the reviewer's proposal

Part 1 uses today's revised data. Part 2 repeats the monthly measures on what Statistics Canada had actually published
at each month-end, from its real-time table 36-10-0491-01 (data/ca_gdp_monthly_vintages.csv), and reports how far the
first-published reading sat from today's revised one. The truth (how fast the economy really grew) is always measured
on today's revised quarterly GDP.

Run: python3 research/state_calling/ca_gdp_measures.py   -> results/ca_gdp_measures.json
"""
import os, sys, json
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import timely_activity as TA

H = os.path.dirname(os.path.abspath(__file__)); me = TA.me
ann = TA.ann; av = TA.av; auc = TA.auc
ANCHOR, SCALE = 1.8, 10.0


def truth():
    cg = TA.F('NGDPRSAXDCCAQ'); crec = pd.Series(0, index=me)
    for a, b in [('1981-07', '1982-10'), ('1990-04', '1992-04'), ('2008-11', '2009-05'), ('2020-03', '2020-04')]:
        crec.loc[a:b] = 1                                                   # C.D. Howe Institute recession dates
    return TA.truth(cg, crec), cg


def judge(x, T):
    xc = x.copy(); xc.loc[TA.COVID] = np.nan
    j = pd.concat([x.loc['2006':], T['slow'].loc['2006':]], axis=1).dropna()
    return dict(since_1997=auc(-x.loc['1997':], T['slow'].loc['1997':]), since_2006=auc(-x.loc['2006':], T['slow'].loc['2006':]),
                ex_2020_21=auc(-xc.loc['2006':], T['slow'].loc['2006':]), slow_months=int((j.iloc[:, 1] == 1).sum()), fast_months=int((j.iloc[:, 1] == 0).sum()),
                sd_2010_19=round(float(x.loc['2010':'2019'].std()), 2), last_month=str(x.dropna().index[-1].date())[:7], last=round(float(x.dropna().iloc[-1]), 2))


def measures(level):
    a3 = ann(level, 3); a6 = ann(level, 6)
    return {'monthly, three months annualised': a3, 'monthly, six months annualised': a6, 'monthly, equal blend of three and six months': 0.5 * a3 + 0.5 * a6}


def realtime(vint):
    """For each month-end t: the newest release published on or before t, and the three measures on that release's own levels."""
    v = pd.read_csv(vint, dtype=str); v['value'] = pd.to_numeric(v['value'], errors='coerce'); v = v.dropna(subset=['value'])
    v['rel'] = pd.to_datetime(v['release_iso'] if 'release_iso' in v else v['release'], errors='coerce'); v['ref'] = pd.to_datetime(v['ref_period'] + '-01', errors='coerce')
    v = v.dropna(subset=['rel', 'ref'])
    out = {k: {} for k in measures(pd.Series(dtype=float))}; lag = {}; first = {}
    rels = sorted(v.rel.unique()); by = {r: g.sort_values('ref').drop_duplicates('ref', keep='last').set_index('ref')['value'] for r, g in v.groupby('rel')}
    for t in me:
        end = t + pd.offsets.MonthEnd(0); ok = [r for r in rels if r <= end]
        if not ok: continue
        s = by[ok[-1]]
        if len(s) < 7: continue
        last = s.index[-1]; lag[t] = (t.year - last.year) * 12 + t.month - last.month
        if lag[t] > 4: continue                                             # the release is stale: nothing usable that month
        for k, x in measures(s).items():
            if pd.notna(x.iloc[-1]): out[k][t] = float(x.iloc[-1])
    for r in rels:                                                          # first-published three-month rate for each reference month
        s = by[r]
        if len(s) >= 4 and s.index[-1] not in first: first[s.index[-1]] = float(ann(s, 3).iloc[-1])
    return {k: pd.Series(x).sort_index().reindex(me) for k, x in out.items()}, pd.Series(lag), pd.Series(first).sort_index(), len(rels), str(pd.Timestamp(rels[0]).date()), str(pd.Timestamp(rels[-1]).date())


def same_dates(fr, T):
    """Every measure judged on the identical month-ends: only those where all of them had a published reading.

    The separate first-release rows above use each measure's own history (quarterly vintages start in 2012, monthly in
    2015), so their percentages are not like for like. This table is the fair comparison."""
    common = pd.concat(fr, axis=1).dropna().index
    slow = T['slow']
    def one(x, a=None, b=None, drop_covid=False):
        y = x.reindex(common).copy()
        if drop_covid: y.loc[TA.COVID] = np.nan
        y = y.loc[a:b]; j = pd.concat([-y, slow.reindex(y.index)], axis=1).dropna(); u = j[j.iloc[:, 1] == 1].iloc[:, 0].values; d = j[j.iloc[:, 1] == 0].iloc[:, 0].values
        pct = None if len(u) < 8 or len(d) < 8 else round(100 * float((u[:, None] > d[None, :]).mean() + 0.5 * (u[:, None] == d[None, :]).mean()), 1)
        return dict(pct=pct, slow_months=int(len(u)), fast_months=int(len(d)))
    out = {'months': int(len(common)), 'from': str(common[0].date())[:7], 'to': str(common[-1].date())[:7], 'measures': {}}
    for k, x in fr.items():
        out['measures'][k] = dict(all=one(x), ex_2020_21=one(x, drop_covid=True), before_2020=one(x, None, '2019-12'), since_2022=one(x, '2022-01', None))
    return out


def main():
    T, cg = truth(); res = {'question': 'slow (under 1.5%) against fast (over 2.5%) growth, expansion months only; 50 is a coin', 'revised': {}, 'first_release': {}}
    q = ann(cg, 1, 4)                                                       # quarterly, at an annual rate; usable four month-ends after the quarter starts
    res['revised']['quarterly, average of the last two quarters'] = judge(av(q.rolling(2).mean(), 4), T)
    res['revised']['quarterly, latest quarter'] = judge(av(q, 4), T)
    mg = TA.SC('statcan_gdp_monthly.csv', industry='All industries')
    for k, x in measures(mg).items():
        res['revised'][k] = judge(av(x, 2), T)
    vint = os.path.join(H, 'data', 'ca_gdp_monthly_vintages.csv')
    if os.path.exists(vint):
        rt, lag, first, n_rel, r0, r1 = realtime(vint); fr = dict(rt)      # every first-release series, for the same-dates table
        for k, x in rt.items():
            res['first_release'][k] = judge(x, T) | {'months_with_a_reading': int(x.notna().sum()), 'from': str(x.dropna().index[0].date())[:7]}
            rv = av(measures(mg)[k], 2); j = pd.concat([x, rv], axis=1).dropna()
            res['first_release'][k]['revised_same_months'] = judge(rv.where(x.notna()), T)
            res['first_release'][k]['mean_abs_gap_to_revised'] = round(float((j.iloc[:, 0] - j.iloc[:, 1]).abs().mean()), 2)
        rev3 = ann(mg, 3); j = pd.concat([first, rev3], axis=1).dropna()
        res['vintages'] = dict(releases=n_rel, first_release=r0, last_release=r1, typical_months_behind=float(lag.median()),
                               three_month_rate_first_print_vs_today=dict(n=int(len(j)), mean_abs_revision=round(float((j.iloc[:, 0] - j.iloc[:, 1]).abs().mean()), 2),
                                                                          share_within_half_point=round(float(((j.iloc[:, 0] - j.iloc[:, 1]).abs() <= 0.5).mean()), 2),
                                                                          worst=round(float((j.iloc[:, 0] - j.iloc[:, 1]).abs().max()), 2)))
        qv = os.path.join(H, 'data', 'ca_gdp_quarterly_vintages.csv')
        if os.path.exists(qv):                                              # the two quarterly measures on what had been published
            v = pd.read_csv(qv, dtype=str); v = v[v.series.str.startswith('Gross domestic product')].drop_duplicates(['release_iso', 'ref_period'])
            v['value'] = pd.to_numeric(v.value, errors='coerce'); v['rel'] = pd.to_datetime(v.release_iso, errors='coerce')
            v['ref'] = pd.PeriodIndex(v.ref_period.str.replace('Q', '-Q'), freq='Q').to_timestamp(); v = v.dropna(subset=['value', 'rel'])
            rels = sorted(v.rel.unique()); by = {r: g.sort_values('ref').set_index('ref')['value'] for r, g in v.groupby('rel')}; o1 = {}; o2 = {}
            for t in me:
                ok = [r for r in rels if r <= t + pd.offsets.MonthEnd(0)]
                if not ok: continue
                g = ann(by[ok[-1]], 1, 4)
                if (t.year - g.index[-1].year) * 12 + t.month - g.index[-1].month > 8: continue
                o1[t] = float(g.iloc[-1]); o2[t] = float(g.iloc[-2:].mean())
            for k, o in (('quarterly, average of the last two quarters', o2), ('quarterly, latest quarter', o1)):
                x = pd.Series(o).sort_index().reindex(me); rv = av(q.rolling(2).mean() if 'average' in k else q, 4); fr[k] = x
                res['first_release'][k] = judge(x, T) | {'months_with_a_reading': int(x.notna().sum()), 'from': str(x.dropna().index[0].date())[:7],
                                                         'revised_same_months': judge(rv.where(x.notna()), T), 'mean_abs_gap_to_revised': round(float((x - rv).abs().mean()), 2)}
        res['first_release_same_dates'] = same_dates(fr, T)
    else:
        res['first_release'] = 'data/ca_gdp_monthly_vintages.csv not present'
    os.makedirs(os.path.join(H, 'results'), exist_ok=True); json.dump(res, open(os.path.join(H, 'results', 'ca_gdp_measures.json'), 'w'), indent=1)
    for part in ('revised', 'first_release'):
        if isinstance(res[part], dict):
            print('\n' + part)
            for k, r in res[part].items(): print(f"  {k:48s} 1997 {r['since_1997']}  2006 {r['since_2006']}  ex20-21 {r['ex_2020_21']}  sd {r['sd_2010_19']}  last {r['last']} ({r['last_month']})" + (f"  | revised same months {r['revised_same_months']['since_2006']}/{r['revised_same_months']['ex_2020_21']}  gap {r['mean_abs_gap_to_revised']}  from {r['from']}" if 'from' in r else ''))
    if isinstance(res.get('first_release_same_dates'), dict):
        sd = res['first_release_same_dates']; print(f"\nfirst release, identical dates ({sd['months']} month-ends, {sd['from']} to {sd['to']})")
        for k, r in sd['measures'].items():
            print(f"  {k:48s} " + '  '.join(f"{w} {r[w]['pct']} ({r[w]['slow_months']}/{r[w]['fast_months']})" for w in ('all', 'ex_2020_21', 'before_2020', 'since_2022')))
    if 'vintages' in res: print(res['vintages'])


if __name__ == '__main__':
    main()
