"""Which activity and consumer readings called the state as it was happening? States are dated afterwards; readings use only what was published by then."""
import sys, json, os, warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
from common import RT, RGM, DATA, RESULTS
MD=DATA
me=pd.date_range('1980-01-01','2026-11-01',freq='MS')
def F(sid):
    f=os.path.join(MD,f'fred_{sid}.csv')
    if not os.path.exists(f): return None
    try:
        d=pd.read_csv(f); d.columns=['d','v']; s=pd.Series(pd.to_numeric(d.v,errors='coerce').values,index=pd.to_datetime(d.d,errors='coerce')).dropna()
        return RT._m(s) if len(s)>24 else None
    except Exception: return None
def auc(x,t):
    j=pd.concat([x,t],axis=1).dropna(); j.columns=['x','t']; a=j[j.t==1].x.values; b=j[j.t==0].x.values
    return None if len(a)<8 or len(b)<8 else round(100*float((a[:,None]>b[None,:]).mean()+0.5*(a[:,None]==b[None,:]).mean()))
av=lambda s,k: None if s is None else RT._avail(s,k).reindex(me).ffill(limit=3)
ann=lambda ix,n,f=12: ((ix/ix.shift(n))**(f/n)-1)*100
REC={'CA':[('1990-04','1992-04'),('2008-11','2009-05'),('2020-03','2020-04')],'AU':[('1990-09','1991-09'),('2020-03','2020-06')]}
def centred(g, lo, hi):      # g: growth over the year centred on the month; states against the ten years centred on it
    base=g.rolling(121,center=True,min_periods=61).mean()
    return (g<base-lo).astype(float).where(g.notna()&base.notna()), (g>base+hi).astype(float).where(g.notna()&base.notna())
C={}
# ---------------- United States
gdp=F('GDPC1'); pce=F('PCE'); pi=F('PCEPI'); rs=F('RSAFS'); rrs=F('RRSFS'); inc=F('DSPIC96'); um=F('UMCSENT'); ip=F('INDPRO'); cf=F('CFNAIMA3'); pay=F('PAYEMS'); cci=F('CSCICP03USM665S'); bci=F('BSCICP03USM665S'); rec=F('USREC')
if gdp is not None and pce is not None:
    rpce=(pce/pi).dropna(); gm=gdp.resample('MS').interpolate()          # quarterly GDP spread across months only to date the after-the-fact record
    T={}; T['recession']=rec.reindex(me)
    cg=(rpce.shift(-6)/rpce.shift(6)-1)*100; T['consumer weak'],T['consumer strong']=centred(cg.reindex(me),1.0,1.0)
    gg=(gm.shift(-6)/gm.shift(6)-1)*100; T['growth weak'],T['growth strong']=centred(gg.reindex(me),1.0,1.0)
    gq=ann(gdp,1,4)
    R={'act':{'GDP, latest quarter annualised (60% of the activity score today)':av(gq,4),'GDP, last two quarters':av(gq.rolling(2).mean(),4),'GDP, year on year':av(ann(gdp,4,4),4),
              'Industrial production, six months annualised':av(ann(ip,6),2) if ip is not None else None,'Industrial production, three months annualised':av(ann(ip,3),2) if ip is not None else None,
              'Chicago Fed activity index, 3-month average (85 monthly indicators)':av(cf,2),'Business survey (OECD confidence index)':av(bci,2),'Payrolls, six months annualised':av(ann(pay,6),1) if pay is not None else None},
       'con':{'Retail sales, 3-month average change (on the scoreboard today)':av(rs.pct_change().rolling(3).mean()*100,2) if rs is not None else None,
              'Real retail sales, six months annualised':av(ann(rrs,6),2) if rrs is not None else None,
              'Real income, 3-month average change':av(inc.pct_change().rolling(3).mean()*100,2) if inc is not None else None,'Real income, six months annualised':av(ann(inc,6),2) if inc is not None else None,'Real income, year on year':av(ann(inc,12),2) if inc is not None else None,
              'Real spending, 3-month average change (today)':av(rpce.pct_change().rolling(3).mean()*100,2),'Real spending, six months annualised':av(ann(rpce,6),2),'Real spending, year on year':av(ann(rpce,12),2),
              'Confidence, level (Michigan; today)':av(um,1),'Confidence, six-month change':av(um-um.shift(6),1) if um is not None else None,'Confidence, against its own 12-month average':av(um.rolling(3).mean()-um.shift(1).rolling(12).mean(),1) if um is not None else None}}
    ninc=(inc*pi/100).dropna() if inc is not None else None; R['con']['Nominal income, 3-month average change (today)']=av(ninc.pct_change().rolling(3).mean()*100,2) if ninc is not None else None   # production scores nominal income
    if all(x is not None for x in (rs,inc,um)):   # the consumer score as built today: four equal quarters on Market Watch's anchors
        sc=lambda x,a,s: (50+(x-a)*s).clip(1,100)
        R['con']['Consumer score as built today (four equal parts)']=pd.concat([sc(R['con']['Retail sales, 3-month average change (on the scoreboard today)'],0.3333,40),sc(R['con']['Nominal income, 3-month average change (today)'],0.3333,40),sc(R['con']['Real spending, 3-month average change (today)'],0.1667,40),sc(R['con']['Confidence, level (Michigan; today)'],80,1)],axis=1).mean(axis=1,skipna=False)
        R['con']['Same score without confidence']=pd.concat([sc(R['con']['Retail sales, 3-month average change (on the scoreboard today)'],0.3333,40),sc(R['con']['Nominal income, 3-month average change (today)'],0.3333,40),sc(R['con']['Real spending, 3-month average change (today)'],0.1667,40)],axis=1).mean(axis=1,skipna=False)
    if bci is not None or cf is not None:
        sv=(av(bci,2)-100)*5+50 if bci is not None else None   # survey proxy: OECD business confidence on a 50-centred scale (ISM history is not freely published)
        if sv is not None: R['act']['Activity score as built today (60% GDP, 40% survey stand-in)']=0.6*(50+(R['act']['GDP, latest quarter annualised (60% of the activity score today)']-2.0)*10).clip(1,100)+0.4*sv.clip(1,100)
    z=lambda x: None if x is None else (x-x.rolling(120,min_periods=60).mean())/x.rolling(120,min_periods=60).std()
    mix=lambda parts: sum(w*z(R[f][k]) for f,k,w in parts)
    A=lambda k: ('act',k); 
    kS,kP,kG,kC='Business survey (OECD confidence index)','Payrolls, six months annualised','GDP, last two quarters','Chicago Fed activity index, 3-month average (85 monthly indicators)'
    if all(R['act'].get(k) is not None for k in (kS,kP,kG)):
        R['act']['NEW activity score: surveys 55%, jobs growth 25%, GDP 20%']=mix([('act',kS,.55),('act',kP,.25),('act',kG,.20)])
        if R['act'].get(kC) is not None: R['act']['NEW with the Chicago Fed index: index 40%, surveys 30%, jobs growth 20%, GDP 10%']=mix([('act',kC,.40),('act',kS,.30),('act',kP,.20),('act',kG,.10)])
    kR,kSp,kCf,kI='Real retail sales, six months annualised','Real spending, six months annualised','Confidence, against its own 12-month average','Real income, six months annualised'
    if all(R['con'].get(k) is not None for k in (kR,kSp,kCf,kI)):
        R['con']['NEW consumer score: real retail 35%, real spending 35%, confidence change 20%, real income 10%']=mix([('con',kR,.35),('con',kSp,.35),('con',kCf,.20),('con',kI,.10)])
        R['con']['NEW without spending (independent of how the states are defined): real retail 60%, confidence change 30%, real income 10%']=mix([('con',kR,.60),('con',kCf,.30),('con',kI,.10)])
    sc2=lambda x,a,s_: (50+(x-a)*s_).clip(1,100)
    if R['act'].get(kS) is not None and bci is not None:
        R['act']['Market Watch reweighted, inputs it already has: surveys 80%, GDP 20%']=0.8*sv.clip(1,100)+0.2*(50+(R['act']['GDP, last two quarters']-2.0)*10).clip(1,100)
    try:
        cn=R['con']; R['con']['Market Watch reweighted, inputs it already has: retail 35%, spending 35%, confidence 20%, income 10%']=0.35*sc2(cn['Retail sales, 3-month average change (on the scoreboard today)'],0.3333,40)+0.35*sc2(cn['Real spending, 3-month average change (today)'],0.1667,40)+0.20*sc2(cn['Confidence, level (Michigan; today)'],80,1)+0.10*sc2(cn['Nominal income, 3-month average change (today)'],0.3333,40)
    except Exception: pass
    C['US']=(T,R)
# ---------------- Canada and Australia: quarterly consumption and GDP, monthly confidence surveys
for c,gid,cid in (('CA','NGDPRSAXDCCAQ','NAEXKP02CAQ189S'),('AU','NGDPRSAXDCAUQ','NAEXKP02AUQ189S')):
    gdp=F(gid); con=F(cid); cci=F(f'CSCICP03{c}M665S'); bci=F(f'BSCICP03{c}M665S')
    if gdp is None: continue
    r=pd.Series(0.0,index=me)
    for a,b in REC[c]: r.loc[a:b]=1
    T={'recession':r}; gm=gdp.resample('MS').interpolate(); gg=(gm.shift(-6)/gm.shift(6)-1)*100; T['growth weak'],T['growth strong']=centred(gg.reindex(me),1.0,1.0)
    gq=ann(gdp,1,4)
    R={'act':{'GDP, latest quarter annualised (60% of the activity score today)':av(gq,5),'GDP, last two quarters':av(gq.rolling(2).mean(),5),'GDP, year on year':av(ann(gdp,4,4),5),'Business survey (OECD confidence index)':av(bci,2)},'con':{}}
    if con is not None:
        cm=con.resample('MS').interpolate(); cg=(cm.shift(-6)/cm.shift(6)-1)*100; T['consumer weak'],T['consumer strong']=centred(cg.reindex(me),1.0,1.0)
        cq=ann(con,1,4); R['con'].update({'Real spending, latest quarter annualised (today)':av(cq,5),'Real spending, last two quarters':av(cq.rolling(2).mean(),5),'Real spending, year on year':av(ann(con,4,4),5)})
    if cci is not None:
        R['con'].update({'Confidence, level (OECD index)':av(cci,2),'Confidence, six-month change':av(cci-cci.shift(6),2),'Confidence, against its own 12-month average':av(cci.rolling(3).mean()-cci.shift(1).rolling(12).mean(),2)})
    C[c]=(T,R)
SG={'recession':-1,'consumer weak':-1,'growth weak':-1,'consumer strong':1,'growth strong':1}
rows=[]
for c,(T,R) in C.items():
    for fam,sts in (('act',('growth weak','growth strong','recession')),('con',('consumer weak','consumer strong','recession'))):
        for nm,x in R[fam].items():
            if x is None: continue
            for st in sts:
                if st not in T: continue
                r=dict(c=c,fam=fam,state=st,name=nm)
                for per,sl in (('early',slice('1985','2005')),('held',slice('2006',None))): r[per]=auc((SG[st]*x).loc[sl],T[st].loc[sl])
                rows.append(r)
json.dump(dict(rows=rows,have={c:{f:[k for k,v in R[f].items() if v is not None] for f in R} for c,(T,R) in C.items()}),open(os.path.join(RESULTS,'activity_consumer.json'),'w'),indent=1)
d=pd.DataFrame(rows)
for c in C:
    for fam in ('act','con'):
        g=d[(d.c==c)&(d.fam==fam)]
        if len(g): print('\n==',c,fam); print(g.pivot_table(index='name',columns='state',values=['early','held'],aggfunc='first').swaplevel(axis=1).sort_index(axis=1).to_string())
