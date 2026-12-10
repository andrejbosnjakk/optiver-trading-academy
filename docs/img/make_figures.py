# Generates the charts in docs/img from our live run logs (logs are not published; paths are local).
import pandas as pd, numpy as np, matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
R="/home/claude/runs"; OUT="/home/claude/figs/"
B1,B2,RED,GRAY="#1f1f1f","#9e9e9e","#6b6b6b","#c4c4c4"
TXT,TXT2,GRID="#111111","#5c5c5c","#ebebeb"
plt.rcParams.update({"font.family":"DejaVu Sans","font.size":10,"axes.edgecolor":GRID,"axes.labelcolor":TXT2,
 "xtick.color":TXT2,"ytick.color":TXT2,"axes.titlesize":12,"axes.titleweight":"bold","axes.titlecolor":TXT,
 "axes.titlelocation":"left","axes.spines.top":False,"axes.spines.right":False,"figure.facecolor":"white"})
def fin(fig,name,note=None,ny=0.0):
    from matplotlib.ticker import FuncFormatter
    for a in fig.axes:
        for ax_ in (a.xaxis,a.yaxis):
            if ax_.get_scale()=="linear" and isinstance(ax_.get_major_formatter(),matplotlib.ticker.ScalarFormatter):
                ax_.set_major_formatter(FuncFormatter(lambda v,p: f"{v/1000:g}k" if abs(v)>=1000 else f"{v:g}"))
    if note: fig.text(0.01,-0.02-ny,note,fontsize=8,color=TXT2,ha="left",va="top")
    fig.savefig(OUT+name,dpi=150,bbox_inches="tight"); plt.close(fig)

# 1 PnL per 10 min by build
runs=[("live21a","live21a\nbaseline"),("live24","live24\n+ prepositioning"),("live25","live25\n+ stock MM"),
      ("live26","live26\nrequest tweaks"),("live27","live27"),("live25r","live25\n(after reset)"),("live29","live29\nqueue + caps")]
vals=[]
for k,_ in runs:
    l=open(f"{R}/{k}/summary.txt").readline().split()
    pnl=float(l[l.index("over")-1]); mins=float(l[l.index("over")+1]); vals.append(pnl/mins*10)
fig,ax=plt.subplots(figsize=(8,3.8))
cols=[B1]*5+[B1,B1]; 
x=np.arange(len(runs)); bars=ax.bar(x,vals,width=0.6,color=[GRAY,"#8a8a8a","#8a8a8a","#8a8a8a","#8a8a8a","#8a8a8a",B1])
for xi,v in zip(x,vals): ax.text(xi,v+120,f"{v/1000:.1f}k",ha="center",fontsize=9,color=TXT)
ax.axvline(4.5,color=TXT2,lw=1,ls=(0,(3,3)))
ax.text(4.55,max(vals)*1.02,"exchange reset →\nbusier market",fontsize=8,color=TXT2,va="top")
ax.set_xticks(x,[l for _,l in runs],fontsize=8); ax.set_ylabel("PnL per 10 min"); ax.yaxis.grid(True,color=GRID); ax.set_axisbelow(True)
ax.set_ylim(0,max(vals)*1.12)
ax.set_title("Live PnL per 10 minutes, by build (final day, 10 Dec 2026)")
fin(fig,"pnl_by_build.png","Each bar is one 15–30 min live run on the shared exchange; market conditions differ between runs.",ny=0.05)

# 2 where the money comes from (live25, 30 min)
s=open(f"{R}/live25/summary.txt").read()
mods=[("ASML futures quoting\n(after hedges)",18292.6-3689.5),("625 prepositioning",8264.7),("Stock market making",5540.3),
      ("625 taker",4994.2),("ETF quoting",1124.0),("Dual-listing arb",572.8),("SAP hedges",-1513.3)]
tot=28850; resid=tot-sum(v for _,v in mods); mods.append(("Inventory drift\n& markout",resid))
fig,ax=plt.subplots(figsize=(8,4))
names=[m for m,_ in mods][::-1]; v=[x for _,x in mods][::-1]
ax.barh(names,v,color=[B1 if a>0 else "white" for a in v],edgecolor=[B1 if a>0 else "#6b6b6b" for a in v],hatch=None,height=0.6)
for bar,a in zip(ax.patches,v):
    if a<0: bar.set_hatch("////")
for i,a in enumerate(v): ax.text(a+(250 if a>0 else -250),i,f"{a/1000:+.1f}k",va="center",ha="left" if a>0 else "right",fontsize=9,color=TXT)
ax.axvline(0,color=TXT2,lw=0.8); ax.xaxis.grid(True,color=GRID); ax.set_axisbelow(True); ax.tick_params(axis="y",labelsize=9)
ax.set_xlim(min(v)*1.5,max(v)*1.18); ax.set_xlabel("edge vs fair value over 30 min")
ax.set_title("Where the PnL came from: live25, 30-minute run (total +28.9k)")
fin(fig,"pnl_by_module.png","Edge = fill price vs our fair value at fill time. The residual is what inventory lost after fills.",ny=0.04)

# 3 ASML pin vs caps
fig,axs=plt.subplots(1,2,figsize=(9,3.6),sharey=True)
for ax,(k,t) in zip(axs,[("live27","Uncapped (live27): pinned within a minute"),("live29","Futures capped at ±55 each, ±150 total (live29)")]):
    p=pd.read_csv(f"{R}/{k}/logs/pnl.csv"); m=(p.time_ns-p.time_ns.iloc[0])/6e10
    fut=p.pos_ASML_202703_F+p.pos_ASML_202706_F+p.pos_ASML_202709_F; hedge=p.pos_ASML+p.pos_ASML_DUAL
    m5=m.round(1); g=pd.DataFrame({"m":m5,"f":fut,"h":hedge}).groupby("m").last(); m,fut,hedge=g.index,g.f,g.h
    ax.plot(m,fut,color=B1,lw=1.6,label="3 futures (sum)"); ax.plot(m,hedge,color="#8a8a8a",lw=1.6,label="ASML + ASML_DUAL")
    for y in (180,-180): ax.axhline(y,color=TXT2,lw=0.8,ls=(0,(3,3)))
    ax.set_title(t,fontsize=10); ax.set_xlabel("minutes"); ax.yaxis.grid(True,color=GRID); ax.set_xlim(0,20)
axs[0].set_ylabel("position (lots)"); axs[0].text(19.8,184,"hedge capacity ±180",ha="right",fontsize=8,color=TXT2)
axs[0].legend(frameon=False,fontsize=8,loc="center left")
fig.subplots_adjust(top=0.82); fig.suptitle("ASML complex: futures can hold ~285 lots, the hedge legs only ~180",x=0.01,ha="left",fontsize=12,fontweight="bold",color=TXT,y=1.02)
fin(fig,"asml_pin.png","When the hedge legs hit their limits, futures quoting can only quote one side. live27 earned 1.3k there in 30 min vs ~14.6k when not pinned.",ny=0.04)

# 4 top team spread capture (inazuma, 34 s of trades)
st=["TSLA","UBER","SAP","MU","RDDT","SNDK","PLTR","NVDA"]
buy={"TSLA":11.910,"PLTR":49.277,"SNDK":47.015,"SAP":55.043,"NVDA":55.734,"UBER":19.802,"RDDT":48.825,"MU":32.282}
sell={"TSLA":11.956,"PLTR":49.376,"SNDK":47.107,"SAP":55.105,"NVDA":55.841,"UBER":19.859,"RDDT":48.899,"MU":32.352}
fig,ax=plt.subplots(figsize=(8,3.4))
sp=[sell[s]-buy[s] for s in st]; ax.bar(st,sp,color=B1,width=0.6)
for i,a in enumerate(sp): ax.text(i,a+0.002,f"{a:.3f}",ha="center",fontsize=9,color=TXT)
ax.set_ylabel("avg sell − avg buy price"); ax.yaxis.grid(True,color=GRID); ax.set_axisbelow(True)
ax.set_title("A top team's trades: sell price − buy price per stock (34 s, 16.6k lots)")
fin(fig,"competitor_spread.png","From the public trade ticker. Equal buy and sell volume per stock, mostly against bots: passive market making, ~26k lots/min.")

# 5 edge per request (live26)
lab=["625 taker","ETF quoting","Dual arb","Futures quoting","Prepositioning","Stock market making"]
ep=[2.396,1.862,1.456,1.197,0.661,0.434]; rps=[1.68,0.50,0.10,4.58,7.07,3.97]
fig,ax=plt.subplots(figsize=(8,3.4))
ax.barh(lab[::-1],ep[::-1],color=B1,height=0.6)
for i,(a,r) in enumerate(zip(ep[::-1],rps[::-1])): ax.text(a+0.03,i,f"{a:.2f}   ({r:.1f} req/s)",va="center",fontsize=9,color=TXT)
ax.set_xlim(0,3.2); ax.xaxis.grid(True,color=GRID); ax.set_axisbelow(True); ax.set_xlabel("edge per exchange request")
ax.set_title("The rate limit is the budget: edge per request by module (live26)")
fin(fig,"edge_per_request.png","25 requests/s per team (we cap at 22). The cheapest flow per request isn't the biggest source of PnL.")

# 6 queue mode volume
import re
def smm(k):
    t=open(f"{R}/{k}/summary.txt").read().split("stock_mm (")[1].splitlines()
    d={}
    for line in t[3:12]:
        f=line.split()
        if f and f[0] in st: d[f[0]]=float(f[3])
    return d
a,b=smm("live25r"),smm("live29")
fig,ax=plt.subplots(figsize=(8,3.6)); x=np.arange(len(st)); w=0.38
ax.bar(x-w/2-0.01,[a[s] for s in st],w,color="#b5b5b5",label="live25: requote on every half-tick move")
ax.bar(x+w/2+0.01,[b[s] for s in st],w,color=B1,label="live29: queue-holding quotes")
ax.set_xticks(x,st); ax.set_ylabel("lots filled per minute"); ax.yaxis.grid(True,color=GRID); ax.set_axisbelow(True)
ax.set_ylim(0,1450); ax.legend(frameon=False,fontsize=8,loc="upper right")
ax.set_title("Stock market making volume, before and after holding queue position")
fin(fig,"queue_mode.png","Same busy post-reset market, 20 min each. TSLA volume 2.4×; net edge after 5 s markout +18% overall.")
print("ok")
