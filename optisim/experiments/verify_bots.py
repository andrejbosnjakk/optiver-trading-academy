import pandas as pd, numpy as np, math
from optisim.instruments import EXPIRIES
o=pd.read_parquet("comp/orders.parquet")
T0=1795766460000000000
lim=o[(o.action=="new")&(o.order_type=="limit")]
# ASML fair: latest bid & ask of each bot size -> pair mid; fair = median over sizes
a=lim[(lim.instrument_id=="ASML")&lim.volume.isin([500,625,200])].sort_values("timestamp_ns")
cols={}
for v in (500,625,200):
    for s in ("bid","ask"):
        x=a[(a.volume==v)&(a.side==s)][["timestamp_ns","price"]].set_index("timestamp_ns").price
        cols[(v,s)]=x
df=pd.concat(cols,axis=1).sort_index().ffill()
mids=pd.concat({v:(df[(v,"bid")]+df[(v,"ask")])/2 for v in (500,625,200)},axis=1)
fair=mids.median(axis=1).dropna(); fair=fair[~fair.index.duplicated(keep="last")]
print("pair-mid spread (max-min over sizes): median", round((mids.max(axis=1)-mids.min(axis=1)).median(),4),
      "p95", round((mids.max(axis=1)-mids.min(axis=1)).quantile(.95),4))
F=pd.DataFrame({"timestamp_ns":fair.index.values,"fair":fair.values})
def fair_at(ts):
    q=pd.DataFrame({"timestamp_ns":np.asarray(ts,dtype="int64")}).reset_index()
    q=q.sort_values("timestamp_ns")
    r=pd.merge_asof(q,F,on="timestamp_ns").sort_values("index")
    return r.fair.values
print("fair changes/min:", round(len(F)/((F.timestamp_ns.iloc[-1]-F.timestamp_ns.iloc[0])/60e9),1))
exp={k:v for k,v in EXPIRIES.items()} if isinstance(EXPIRIES,dict) else None
print("EXPIRIES:", EXPIRIES)
YEAR=365*86400
def g_of(inst, ts):
    e=EXPIRIES[inst.split("_")[1]].timestamp()
    return np.exp(0.03*(e-np.asarray(ts)/1e9)/YEAR)
# 1) does fair predict the future better than the BBO mid?  sample every 1 s
pb=pd.read_parquet("comp/pricebooks.parquet") if False else None
grid=np.arange(T0, F.timestamp_ns.iloc[-1]-10e9, 1e9).astype("int64")
f0=fair_at(grid); f5=fair_at(grid+5_000_000_000)
# BBO mid from the rebuilt book is costly; use the bots' tightest pair as proxy: best of bid/ask over sizes
bb=df[[(v,"bid") for v in (500,625,200)]].max(axis=1); ba=df[[(v,"ask") for v in (500,625,200)]].min(axis=1)
bm=((bb+ba)/2); bm=bm[~bm.index.duplicated(keep="last")]
B=pd.DataFrame({"timestamp_ns":bm.index.values,"m":bm.values})
def m_at(ts):
    q=pd.DataFrame({"timestamp_ns":ts}); return pd.merge_asof(q,B,on="timestamp_ns").m.values
m0=m_at(grid); m5=m_at(grid+5_000_000_000)
print(f"5s ahead: |fair_now - fair_5s| mean {np.nanmean(abs(f0-f5)):.4f};  |botBBOmid_now - fair_5s| {np.nanmean(abs(m0-f5)):.4f}")
# 2) futures makers 100/150 vs fair*g
for inst in ["ASML_202703_F","ASML_202706_F","ASML_202709_F"]:
    x=lim[(lim.instrument_id==inst)&lim.volume.isin([100,150])&(lim.timestamp_ns>=T0)]
    fv=fair_at(x.timestamp_ns.values)*g_of(inst,x.timestamp_ns.values)
    d=(x.price.values-fv)
    print(inst, "maker offset vs fair*g: bid median", round(np.nanmedian(d[x.side.values=="bid"]),3),
          "ask median", round(np.nanmedian(d[x.side.values=="ask"]),3),
          "| centre (bid+ask)/2 - fair: sd", round(np.nanstd(d),3))
# 3) taker 50-lot IOCs: limit price vs fair, and markout
for inst in ["ASML_202703_F","ASML_202706_F","ASML_202709_F","ASML_DUAL"]:
    x=o[(o.instrument_id==inst)&(o.action=="new")&(o.order_type=="ioc")&(o.volume==50)&(o.timestamp_ns>=T0)]
    ts=x.timestamp_ns.values
    g=g_of(inst,ts) if inst.endswith("_F") else 1.0
    fv=fair_at(ts)*g; sgn=np.where(x.side.values=="bid",1,-1)
    agg=sgn*(x.price.values-fv)            # how far through fair the IOC is willing to go
    mo1=sgn*(fair_at(ts+1_000_000_000)*g-fv); mo5=sgn*(fair_at(ts+5_000_000_000)*g-fv)
    print(f"{inst}: n/min {len(x)/((o.timestamp_ns.max()-T0)/60e9):.1f}  willing-through-fair p50 {np.nanmedian(agg):.2f} "
          f"|max| {np.nanmax(abs(agg)):.2f}  >=0.2: {np.nanmean(agg>=0.2):.0%}  >=0.5: {np.nanmean(agg>=0.5):.0%}  "
          f"markout 1s {np.nanmean(mo1):+.4f} 5s {np.nanmean(mo5):+.4f}")
