import pandas as pd, numpy as np
o=pd.read_parquet('../../../comp4/orders.parquet',columns=['timestamp_ns','instrument_id','price','volume','side','action','order_type'])
n=o[(o.action=='new')&(o.order_type=='limit')]
hrs=(o.timestamp_ns.max()-o.timestamp_ns.min())/3.6e12
out=[]
opts=sorted(i for i in n.instrument_id.unique() if i[-1] in 'CP' and '_20' in i)
for inst in opts:
    g=n[n.instrument_id==inst]
    mids={}
    for v in [20,50,100]:
        h=g[g.volume==v]
        b=h[h.side=='bid'][['timestamp_ns','price']].rename(columns={'price':'b'}).sort_values('timestamp_ns')
        a=h[h.side=='ask'][['timestamp_ns','price']].rename(columns={'price':'a'}).sort_values('timestamp_ns')
        m=pd.merge_asof(b,a,on='timestamp_ns',direction='nearest',tolerance=50_000_000).dropna()
        m['mid']=(m.a+m.b)/2; m['w']=m.a-m.b; mids[v]=m
    for v,m in mids.items():
        x=m[['timestamp_ns','mid','w']].sort_values('timestamp_ns')
        for u,mm in mids.items():
            if u!=v: x=pd.merge_asof(x,mm[['timestamp_ns','mid']].rename(columns={'mid':f'm{u}'}).sort_values('timestamp_ns'),on='timestamp_ns',direction='backward',tolerance=3_000_000_000)
        cols=[c for c in x.columns if c.startswith('m') and c!='mid']
        x['ref']=x[cols].median(axis=1); x=x.dropna(subset=['ref']); d=x.mid-x.ref
        hv=g[g.volume==v]; side_alt=(hv.side.values[1:]!=hv.side.values[:-1]).mean() if len(hv)>1 else np.nan
        out.append(dict(inst=inst,size=v,orders_h=round(len(hv)/hrs),pairs_h=round(len(m)/hrs),width=round(m.w.median(),2),
            off_absmed=round(d.abs().median(),3),off_p90=round(d.abs().quantile(.9),3),alt=round(side_alt,2)))
r=pd.DataFrame(out); print(r.to_string(index=False)); r.to_csv('opt_bots.csv',index=False)
