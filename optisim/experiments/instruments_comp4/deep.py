import pandas as pd, numpy as np
o=pd.read_parquet('../../../comp4/orders.parquet',columns=['timestamp_ns','instrument_id','order_id','price','volume','side','action','order_type'])
hrs=(o.timestamp_ns.max()-o.timestamp_ns.min())/3.6e12
n=o[(o.action=='new')&(o.order_type=='limit')]
def stock_fair(s,sizes=(200,500)):
    g=n[n.instrument_id==s]; ref=[]
    for v in sizes:
        h=g[g.volume==v]
        b=h[h.side=='bid'][['timestamp_ns','price']].rename(columns={'price':'b'}).sort_values('timestamp_ns')
        a=h[h.side=='ask'][['timestamp_ns','price']].rename(columns={'price':'a'}).sort_values('timestamp_ns')
        m=pd.merge_asof(b,a,on='timestamp_ns',direction='nearest',tolerance=50_000_000).dropna()
        ref.append(pd.DataFrame({'timestamp_ns':m.timestamp_ns,'m':(m.a+m.b)/2}))
    r=pd.concat(ref).sort_values('timestamp_ns'); r['f']=r.m.rolling(2,min_periods=1).mean(); return r[['timestamp_ns','f']]
W={'ASML':908.059,'AAPL':129.2445,'SAP':124.7772,'TSLA':2245.3889,'NVDA':953.2062}
F={s:stock_fair(s) for s in W}
EXP={'202703':'2027-03-19 12:00','202706':'2027-06-18 12:00','202709':'2027-09-17 12:00'}
def tau(ts,code): return (pd.Timestamp(EXP[code]).value-ts)/(365*24*3600e9)
rows=[]
targets=['ASML_DUAL','SAP_DUAL','ASML_202703_F','ASML_202706_F','ASML_202709_F','OB5X_ETF','OB5X_202703_F','OB5X_202706_F','OB5X_202709_F']
for inst in targets:
    q=n[n.instrument_id==inst][['timestamp_ns','order_id','price','volume','side']].sort_values('timestamp_ns')
    if inst.startswith('ASML'):
        q=pd.merge_asof(q,F['ASML'],on='timestamp_ns',direction='backward',tolerance=5_000_000_000); S=q.f
    elif inst.startswith('SAP'):
        q=pd.merge_asof(q,F['SAP'],on='timestamp_ns',direction='backward',tolerance=5_000_000_000); S=q.f
    else:
        for s in W: q=pd.merge_asof(q,F[s].rename(columns={'f':s}),on='timestamp_ns',direction='backward',tolerance=5_000_000_000)
        S=sum(q[s]*w for s,w in W.items())/1000
    if inst.endswith('_F'):
        fair=S*np.exp(0.03*tau(q.timestamp_ns,inst.split('_')[1]))
    elif inst=='OB5X_ETF': fair=2.5+0.25*S
    else: fair=S
    q['fair']=fair; q=q.dropna(subset=['fair'])
    q['dev']=q.price-q.fair
    q['edge']=np.where(q.side=='bid',q.price-q.fair,q.fair-q.price)
    # remove a slow common offset (e.g. index futures regime) with a 10-min rolling median of mid-dev
    q['off']=q.dev.rolling(2000,min_periods=50).median()
    q['edge_adj']=np.where(q.side=='bid',q.dev-q.off,q.off-q.dev)
    for v,g in q.groupby('volume'):
        if len(g)/hrs<300: continue
        alt=(g.side.values[1:]!=g.side.values[:-1]).mean()
        rows.append(dict(inst=inst,size=v,orders_h=round(len(g)/hrs),alt=round(alt,2),offset_med=round(g.dev.median(),3),
            edge_med=round(g.edge_adj.median(),3),ge05=round((g.edge_adj>=0.05).mean(),3),ge10=round((g.edge_adj>=0.10).mean(),3),ge20=round((g.edge_adj>=0.2).mean(),3),
            opp10_h=round((g.edge_adj>=0.10).sum()/hrs)))
r=pd.DataFrame(rows); pd.set_option('display.width',220); print(r.to_string(index=False))
