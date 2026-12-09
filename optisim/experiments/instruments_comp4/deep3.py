import pandas as pd, numpy as np
exec(open('deep.py').read().split("rows=[]")[0])
for inst,und in [('ASML_DUAL','ASML'),('SAP_DUAL','SAP')]:
    q=n[(n.instrument_id==inst)&n.volume.isin([100,150])][['timestamp_ns','price','volume','side']].sort_values('timestamp_ns')
    q=pd.merge_asof(q,F[und],on='timestamp_ns',direction='backward',tolerance=5_000_000_000).dropna()
    q['edge']=np.where(q.side=='bid',q.price-q.f,q.f-q.price)
    e=q[q.edge>=0.10].copy(); e['dir']=np.where(e.side=='bid',-1,1)   # our position change
    alt=(e.dir.values[1:]!=e.dir.values[:-1]).mean()
    # run lengths of same direction
    runs=(e.dir!=e.dir.shift()).cumsum(); rl=e.groupby(runs).size()
    # dual premium vs stock fair (mid of bot quotes) over time
    q['mid_dev']=np.where(q.side=='bid',q.price+0.2,q.price-0.2)-q.f
    prem=q.set_index(pd.to_datetime(q.timestamp_ns)).mid_dev.resample('1min').median()
    print(inst,'opps',len(e),'alternation',round(alt,2),'run length median',rl.median(),'p90',rl.quantile(.9),
          '| premium vs stock (1-min median): p10 %.2f p50 %.2f p90 %.2f' % tuple(prem.quantile([.1,.5,.9])))
