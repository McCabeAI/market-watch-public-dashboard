"""Do the activity and consumer readings rank months by how fast the economy was actually growing, outside recessions?
And which trigger on the unemployment turn reading is best? Description only: no forecast, no market."""
import sys, json, os, warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
from common import RT, RGM, DATA, RESULTS
MD=DATA; HD=DATA
me=pd.date_range('1980-01-01','2026-11-01',freq='MS')
def F(sid,d=MD):
    f=os.path.join(d,f'fred_{sid}.csv')
    if not os.path.exists(f): return None
    x=pd.read_csv(f); x.columns=['d','v']; s=pd.Series(pd.to_numeric(x.v,errors='coerce').values,index=pd.to_datetime(x.d,errors='coerce')).dropna()
    return RT._m(s)
av=lambda s,k: RT._avail(s,k).reindex(me).ffill(limit=3)
ann=lambda ix,n,f=12: ((ix/ix.shift(n))**(f/n)-1)*100
z=lambda x:(x-x.rolling(120,min_periods=60).mean())/x.rolling(120,min_periods=60).std()
def auc(x,t):
    j=pd.concat([x,t],axis=1).dropna(); j.columns=['x','t']; a=j[j.t==1].x.values; b=j[j.t==0].x.values
    return None if len(a)<8 or len(b)<8 else round(100*float((a[:,None]>b[None,:]).mean()+0.5*(a[:,None]==b[None,:]).mean()))
def rho(x,y):
    j=pd.concat([x,y],axis=1).dropna(); return None if len(j)<40 else round(float(j.iloc[:,0].rank().corr(j.iloc[:,1].rank())),2)
gdp=F('GDPC1'); pce=F('PCE'); pi=F('PCEPI'); rs=F('RSAFS'); rrs=F('RRSFS'); inc=F('DSPIC96'); um=F('UMCSENT'); ip=F('INDPRO'); cf=F('CFNAIMA3'); pay=F('PAYEMS'); bci=F('BSCICP03USM665S'); rec=F('USREC').reindex(me)
rpce=(pce/pi).dropna(); gm=gdp.resample('MS').interpolate(); gq=ann(gdp,1,4)
exp_=(rec==0)
# what happened, known afterwards: growth over the year centred on the month, and whether it was speeding up or slowing
G=((gm.shift(-6)/gm.shift(6)-1)*100).reindex(me); Cg=((rpce.shift(-6)/rpce.shift(6)-1)*100).reindex(me)
def accel(ix):
    h=((ix.shift(-3)/ix.shift(3))**2-1)*100            # growth over the six months centred on the month
    return (h-h.shift(6)).reindex(me)                  # against the six months centred half a year earlier
GA=accel(gm); CA=accel(rpce)
sc=lambda x,a,s_:(50+(x-a)*s_).clip(1,100)
A={'GDP, latest quarter annualised':av(gq,4),'GDP, last two quarters':av(gq.rolling(2).mean(),4),
   'Chicago Fed activity index, 3-month average':av(cf,2),'Business survey (OECD stand-in for ISM)':av(bci,2),'Payrolls, six months annualised':av(ann(pay,6),1),'Industrial production, six months annualised':av(ann(ip,6),2)}
SV=((av(bci,2)-100)*5+50).clip(1,100)   # survey proxy: OECD business confidence (100 = normal, about 1 a typical swing) put on a 50-centred scale. ISM history is not freely published, so this is still a proxy
A['Activity as built (GDP 60, survey 40; survey is an OECD proxy)']=0.6*sc(A['GDP, last two quarters'],2,10)+0.4*SV
A['Activity reweighted (GDP 20, survey 80; survey is an OECD proxy)']=0.2*sc(A['GDP, last two quarters'],2,10)+0.8*SV
A['Surveys 55, jobs growth 25, GDP 20']=.55*z(A['Business survey (OECD stand-in for ISM)'])+.25*z(A['Payrolls, six months annualised'])+.20*z(A['GDP, last two quarters'])
A['Chicago Fed 40, surveys 30, jobs 20, GDP 10']=.40*z(A['Chicago Fed activity index, 3-month average'])+.30*z(A['Business survey (OECD stand-in for ISM)'])+.20*z(A['Payrolls, six months annualised'])+.10*z(A['GDP, last two quarters'])
m3=lambda ix:(ix.pct_change().rolling(3).mean()*100)
ninc=(inc*pi/100).dropna()   # nominal disposable income, as production scores it (DSPI = real DSPIC96 x PCE price index / 100)
Cn={'Nominal retail, 3-month average change (scoreboard)':av(m3(rs),2),'Nominal income, 3-month average change (scoreboard)':av(m3(ninc),2),'Real retail, six months annualised':av(ann(rrs,6),2),'Real income, 3-month average change':av(m3(inc),2),'Real income, six months annualised':av(ann(inc,6),2),
    'Real spending, 3-month average change (scoreboard)':av(m3(rpce),2),'Real spending, six months annualised':av(ann(rpce,6),2),'Confidence level (Michigan; scoreboard)':av(um,1),'Confidence against its own 12-month average':av(um.rolling(3).mean()-um.shift(1).rolling(12).mean(),1)}
parts=[sc(Cn['Nominal retail, 3-month average change (scoreboard)'],.3333,40),sc(Cn['Nominal income, 3-month average change (scoreboard)'],.3333,40),sc(Cn['Real spending, 3-month average change (scoreboard)'],.1667,40),sc(Cn['Confidence level (Michigan; scoreboard)'],80,1)]
Cn['Consumer as built (four equal parts)']=sum(parts)/4
Cn['Consumer reweighted (retail 35, spending 35, confidence 20, income 10)']=.35*parts[0]+.10*parts[1]+.35*parts[2]+.20*parts[3]
Cn['Real retail 35, real spending 35, confidence change 20, real income 10']=.35*z(Cn['Real retail, six months annualised'])+.35*z(Cn['Real spending, six months annualised'])+.20*z(Cn['Confidence against its own 12-month average'])+.10*z(Cn['Real income, six months annualised'])
Cn['Real retail 60, confidence change 30, real income 10 (no spending)']=.60*z(Cn['Real retail, six months annualised'])+.30*z(Cn['Confidence against its own 12-month average'])+.10*z(Cn['Real income, six months annualised'])
PER=(('early',slice('1985','2005')),('held',slice('2006',None)))
rows=[]
for fam,R,g,ga in (('act',A,G,GA),('con',Cn,Cg,CA)):
    slow=(g<1.5).astype(float).where(g.notna()&((g<1.5)|(g>2.5))&exp_)          # expansion months only: under 1.5% against over 2.5%
    acc=(ga>1.0).astype(float).where(ga.notna()&((ga>1.0)|(ga<-1.0))&exp_)      # speeding up against slowing, expansion months only
    for nm,x in R.items():
        r=dict(fam=fam,name=nm)
        for per,sl in PER:
            xe=x.where(exp_)
            r['rank_'+per]=rho(xe.loc[sl],g.where(exp_).loc[sl])                 # do higher readings go with faster growth
            r['slow_'+per]=auc(-x.loc[sl],slow.loc[sl])                          # under 1.5% ranked below over 2.5%
            r['accel_'+per]=auc((x-x.shift(6)).loc[sl],acc.loc[sl])              # six-month change in the reading against speeding up or slowing
        rows.append(r)
# ---- the unemployment turn trigger
un={'US':'UNRATE','CA':'LRUNTTTTCAM156S','AU':'LRUNTTTTAUM156S'}
REC={'CA':[('1990-04','1992-04'),('2008-11','2009-05'),('2020-03','2020-04')],'AU':[('1990-09','1991-09'),('2020-03','2020-06')]}
trig=[]
for th in (0.1,0.15,0.2,0.25,0.3,0.4,0.5):
    for per,sl in (('early',slice('1988','2005')),('held',slice('2006',None))):
        tp=fp=fn=flag=0; wm=0; lead=[]; byc={}
        for c,sid in un.items():
            u=RT._m(RGM._fred(HD,sid)); u3=u.rolling(3).mean(); gap=RT._avail(u3-u.shift(1).rolling(12).mean(),1 if c=='US' else 2).reindex(me)
            worse=((u.shift(-6)-u.shift(6))>=0.4).reindex(me)
            if c=='US': rc=(rec==1)
            else:
                rc=pd.Series(False,index=me)
                for a,b in REC[c]: rc.loc[a:b]=True
            bad=(worse|rc); f=(gap>=th); ok=gap.notna()&worse.notna()
            f,bad_=f[ok].loc[sl],bad[ok].loc[sl]
            a_,b_,c_=int((f&bad_).sum()),int((f&~bad_).sum()),int((~f&bad_).sum()); tp+=a_; fp+=b_; fn+=c_
            byc[c]=dict(caught=round(100*a_/max(a_+c_,1)),right=round(100*a_/max(a_+b_,1)),flags=a_+b_)
        trig.append(dict(th=th,per=per,caught=round(100*tp/max(tp+fn,1)),right=round(100*tp/max(tp+fp,1)),flags=tp+fp,by=byc))
out=dict(rows=rows,trig=trig,note='US; expansion months only for rank, slow and accel. 1985-2005 / 2006 on.')
json.dump(out,open(os.path.join(RESULTS,'growth_and_trigger.json'),'w'),indent=1)
d=pd.DataFrame(rows)
for fam in ('act','con'): print('\n==',fam); print(d[d.fam==fam].drop(columns='fam').set_index('name').to_string())
print(pd.DataFrame(trig).pivot(index='th',columns='per',values=['caught','right']).to_string())
for t in trig:
    if t['th'] in (0.2,0.3): print(t['th'],t['per'],t['by'])
