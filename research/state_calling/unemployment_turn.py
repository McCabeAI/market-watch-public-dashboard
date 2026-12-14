"""Which way of reading the turn in unemployment is best: one-month change, the Sahm rule, and variants. Worsening, recession and improving are judged separately."""
import sys, json, os, warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
from common import RT, RGM, DATA, RESULTS
hd=DATA; me=pd.date_range('1985-01-01','2026-11-01',freq='MS')
REC={'CA':[('1990-04','1992-04'),('2008-11','2009-05'),('2020-03','2020-04')],'AU':[('1990-09','1991-09'),('2020-03','2020-06')]}
un={'US':('UNRATE',1),'CA':('LRUNTTTTCAM156S',1),'AU':('LRUNTTTTAUM156S',2)}
def auc(x,t):
    j=pd.concat([x,t],axis=1).dropna(); j.columns=['x','t']; a=j[j.t==1].x.values; b=j[j.t==0].x.values
    return np.nan if len(a)<6 or len(b)<6 else float((a[:,None]>b[None,:]).mean()+0.5*(a[:,None]==b[None,:]).mean())
U={};TR={};V={}
for c,(sid,lag) in un.items():
    u=RT._m(RGM._fred(hd,sid)); U[c]=u; ur=u.reindex(me)
    if c=='US': r=RT._m(RGM._fred(hd,'USREC')).reindex(me)
    else:
        r=pd.Series(0.0,index=me)
        for a,b in REC[c]: r.loc[a:b]=1
    u3=ur.rolling(3).mean(); du=u3.shift(-6)-u3.shift(6)
    TR[c]=pd.DataFrame({'recession':r,'worsening':(du>=0.4).astype(float).where(du.notna()),'improving':(du<=-0.4).astype(float).where(du.notna())})
    a3=u.rolling(3).mean(); sd=u.diff().rolling(120,min_periods=60).std()
    lo=lambda n:a3.shift(1).rolling(n).min(); hi=lambda n:a3.shift(1).rolling(n).max()
    v={'One-month change (what "direction" uses today)':u.diff(),
       'Three-month change':a3-a3.shift(3),'Six-month change':a3-a3.shift(6),'Twelve-month change':a3-a3.shift(12),
       'Sahm: 3-month average over its 12-month low':a3-lo(12),
       'Same, over its 6-month low':a3-lo(6),'Same, over its 18-month low':a3-lo(18),'Same, over its 24-month low':a3-lo(24),
       'Sahm as a share of the low (relative)':(a3-lo(12))/lo(12)*100,
       'Sahm in units of the country\'s own monthly noise':(a3-lo(12))/sd,
       'Two-sided: rise over the 12-month low less fall under the 12-month high':(a3-lo(12))-(hi(12)-a3),
       'Two-sided, in units of own noise':((a3-lo(12))-(hi(12)-a3))/sd,
       'Against its 12-month average':a3-u.shift(1).rolling(12).mean()}
    V[c]={k:RT._avail(s,lag).reindex(me).ffill(limit=2) for k,s in v.items()}
rows=[]
for k in V['US']:
    r=dict(name=k)
    for st,sgn in (('worsening',1),('recession',1),('improving',-1)):
        for per,sl in (('early',slice('1988','2005')),('held',slice('2006',None))):
            xs=pd.concat([(sgn*V[c][k]).loc[sl].rank(pct=True) for c in V]); ts=pd.concat([TR[c][st].loc[sl] for c in V])
            r[f'{st}_{per}']=round(100*auc(xs,ts))
            raw=pd.concat([(sgn*V[c][k]).loc[sl] for c in V])     # same threshold in every country: does one number travel?
            r[f'{st}_{per}_raw']=round(100*auc(raw,ts))
        r[st+'_by']={c:round(100*auc((sgn*V[c][k]).loc['1988':],TR[c][st].loc['1988':])) for c in V}
    rows.append(r)
d=pd.DataFrame(rows).set_index('name')
print(d[['worsening_early','worsening_held','recession_early','recession_held','improving_early','improving_held']].to_string())
print(d[['worsening_held_raw','recession_held_raw','improving_held_raw']].to_string())
for r in rows: print(r['name'][:40], r['worsening_by'], r['recession_by'])
# threshold behaviour on recessions for the main candidates
def rule(k,th):
    hit=yes=flag=0; lags=[]
    for c in V:
        f=(V[c][k]>=th).loc['1988':]; t=(TR[c]['recession'].loc['1988':]==1); w=(TR[c]['worsening'].loc['1988':]==1)
        hit+=int((f&t).sum()); yes+=int(t.sum()); flag+=int(f.sum())
        for s0 in t.index[t&~t.shift(1,fill_value=False)]:
            ww=f.loc[s0-pd.DateOffset(months=6):s0+pd.DateOffset(months=18)]; lags.append(None if not ww.any() else int(round((ww.index[ww.values][0]-s0).days/30.4)))
    good=sum(int(((V[c][k]>=th).loc['1988':]&((TR[c]['recession'].loc['1988':]==1)|(TR[c]['worsening'].loc['1988':]==1))).sum()) for c in V)
    return dict(rule=f'{k} at {th}',caught=round(100*hit/yes),flags=flag,right=round(100*good/max(1,flag)),lags=lags)
R=[rule('Sahm: 3-month average over its 12-month low',0.5),rule('Sahm: 3-month average over its 12-month low',0.3),rule('Sahm as a share of the low (relative)',8),rule('Sahm as a share of the low (relative)',5),
   rule("Sahm in units of the country's own monthly noise",3.0),rule("Sahm in units of the country's own monthly noise",2.0),rule('Two-sided, in units of own noise',2.0),rule('Six-month change',0.3)]
for r in R: print(r)
json.dump(dict(rows=rows,rules=R),open(os.path.join(RESULTS,'unemployment_turn.json'),'w'))
k='Against its 12-month average'
R2=[rule(k,0.15),rule(k,0.2),rule(k,0.25),rule(k,0.3)]
for r in R2: print(r)
today={}
for c in V:
    u=U[c]; a3=u.rolling(3).mean()
    today[c]=dict(asof=str(u.index[-1])[:7],u=float(u.iloc[-1]),avg12=round(float(a3.iloc[-1]-u.shift(1).rolling(12).mean().iloc[-1]),2),sahm=round(float(a3.iloc[-1]-a3.shift(1).rolling(12).min().iloc[-1]),2),six=round(float(a3.iloc[-1]-a3.shift(6).iloc[-1]),2))
print(today)
o=json.load(open(os.path.join(RESULTS,'unemployment_turn.json'))); o['rules']+=R2; o['today']=today; json.dump(o,open(os.path.join(RESULTS,'unemployment_turn.json'),'w'))
