import pandas as pd, numpy as np
from scipy.stats import norm
o=pd.read_parquet('../../../comp4/orders.parquet',columns=['timestamp_ns','instrument_id','price','volume','side','action','order_type'])
hrs=(o.timestamp_ns.max()-o.timestamp_ns.min())/3.6e12
d=pd.read_parquet('opt_edges.parquet')  # bot quotes with fair
# fair series per option from bot quotes (asof)
fair=d[['timestamp_ns','inst','fair']].sort_values('timestamp_ns')
io=o[(o.action=='new')&(o.order_type=='ioc')&o.instrument_id.str.contains(r'_2027\d\d_\d{3}[CP]$')][['timestamp_ns','instrument_id','price','volume','side']].sort_values('timestamp_ns')
io=pd.merge_asof(io,fair.rename(columns={'inst':'instrument_id'}),on='timestamp_ns',by='instrument_id',direction='backward',tolerance=3_000_000_000).dropna()
# willingness: how far beyond fair the IOC is willing to trade (buyer pays up to price)
io['reach']=np.where(io.side=='bid',io.price-io.fair,io.fair-io.price)
io['und']=io.instrument_id.str[:4]
for u in ['ASML','OB5X']:
    x=io[io.und==u]
    print(u,'IOCs/h total',round(len(x)/hrs),'lots/h',round(x.volume.sum()/hrs))
    for dd in [0.05,0.10,0.15,0.20,0.30,0.50]:
        sel=x[x.reach>=dd]; print(f'  quote at fair±{dd}: {len(sel)/len(x):.0%} of IOCs reach it, lots/h {sel.volume.sum()/hrs:,.0f}, edge pool/h {sel.volume.sum()*dd/hrs:,.0f}')
