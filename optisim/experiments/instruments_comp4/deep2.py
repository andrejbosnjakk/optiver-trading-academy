import pandas as pd, numpy as np
exec(open('deep.py').read().split("rows=[]")[0])   # reuse fair builders
o_all=o
res=[]
for inst in ['ASML_202703_F','ASML_202706_F','ASML_202709_F','ASML_DUAL','SAP_DUAL','OB5X_ETF']:
    q=n[(n.instrument_id==inst)][['timestamp_ns','order_id','price','volume','side']].sort_values('timestamp_ns')
    und='SAP' if inst.startswith('SAP') else 'ASML'
    if inst=='OB5X_ETF':
        for s in W: q=pd.merge_asof(q,F[s].rename(columns={'f':s}),on='timestamp_ns',direction='backward',tolerance=5_000_000_000)
        fair=2.5+0.25*sum(q[s]*w for s,w in W.items())/1000; bots=(500,750)
    else:
        q=pd.merge_asof(q,F[und],on='timestamp_ns',direction='backward',tolerance=5_000_000_000)
        fair=q.f*np.exp(0.03*tau(q.timestamp_ns,inst.split('_')[1])) if inst.endswith('_F') else q.f; bots=(100,150)
    q['edge']=np.where(q.side=='bid',q.price-fair,fair-q.price); q=q[q.volume.isin(bots)].dropna(subset=['edge'])
    ev=o_all[(o_all.instrument_id==inst)&o_all.order_id.isin(q.order_id)].sort_values(['order_id','timestamp_ns']).copy()
    ev['prev']=ev.groupby('order_id').volume.shift(1)
    t0=ev[ev.action=='new'].set_index('order_id').timestamp_ns
    f=ev[ev.action.isin(['partialFill','fill'])].copy(); f['lots']=f.prev-f.volume; f['dt']=(f.timestamp_ns-f.order_id.map(t0))/1e6
    early=f[f.dt<=2].groupby('order_id').lots.sum(); late=f[f.dt>2].groupby('order_id').lots.sum()
    end=ev.groupby('order_id').timestamp_ns.last(); life=((end-t0)/1e6)
    q['early']=q.order_id.map(early).fillna(0); q['late']=q.order_id.map(late).fillna(0); q['life_ms']=q.order_id.map(life)
    for X in (0.10,0.20):
        e=q[q.edge>=X]
        rest=(e.volume-e.early-e.late)
        res.append(dict(inst=inst,X=X,opp_h=round(len(e)/hrs),edge=round(e.edge.mean(),3),swept_on_arrival=round(e.early.mean(),1),taken_later=round(e.late.mean(),1),
             left_unfilled=round(rest.mean(),1),life_ms_med=round(e.life_ms.median()),pool95_h=round((np.minimum(95,rest+e.late)*e.edge).sum()/hrs)))
r=pd.DataFrame(res); pd.set_option('display.width',220); print(r.to_string(index=False))
