import pandas as pd, numpy as np
from math import log, sqrt, exp
from scipy.stats import norm
o=pd.read_parquet('../../../comp4/orders.parquet',columns=['timestamp_ns','instrument_id','order_id','price','volume','side','action','order_type'])
hrs=(o.timestamp_ns.max()-o.timestamp_ns.min())/3.6e12
n=o[(o.action=='new')&(o.order_type=='limit')]
# underlying fair from non-625 stock bots (200 & 500 lots)
def stock_fair(s):
    g=n[n.instrument_id==s]; ref=[]
    for v in (200,500):
        h=g[g.volume==v]
        b=h[h.side=='bid'][['timestamp_ns','price']].rename(columns={'price':'b'}).sort_values('timestamp_ns')
        a=h[h.side=='ask'][['timestamp_ns','price']].rename(columns={'price':'a'}).sort_values('timestamp_ns')
        m=pd.merge_asof(b,a,on='timestamp_ns',direction='nearest',tolerance=50_000_000).dropna()
        ref.append(pd.DataFrame({'timestamp_ns':m.timestamp_ns,'m':(m.a+m.b)/2}))
    r=pd.concat(ref).sort_values('timestamp_ns'); r['f']=r.m.rolling(2,min_periods=1).mean(); return r[['timestamp_ns','f']]
W={'ASML':908.059,'AAPL':129.2445,'SAP':124.7772,'TSLA':2245.3889,'NVDA':953.2062}
F={s:stock_fair(s) for s in W}
exp_ns=pd.Timestamp('2027-03-19 12:00:00').value
rows=[]
for inst in sorted(i for i in n.instrument_id.unique() if i[-1] in 'CP' and '_2027' in i):
    q=n[n.instrument_id==inst][['timestamp_ns','order_id','price','volume','side']].sort_values('timestamp_ns')
    und=inst.split('_')[0]; K=float(inst.split('_')[2][:3]); kind=inst[-1]
    if und=='ASML':
        q=pd.merge_asof(q,F['ASML'],on='timestamp_ns',direction='backward',tolerance=5_000_000_000); S=q.f; sig=3.0
    else:
        X=0
        for s,w in W.items():
            q=pd.merge_asof(q,F[s].rename(columns={'f':s}),on='timestamp_ns',direction='backward',tolerance=5_000_000_000)
        S=sum(q[s]*w for s,w in W.items())/1000; sig=1.5
    tau=(exp_ns-q.timestamp_ns)/(365*24*3600e9); r=0.03
    d1=(np.log(S/K)+(r+sig*sig/2)*tau)/(sig*np.sqrt(tau)); d2=d1-sig*np.sqrt(tau)
    call=S*norm.cdf(d1)-K*np.exp(-r*tau)*norm.cdf(d2); put=call-S+K*np.exp(-r*tau)
    q['fair']=call if kind=='C' else put
    q['edge']=np.where(q.side=='bid',q.price-q.fair,q.fair-q.price)
    q['inst']=inst; q['und']=und; rows.append(q.dropna(subset=['fair']))
d=pd.concat(rows); d.to_parquet('opt_edges.parquet')
print('mean (price-fair) by size to check sigma bias:')
d['pm']=np.where(d.side=='bid',d.price-d.fair,d.price-d.fair)
s=d.groupby(['inst','volume']).agg(n=('edge','size'),signed_dev=('pm','median'),edge_med=('edge','median'),
   ge05=('edge',lambda x:(x>=0.05).mean()),ge10=('edge',lambda x:(x>=0.10).mean()),ge20=('edge',lambda x:(x>=0.20).mean()))
s=s[s.n>2000]; print(s.round(3).to_string())
