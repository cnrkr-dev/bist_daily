"""BIST Copilot: daily multi-strategy screening. pip install supabase pandas numpy"""
import os, logging, sys
from datetime import date, timedelta
import numpy as np
import pandas as pd
from supabase import create_client

SRC='bist_daily'; DST='bist_daily_scores_copilot'
FIELDS='trade_date,instrument_series_code,ticker,opening_price,highest_price,lowest_price,closing_price,vwap,total_traded_volume,total_traded_value'
logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
def num(v):
    try:
        f=float(v)
        return round(f,5) if np.isfinite(f) else None
    except (ValueError,TypeError): return None

def ema(s,n): return s.ewm(span=n,adjust=False,min_periods=n).mean()
def rsi(s,n=14):
    d=s.diff(); a=d.clip(lower=0).ewm(alpha=1/n,adjust=False,min_periods=n).mean()
    b=(-d.clip(upper=0)).ewm(alpha=1/n,adjust=False,min_periods=n).mean()
    r=100-100/(1+a/b.replace(0,np.nan))
    return r.mask((b==0)&(a>0),100).mask((a==0)&(b>0),0).mask((a==0)&(b==0),50)

def features(g):
    g=g.copy(); c=g.closing_price; h=g.highest_price; l=g.lowest_price; v=g.total_traded_volume
    for n in (20,50,200): g['ema'+str(n)]=ema(c,n)
    g['rsi14']=rsi(c)
    mac=ema(c,12)-ema(c,26); g['macd_hist']=mac-ema(mac,9)
    mid=c.rolling(20).mean(); sd=c.rolling(20).std();g['bb_lower']=mid-2*sd
    tr=pd.concat([h-l,(h-c.shift()).abs(),(l-c.shift()).abs()],axis=1).max(axis=1)
    atr=tr.ewm(alpha=1/14,adjust=False,min_periods=14).mean();g['atr14']=atr
    up=h.diff();dn=-l.diff()
    pdm=up.where((up>dn)&(up>0),0).ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    mdm=dn.where((dn>up)&(dn>0),0).ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    pdi=100*pdm/atr.replace(0,np.nan); mdi=100*mdm/atr.replace(0,np.nan)
    dx=100*(pdi-mdi).abs()/(pdi+mdi).replace(0,np.nan)
    g['adx14']=dx.ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    g['relative_volume']=v/v.shift().rolling(20).mean().replace(0,np.nan)
    g['obv']=(np.sign(c.diff()).fillna(0)*v).cumsum()
    g['obv_slope']=(g.obv-g.obv.shift(10))/v.rolling(20).sum().replace(0,np.nan)
    loc=((2*c-h-l)/(h-l).replace(0,np.nan)).fillna(0)
    g['money_flow20']=(loc*v).rolling(20).sum()/v.rolling(20).sum().replace(0,np.nan)
    g['above_vwap']=(c>g.vwap)&g.vwap.notna()
    return g

def zones(g,close,atr):
    """20-day swing extrema, Fibonacci, approximate volume profile; ATR-clustered zones."""
    z=g.tail(20).reset_index(drop=True); hi=z.highest_price.to_numpy();lo=z.lowest_price.to_numpy()
    low=float(lo.min()); high=float(hi.max()); span=high-low
    pts=[]
    for i in range(2,len(z)-2):
        if hi[i]>=max(hi[i-2:i+3]):pts.append((float(hi[i]),2.5,'swing'))
        if lo[i]<=min(lo[i-2:i+3]):pts.append((float(lo[i]),2.5,'swing'))
    for r in (0,.236,.382,.5,.618,.786,1):pts.append((low+span*r,1.2,'fib'))
    if span>0:
        edges=np.linspace(low,high,41); hist=np.zeros(40)
        for row in z.itertuples():
            v=float(row.total_traded_volume); a=float(row.lowest_price); b=float(row.highest_price)
            if v<=0 or b<=a:continue
            hist+=v*np.maximum(0,np.minimum(edges[1:],b)-np.maximum(edges[:-1],a))/(b-a)
            if pd.notna(row.vwap) and a<=row.vwap<=b:
                hist[int(np.clip(np.searchsorted(edges,float(row.vwap))-1,0,39))]+=v*.25
        for i in np.argsort(hist)[-5:]:
            if hist[i]>0:pts.append((float((edges[i]+edges[i+1])/2),1+2*hist[i]/hist.max(),'volume'))
    width=max(.35*atr,.003*close)
    groups=[]
    for p,w,kind in sorted(pts):
        if groups and p-groups[-1]['max']<=width:
            a=groups[-1];a['sum']+=p*w;a['weight']+=w;a['max']=p;a['kinds'].add(kind)
        else:groups.append({'min':p,'max':p,'sum':p*w,'weight':w,'kinds':{kind}})
    out=[]
    for a in groups:
        center=a['sum']/a['weight'];half=max(width*.4,(a['max']-a['min'])/2)
        out.append({'low':num(center-half),'high':num(center+half),'center':num(center),
                    'strength':num(a['weight']),'sources':sorted(a['kinds']),
                    'tests':int(sum((z.lowest_price<=center+half)&(z.highest_price>=center-half)))})
    support=sorted((a for a in out if a['high']<close),key=lambda a:a['high'],reverse=True)
    resistance=sorted((a for a in out if a['low']>close),key=lambda a:a['low'])
    return support,resistance,out

def analyze(g):
    if len(g)<210:return None
    g=features(g);x=g.iloc[-1];p=g.iloc[-2]; c=float(x.closing_price);atr=num(x.atr14)
    if not atr or c<=0 or x.total_traded_volume<=0 or pd.isna(x.rsi14) or pd.isna(x.adx14):return None
    rv=num(x.relative_volume) or 0;cmf=num(x.money_flow20) or 0;obv=num(x.obv_slope) or 0
    above=bool(x.above_vwap);r=float(x.rsi14)
    sup,res,all_zones=zones(g,c,atr)
    # Independent trend / accumulation / rebound scores.
    trend=int(20*(c>x.ema20)+15*(x.ema20>x.ema50)+15*(x.ema50>x.ema200)
              +15*(x.macd_hist>0)+15*(45<=r<=70)+10*(x.adx14>=20)+10*(obv>0))
    last5=g.tail(5);last10=g.tail(10)
    vwap_days=int(last5.above_vwap.sum())
    upvol=float(last10.loc[last10.closing_price.diff()>0,'total_traded_volume'].sum())
    downvol=float(last10.loc[last10.closing_price.diff()<0,'total_traded_volume'].sum())
    volume_ratio=upvol/max(downvol,1)
    quiet=bool((last10.closing_price.max()/last10.closing_price.min()-1)<.09 and cmf>0.05)
    accumulation=int(min(100,20*vwap_days/5+20*min(max(rv,0)/2,1)+20*max(0,min(cmf/.25,1))
                     +15*max(0,min(obv/.15,1))+15*min(volume_ratio/2,1)+10*quiet))
    accumulation_phase=('STRONG' if accumulation>=80 and vwap_days>=4 else
                        'DEVELOPING' if accumulation>=65 else 'EARLY' if accumulation>=45 else 'NONE')
    oversold=(25 if r<30 else 15 if r<38 else 0)+(20 if c<x.bb_lower else 10 if c<x.ema20*.93 else 0)
    oversold+=15 if c<x.ema20*.9 else 0
    reversal=(15 if pd.notna(x.opening_price) and c>x.opening_price else 0)
    reversal+=10 if x.macd_hist>p.macd_hist else 0
    reversal+=10 if above else 0
    reversal+=5 if rv>=1.2 else 0
    rebound=int(min(100,oversold+reversal))
    # Divergence: lower price low, higher RSI low over two disjoint 10-day windows.
    old=g.iloc[-20:-10];new=g.iloc[-10:]
    divergence=bool(new.lowest_price.min()<old.lowest_price.min() and new.rsi14.min()>old.rsi14.min())
    higher_low=bool(g.lowest_price.iloc[-5:].min()>g.lowest_price.iloc[-10:-5].min())
    if oversold>=25 and reversal>=20 and (divergence or higher_low):bottom='REVERSAL_CONFIRMED'
    elif oversold>=20 and (divergence or higher_low or reversal>=15):bottom='BASE_FORMING'
    elif oversold>=15:bottom='OVERSOLD'
    else:bottom='NONE'
    # Breakout based on levels calculated EXCLUDING the current day to avoid lookahead.
    prior_sup,prior_res,_=zones(g.iloc[:-1],float(p.closing_price),float(p.atr14) if pd.notna(p.atr14) else atr)
    crossed=[z for z in prior_res if p.closing_price<=z['high'] and c>z['high']]
    top_close=(c-x.lowest_price)/max(x.highest_price-x.lowest_price,1e-9)
    breakout=int(30*bool(crossed)+20*(rv>=1.5)+20*above+15*(x.macd_hist>0)+15*(top_close>=.75))
    failed=any(x.highest_price>z['high'] and c<z['low'] for z in prior_res)
    false_breakout=int(min(100,55*failed+20*(top_close<.4)+15*(rv>=1.5 and not above)+10*(x.highest_price-c>1.5*max(c-x.lowest_price,1e-9))))
    # Risk plan uses support zones and ATR; all prices are scenario levels, not orders.
    entry_low=num(max(.01,c-.25*atr));entry_high=num(c+.15*atr)
    stop=num(min(sup[0]['low']-.25*atr,c-1.5*atr)) if sup else num(c-2*atr)
    targets=[z['low'] for z in res if z['low']>c]
    target1=num(targets[0]) if targets else num(c+2*atr)
    target2=num(targets[1]) if len(targets)>1 else num(max(target1+atr,c+3*atr))
    rr=num((target1-c)/(c-stop)) if stop<c else None
    risk='HIGH' if rr is None or rr<1 or false_breakout>=55 else 'MEDIUM' if rr<2 or atr/c>.05 else 'LOW'
    qualified={'TREND':trend if trend>=65 and c>x.ema50 else 0,
               'BIRIKIM':accumulation if accumulation>=65 and cmf>0 and rv>=1.1 else 0,
               'TEPKI':rebound if rebound>=60 and oversold>=25 and reversal>=15 else 0,
               'KIRILIM':breakout if crossed and breakout>=70 and false_breakout<55 else 0}
    kind=max(qualified,key=qualified.get) if any(qualified.values()) else 'NOTR'
    score=int(qualified[kind]) if kind!='NOTR' else int(max(trend,accumulation,rebound,breakout))
    signal='GUCLU_ADAY' if kind!='NOTR' and score>=75 and risk!='HIGH' else 'IZLE' if kind!='NOTR' else 'ZAYIF'
    extra={'accumulation':{'vwap_days_5':vwap_days,'up_down_volume_ratio_10':num(volume_ratio),'quiet_range':quiet},
           'bottom':{'positive_rsi_divergence':divergence,'higher_low':higher_low,'oversold_points':oversold,'reversal_points':reversal},
           'breakout':{'crossed_prior_resistance':bool(crossed),'failed_breakout':bool(failed)},
           'support_zones':sup[:3],'resistance_zones':res[:3],
           'volume_profile_note':'Daily volume uniformly allocated across low-high, with VWAP bonus; approximate',
           'institutional_proxy_only':True}
    return {'trade_date':str(x.trade_date),'instrument_series_code':str(x.instrument_series_code),
      'ticker':str(x.ticker) if pd.notna(x.ticker) else None,'score':score,'signal':signal,'setup':kind,
      'candidate_score':score,'candidate_type':kind,'trend_score':trend,'institutional_score':accumulation,
      'rebound_score':rebound,'breakout_score':breakout,'false_breakout_risk':false_breakout,
      'accumulation_phase':accumulation_phase,'bottom_phase':bottom,'close_price':num(c),'vwap':num(x.vwap),
      'rsi14':num(r),'macd_hist':num(x.macd_hist),'ema20':num(x.ema20),'ema50':num(x.ema50),
      'ema200':num(x.ema200),'atr14':atr,'adx14':num(x.adx14),'relative_volume':num(rv),
      'obv_slope':num(obv),'money_flow20':num(cmf),'support1':sup[0]['center'] if sup else None,
      'support2':sup[1]['center'] if len(sup)>1 else None,'resistance1':res[0]['center'] if res else None,
      'resistance2':res[1]['center'] if len(res)>1 else None,'entry_zone_low':entry_low,
      'entry_zone_high':entry_high,'stop_loss':stop,'target1':target1,'target2':target2,
      'risk_reward':rr,'risk_level':risk,'indicators':extra}

def main():
    client=create_client(os.environ['SUPABASE_URL'],os.environ['SUPABASE_SERVICE_KEY'])
    start=(date.today()-timedelta(days=500)).isoformat();rows=[];offset=0;page=750
    while True:
        batch=(client.table(SRC).select(FIELDS).gte('trade_date',start)
               .order('trade_date').order('instrument_series_code').range(offset,offset+page-1).execute().data)
        rows.extend(batch)
        if len(batch)<page:break
        offset+=page
    if not rows:logging.warning('No source data');return
    df=pd.DataFrame(rows)
    for col in ['opening_price','highest_price','lowest_price','closing_price','vwap','total_traded_volume','total_traded_value']:
        df[col]=pd.to_numeric(df[col],errors='coerce')
    df=df.dropna(subset=['trade_date','instrument_series_code','highest_price','lowest_price','closing_price','total_traded_volume'])
    df=df[(df.lowest_price>0)&(df.highest_price>=df.lowest_price)&(df.total_traded_volume>=0)]
    if df.empty:return
    latest=df.trade_date.max();out=[]
    for key,g in df.groupby('instrument_series_code'):
        g=g.sort_values('trade_date').drop_duplicates('trade_date',keep='last')
        if g.trade_date.iloc[-1]!=latest:continue
        try:
            item=analyze(g)
            if item:out.append(item)
        except (ValueError,TypeError,ZeroDivisionError,IndexError) as e:logging.warning('Skip %s: %s',key,e)
    for i in range(0,len(out),100):
        client.table(DST).upsert(out[i:i+100],on_conflict='trade_date,instrument_series_code').execute()
    logging.info('Date %s; saved %s scores; source rows %s',latest,len(out),len(df))
    for x in sorted(out,key=lambda a:a['score'],reverse=True)[:15]:
        logging.info('%s %s %s risk=%s',x['ticker'],x['candidate_type'],x['score'],x['risk_level'])
if __name__=='__main__':
    try:main()
    except Exception:logging.exception('Failed');sys.exit(1)
