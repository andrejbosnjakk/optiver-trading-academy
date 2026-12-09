import pandas as pd, numpy as np
o=pd.read_parquet('../../../comp4/orders.parquet',columns=['timestamp_ns','instrument_id','order_id','price','volume','side','action','order_type'])
exec(open('deep.py').read().split("W={")[0].split("n=o[")[0])  # nothing heavy
n=o[(o.action=='new')&(o.order_type=='limit')]
def stock_fair(s,sizes):
    g=n[n.instrument_id==s]; ref=[]
    for v in sizes:
        h=g[g.volume==v]
        b=h[h.side=='bid'][['timestamp_ns','price']].rename(columns={'price':'b'}).sort_values('timestamp_ns')
        a=h[h.side=='ask'][['timestamp_ns','price']].rename(columns={'price':'a'}).sort_values('timestamp_ns')
        m=pd.merge_asof(b,a,on='timestamp_ns',direction='nearest',tolerance=50_000_000).dropna()
        ref.append(pd.DataFrame({'timestamp_ns':m.timestamp_ns,'m':(m.a+m.b)/2}))
    r=pd.concat(ref).sort_values('timestamp_ns'); r['f']=r.m.rolling(2,min_periods=1).mean(); return r[['timestamp_ns','f']]
out=[]
for s in ['MU','PLTR','RDDT','SNDK','UBER','NVDA','TSLA']:
    g=o[o.instrument_id==s].sort_values('timestamp_ns')
    F=stock_fair(s,(200,300) if s not in ('NVDA','TSLA') else (200,500))
    new=g[(g.action=='new')&(g.order_type=='limit')]
    info=new.set_index('order_id')[['timestamp_ns','price','volume','side']]
    b625=new[new.volume==625][['timestamp_ns','order_id','price','side']]
    b625=pd.merge_asof(b625.sort_values('timestamp_ns'),F,on='timestamp_ns',direction='backward',tolerance=5_000_000_000).dropna()
    b625['edge625']=np.where(b625.side=='bid',b625.price-b625.f,b625.f-b625.price)   # edge for whoever trades with it
    b625=b625[b625.edge625>=0.05]
    # resting orders filled within 2 ms of a 625 arrival, on the opposite side
    fills=g[g.action.isin(['partialFill','fill'])][['timestamp_ns','order_id','volume','side']]
    fills=fills.sort_values('timestamp_ns')
    prev=g.groupby('order_id').volume.shift(1); g2=g.assign(prev=prev)
    fl=g2[g2.action.isin(['partialFill','fill'])].copy(); fl['lots']=fl.prev-fl.volume
    rows=[]
    T=b625[['timestamp_ns','order_id','side','f','edge625']].rename(columns={'timestamp_ns':'t625','order_id':'oid625','side':'side625'})
    fl=fl.sort_values('timestamp_ns')
    m=pd.merge_asof(fl,T.sort_values('t625'),left_on='timestamp_ns',right_on='t625',direction='backward',tolerance=2_000_000).dropna(subset=['t625'])
    m=m[(m.order_id!=m.oid625)&(m.side!=m.side625)]
    m=m.join(info[~info.index.duplicated()][['timestamp_ns','price','volume']].rename(columns={'timestamp_ns':'t_new','price':'px','volume':'size0'}),on='order_id'); m=m.dropna(subset=['size0'])
    m['age_ms']=(m.t625-m.t_new)/1e6
    m['maker_edge']=np.where(m.side=='bid',m.f-m.px,m.px-m.f)
    m['cls']=np.where(m.size0.isin([200,300,500,20]),'bot '+m.size0.astype(int).astype(str),'other size')
    hrs=(o.timestamp_ns.max()-o.timestamp_ns.min())/3.6e12
    s_=m.groupby('cls').agg(lots_h=('lots',lambda x:x.sum()/hrs),edge=('maker_edge','mean'),age_ms_med=('age_ms','median'),sizes=('size0',lambda x:x.value_counts().head(4).to_dict()))
    s_['stock']=s; out.append(s_)
    per=m.groupby('oid625').agg(reach=('maker_edge','max'),lots=('lots','sum'),other=('lots',lambda x:x[m.loc[x.index,'cls']=='other size'].sum()))
    q=per.reach.quantile([.25,.5,.75,.9]).round(3).to_dict()
    tot=len(b625)
    for X in (0.05,0.06,0.08,0.10,0.12):
        reach_share=(per.reach>=X).sum()/max(tot,1)
        print(f'{s} X={X}: share of 625 orders whose sweep reaches fair±{X}: {reach_share:.2f}', end='; ')
    print(f' | median lots swept per order {per.lots.median():.0f}, other-size lots {per.other.median():.0f}; reach quantiles {q}', flush=True)
r=pd.concat(out); pd.set_option('display.width',250); print(r.round(3).to_string())

# --- reach of each 625 sweep (max maker edge reached) and how full the queue was at that edge
print("\nSWEEP REACH (per 625 order >= 0.05 off fair, across the stocks above)")
