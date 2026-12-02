from market_build import *

def option_data(idx):
    eligible=info('option_underlyings.json',[]);parts=[]
    spot={}
    for r in source('wsd',lambda a:a[0] in eligible and a[1]=='close' and a[2]=='2026-06-01'):
        s=table(r).set_index('date').close;spot[r['codes'][0]]=pd.concat([s.rename('spot'),(np.log(s/s.shift()).rolling(20).std()*np.sqrt(252)*100).rename('rv')],axis=1)
    books={}
    for r in source('wst',lambda a:a[1]=='bid1,ask1,bsize1,asize1'):
        if not r['times'] or not r['codes']:continue
        day=r['args'][2][:10];v=table(r)
        if v.empty:continue
        v['stamp']=r['times'];x=v[v.stamp.map(lambda t:t[:10]==day and '14:50:00'<=t[11:19]<='15:00:00')]
        if x.empty:continue
        x=x.iloc[-1];bid=x.get('bid1');ask=x.get('ask1')
        if not (pd.notna(bid) and pd.notna(x.get('bsize1')) and x.bsize1>0 and 0<bid<1e20):bid=None
        if not (pd.notna(ask) and pd.notna(x.get('asize1')) and x.asize1>0 and 0<ask<1e20):ask=None
        if bid is not None and ask is not None and bid>ask:bid=ask=None
        if bid is not None or ask is not None: books[(day,r['codes'][0])]=(bid,ask,x.stamp,r['id'])
    ss={}
    for r in source('wss',lambda a:'us_impliedvol' in a[1]):
        day=dict(k.split('=',1) for k in r['args'][2].split(';')).get('tradeDate','')
        if len(day)!=8 or not day.isdigit():continue
        day=f'{day[:4]}-{day[4:6]}-{day[6:]}'
        for row in srows(r): ss[(day,row['wind_code'])]=row
    for r in source('wset',lambda a:a[0]=='optionchain'):
        opts=dict(k.split('=',1) for k in r['args'][1].split(';'))
        day=opts['date'];under=opts['us_code']
        if under not in eligible or not OPSTART<=day<=END:continue
        data=records(r)
        if not data:continue
        vals=spot.get(under)
        for row in data:
            code=row['option_code'].upper(); expiry=row['last_tradedate'][:10]; listed=row['first_tradedate'][:10]
            if row.get('us_code')!=under or not listed<=day<=expiry:raise ValueError(f'option directory {day} {code}')
            q=ss.get((day,code),{})
            item=dict(date=day,wind_code=code,underlying=under,expiry=expiry,**row,directory_source_date=day,directory_basis='Wind当日目录',directory_request_id=r['id'],directory_fetched_at_bjt=r['finished'])
            for field in OPT_FIELDS.split(','):item[field]=q.get(field)
            item['request_id']=q.get('request_id');item['fetched_at_bjt']=q.get('fetched_at_bjt')
            item['quote_method']='WSS'
            item['spot_close']=vals.loc[day,'spot'] if vals is not None and day in vals.index else None
            item['rv20_pct']=vals.loc[day,'rv'] if vals is not None and day in vals.index else None
            item['bid1'],item['ask1'],item['book_timestamp_bjt'],item['book_request_id']=books.get((day,code),(None,)*4)
            parts.append(item)
    for p in sorted((PROC/'early_options').glob('*.parquet')):
        earlier=pd.read_parquet(p)
        if earlier.empty:continue
        vals=spot.get(earlier.underlying.iloc[0])
        earlier['spot_close']=earlier.date.map(vals.spot) if vals is not None else np.nan
        earlier['rv20_pct']=earlier.date.map(vals.rv) if vals is not None else np.nan
        earlier['quote_method']='WSD'
        parts.extend(earlier.to_dict('records'))
    return option_analytics(pd.DataFrame(parts),out)

def option_analytics(f,out):
    cols=['date','wind_code','underlying','expiry','strike_price','call_put',*OPT_FIELDS.split(','),'bid1','ask1']
    if f.empty:return out(FILES[10],pd.DataFrame(columns=cols))
    if f.duplicated(['date','wind_code']).any(): raise ValueError('overlapping option identity')
    for field in OPT_FIELDS.split(','):f[field]=num(f[field])
    f['iv_pct']=(f.us_impliedvol.where(f.us_impliedvol.gt(0))*100)
    f['iv_minus_rv_pp']=f.iv_pct-f.rv20_pct;f['greeks_source']=np.where(f.delta.notna()|f.gamma.notna(),'Wind '+f.quote_method,'')
    gamma=f.gamma.where(f.gamma.ge(0));scale=f.spot_close.pow(2)*f.oi*f.multiplier*.01
    f['gross_gamma_cny_per_1pct']=gamma*scale
    f['call_long_put_short_scenario_cny']=f.gross_gamma_cny_per_1pct*np.where(f.call_put=='认购',1,-1)
    sums=[]
    for (day,u,exp),g in f.groupby(['date','underlying','expiry']):
        s={'date':day,'underlying':u,'expiry':exp,'directory_contracts':len(g),'price_count':g.close.notna().sum(),'iv_count':g.iv_pct.notna().sum(),
           'oi_count':g.oi.notna().sum(),'volume_count':g.volume.notna().sum(),'gamma_count':g.gross_gamma_cny_per_1pct.notna().sum(),'rv20_pct':g.rv20_pct.iloc[0],
           'gross_gamma_observed_cny':g.gross_gamma_cny_per_1pct.sum(min_count=1),'call_long_put_short_scenario_cny':g.call_long_put_short_scenario_cny.sum(min_count=1)}
        for field in ('volume','oi'):
            sides=g.groupby('call_put')[field].agg(['sum','count','size'])
            if {'认购','认沽'}<=set(sides.index) and sides['count'].eq(sides['size']).all() and sides.loc['认购','sum']>0:
                s['pcr_'+field]=sides.loc['认沽','sum']/sides.loc['认购','sum']
        # Compare standard lot sizes; adjusted ETF series remain in traded OI and PCR.
        valid=g[g.volume.gt(0)&g.iv_pct.gt(0)&g.close.gt(0)&g.delta.abs().le(1)&g.spot_close.gt(0)]
        standard=g.multiplier.mode()
        if len(standard):valid=valid[valid.multiplier.eq(standard.iloc[0])]
        obs=valid.pivot_table(index='strike_price',columns='call_put',values='iv_pct',aggfunc='first').dropna()
        if {'认购','认沽'}<=set(obs.columns) and len(obs):
            k=(obs.index-g.spot_close.iloc[0]).to_numpy() if hasattr(obs.index-g.spot_close.iloc[0],'to_numpy') else np.asarray(obs.index-g.spot_close.iloc[0])
            strike=obs.index[np.abs(k).argmin()];s.update(atm_strike=strike,atm_iv_pct=obs.loc[strike,['认购','认沽']].mean())
        for cp,side in [('认购','call'),('认沽','put')]:
            wing=valid[valid.call_put.eq(cp) & (valid.delta>0 if side=='call' else valid.delta<0)].copy()
            if len(wing):
                obsrow=wing.loc[(wing.delta.abs()-.25).abs().idxmin()]
                if abs(abs(obsrow.delta)-.25)<=.05:
                    s[side+'25_delta']=obsrow.delta;s[side+'25_strike']=obsrow.strike_price;s[side+'25_iv_pct']=obsrow.iv_pct
        c=s.get('call25_iv_pct',np.nan);p=s.get('put25_iv_pct',np.nan);a=s.get('atm_iv_pct',np.nan)
        s['rr25_call_minus_put_pp']=c-p;s['put_minus_call_skew_pp']=p-c;s['bf25_pp']=(p+c)/2-a;s['atm_iv_minus_rv_pp']=a-s['rv20_pct']
        sums.append(s)
    surf=pd.DataFrame(sums);out('option_expiries',surf,['date','underlying','expiry'])
    strikes=f.groupby(['date','underlying','expiry','strike_price','call_put']).agg(contracts=('wind_code','size'),oi_observations=('oi','count'),oi=('oi',lambda x:x.sum(min_count=1)),gross_gamma_cny=('gross_gamma_cny_per_1pct',lambda x:x.sum(min_count=1)),signed_scenario_cny=('call_long_put_short_scenario_cny',lambda x:x.sum(min_count=1))).reset_index()
    strikes['gamma_concentration_rank']=strikes.groupby(['date','underlying','expiry']).gross_gamma_cny.rank(ascending=False,method='min')
    out('option_strike_oi_gamma',strikes,['date','underlying','expiry','strike_price','call_put'])
    key=['date','underlying','expiry','strike_price']
    observed=f.groupby(key).gross_gamma_cny_per_1pct.agg(['count','size']).rename(columns={'count':'gamma_available','size':'listed_contracts'})
    zones=f.groupby(key)[['gross_gamma_cny_per_1pct','call_long_put_short_scenario_cny']].sum(min_count=1).join(observed).reset_index()
    complete=zones.gamma_available.eq(zones.listed_contracts)
    zones['complete_scenario_cny']=zones.call_long_put_short_scenario_cny.where(complete)
    zones['scenario_sign']=np.select([zones.complete_scenario_cny.gt(0),zones.complete_scenario_cny.lt(0),zones.complete_scenario_cny.eq(0)],['正','负','零'],default='')
    zones['gross_rank_in_expiry']=zones.groupby(key[:3]).gross_gamma_cny_per_1pct.rank(ascending=False,method='min')
    out('gamma_scenario_by_strike',zones,key)
    return out(FILES[10],f,['date','underlying','expiry','strike_price','call_put','wind_code'])

def cross_assets(idx):
    parts=[]; names={r['wind_code']:r['sec_name'] for r in info('cross_names.json',[]) if r.get('sec_name') and '退市' not in r['sec_name']}
    from fx_history import cfets
    onshore=cfets()
    if len(onshore):parts.append(onshore)
    native=info('native_calendars.json',{})
    known={**XASSETS,'KS11.KS':('韩国KOSPI','index')}
    for r in [*source('wsd',lambda a:a[0] in names and a[1]=='close' and a[2]=='2023-10-01'),*source('edb',lambda a:a[0] in RATE_CODES and a[1]=='2023-10-01')]:
        c=r['codes'][0];f=table(r)
        if f.empty or (c not in known and c not in RATE_CODES):continue
        if c in native and r['id']!=native[c]['quote_id']:continue
        if c not in native and r['method']=='wsd' and r['args'][-1]!=BLANK:continue
        category='rate' if c in RATE_CODES else known[c][1]
        f['asset_name']=RATE_CODES[c] if c in RATE_CODES else names[c];f['asset_type']=category
        f=f[f.close.notna()].copy()
        if c=='USDCNY.FX':
            changes=f.close.ne(f.close.shift());last=f.loc[changes,'date'].iloc[-1]
            stagnant=f.date.gt(last).sum()
            if stagnant>=40:
                jsave('fx_series_review.json',dict(wind_code=c,last_observed_change=last,repeated_later_observations=int(stagnant),raw_receipt=r['id'],cfets_observations=len(onshore),rule='长期原值重复，重复区间不进入行情或相关分析。CFETS如有16:30时点，单独保留该真实代码。'))
                f=f[f.date.le(last)]
            if len(onshore) and onshore.date.min()<=START and onshore.date.max()>='2026-11-30':continue
        if c in native and native[c].get('ohlc_id'):
            validation=table(read_raw(native[c]['ohlc_id']))
            valid=validation[validation.low.gt(0)&validation.high.gt(validation.low)&validation.close.notna()].date
            f=f[f.date.isin(valid)]
        # Foreign closes and 24h quotes labeled day D cannot be known at the China day-session close D.
        next_day=c in ['SPX.GI','NDX.GI','VIX.GI','USDX.FX','GC.CMX','HG.CMX','CL.NYM','USDCNY.FX','USDCNH.FX','G0000887','G0000891','S0059749'] or c.endswith('.IB')
        f['asof_alignment']=('next_A_session' if next_day or c in ('204001.SH','204007.SH','204014.SH','131810.SZ','131801.SZ','131802.SZ') else 'same_A_session')
        if next_day and r['finished'][:10]<=END: f=f[f.date<END].copy()
        f['endpoint']=r['method'];f['calendar']=native.get(c,{}).get('calendar','EDB source dates' if c in RATE_CODES else 'Wind Shanghai calendar');parts.append(f)
    panel=concat(parts,['date','wind_code','close','asset_type','asset_name'])
    if panel.empty:return out(FILES[11],panel)
    panel=panel.sort_values(['wind_code','date','fetched_at_bjt']).drop_duplicates(['wind_code','date'],keep='last')
    g=panel.groupby('wind_code')
    for n in (1,5,20):
        panel[f'ret_{n}d_pct']=g.close.transform(lambda v:pct(v,n)).where(panel.asset_type!='rate')
        panel[f'change_{n}d_bp']=g.close.diff(n).mul(100).where(panel.asset_type=='rate')
        panel[f'relative_rate_change_{n}d_pct']=g.close.transform(lambda v:pct(v,n)).where(panel.asset_type=='rate')
    small=idx[idx.wind_code=='000852.SH'].set_index('date').ret_1d_pct;large=idx[idx.wind_code=='000300.SH'].set_index('date').ret_1d_pct
    dates=small.index.sort_values().to_numpy(); corr=[];pair=[]
    for code,f in panel.groupby('wind_code'):
        shift=f.asof_alignment.iloc[0]=='next_A_session';f=f.copy()
        ix=np.searchsorted(dates,f.date.to_numpy(),side='right' if shift else 'left');good=(ix<len(dates))&(f.date.to_numpy()>=dates[0])
        f=f[good].sort_values('date').copy();f['a_observation_date']=dates[ix[good]]
        groups=f.groupby('a_observation_date')
        z=groups.agg(date=('date','last'),first_source_date=('date','first'),source_sessions=('date','size'))
        if f.asset_type.iloc[0]=='rate':
            complete=groups.change_1d_bp.count().eq(z.source_sessions);z['move']=groups.change_1d_bp.sum(min_count=1).where(complete)
        else:
            complete=groups.ret_1d_pct.count().eq(z.source_sessions)
            multiple=(1+f.ret_1d_pct/100).groupby(f.a_observation_date).prod(min_count=1)
            z['move']=((multiple-1)*100).where(complete)
        z=z.reindex(dates);x=z.move
        z['wind_code']=code;z['a_date']=dates
        for label,ref in [('csi1000',small),('csi300',large)]:
            y=ref.reindex(dates)
            for lag in (-1,0,1,3,5):
                # Positive lag: A-share return lag sessions AFTER the information first becomes usable.
                shifted=y.shift(-lag);match=pd.concat([x,shifted],axis=1).dropna()
                pair.append(dict(wind_code=code,benchmark=label,a_return_lag=lag,overlap=len(match),correlation=match.iloc[:,0].corr(match.iloc[:,1]) if len(match)>2 else None))
            z['rolling_corr_60_'+label]=x.rolling(60,min_periods=40).corr(y).clip(-1,1)
        corr.append(z[['a_date','wind_code','date','first_source_date','source_sessions','move','rolling_corr_60_csi1000','rolling_corr_60_csi300']].reset_index(drop=True))
    aligned=concat(corr);out('cross_asset_rolling_corr',aligned,['a_date','wind_code']);out('cross_asset_lead_lag',pd.DataFrame(pair))
    risk=aligned.pivot(index='a_date',columns='wind_code',values='move')
    matrix=risk.copy();matrix['000852.SH']=small;matrix['000300.SH']=large
    out('cross_asset_pairwise_correlations',matrix.corr(min_periods=30).rename_axis('wind_code').reset_index())
    legs={k:v for k,v in [('SPX.GI',1),('NDX.GI',1),('HG.CMX',1),('VIX.GI',-1)] if k in risk}
    z=pd.DataFrame(index=risk.index)
    for k,v in legs.items():
        prev=risk[k].shift(1).rolling(60,min_periods=40)
        z[k]=v*(risk[k]-prev.mean())/prev.std().replace(0,np.nan)
    z['observed_legs']=z.notna().sum(axis=1);z['risk_appetite_equal_weight_z']=z[list(legs)].mean(axis=1).where(z.observed_legs==4)
    out('cross_asset_risk_appetite',z.reset_index())
    return out(FILES[11],panel[panel.date>=START],['date','wind_code'])

def policy():
    cols=['published_at_bjt','original_title','publisher','original_source','summary','institution_type','asset_type','restriction_start','restriction_end','explicit_end_date','official_document','authoritative_media','market_rumor','wind_news_id','request_id','fetched_at_bjt']
    articles=[]
    for r in source('wnd',lambda a:len(a)>3 and a[3].startswith('keyword=')):
        query=r['args'][3].split('=',1)[1]
        for entry in records(r):
            pick=lambda fields:next((entry[f] for f in fields if entry.get(f)),None)
            title=pick(('title','news_title','headline'));abstract=pick(('summary','abstract','news_summary','content'))
            stamp=pick(('publishdate','publishtime','news_time','releasedate','datetime','time'))
            if not title or not stamp or query not in str(title)+str(abstract or ''):continue
            identifier=pick(('news_id','newsid','id'))
            if not identifier:identifier=hashlib.sha256((str(stamp)+str(title)).encode('utf8')).hexdigest()
            articles.append(dict(published_at_bjt=stamp,original_title=title,publisher=pick(('publisher','agency')),
                original_source=pick(('source','url','origin')),summary=abstract,wind_news_id=identifier,request_id=r['id'],fetched_at_bjt=r['finished']))
    news=pd.DataFrame(articles,columns=cols).drop_duplicates('wind_news_id')
    out(FILES[12],news)
    docs=[dict(published_date='2026-10-19',title='《违规转让证券案件行政处罚实施规则》',issuer='中国证监会',official=True,asset='在限制转让期或其他法定条件下转让证券',effective_date='2026-12-01',evidence_for_rumor='未载明金融机构于12月2日解除净卖出限制',url='https://www.csrc.gov.cn/csrc/c101954/c7665433/content.shtml'),dict(published_date='2026-11-02',title='中国证监会有关部门负责人就近期稳市场稳预期相关工作答记者问',issuer='中国证监会',official=True,asset='证券基金保险公司互换便利、回购增持、主动ETF及融资融券政策',effective_date=None,evidence_for_rumor='未给出相关净卖出约束的起止日期',url='https://www.csrc.gov.cn/csrc/c100028/c7668092/content.shtml')]
    out('policy_official_context',pd.DataFrame(docs))
    public=[]
    for d in docs:
        public.append(dict(original_title=d['title'],published_at_bjt=d['published_date'],time_precision='仅日期',
            issuer=d['issuer'],original_source='中国证监会网站',url=d['url'],summary=d['asset'],institution_type='受相应规则约束的主体' if d['effective_date'] else '证券、基金、保险等参与稳市工具的机构',
            asset_type=d['asset'],separate_document_effective_date=d['effective_date'],restriction_start=None,restriction_end=None,explicit_lifting_date=False,
            official_document=True,authoritative_media=False,source_class='监管机构原文',market_rumor=False,finding=d['evidence_for_rumor']))
    public.append(dict(original_title='China moves to prop up stock market with selling curbs, buybacks — Bloomberg',
        published_at_bjt='2026-10-16T15:48:00+08:00',time_precision='刊载页时分',issuer='Bloomberg（彭博）',original_source='彭博记者引述匿名知情人，The Edge Singapore刊载',
        url='https://www.theedgesingapore.com/news/china/china-moves-prop-stock-market-selling-curbs-buybacks--bloomberg',
        summary='报道提及若干大型险企收到股票持仓报告及浮亏头寸处置方面的窗口指导，也提及部分国有资金被鼓励购买股票。',
        institution_type='若干大型险企、部分国有资金',asset_type='股票持仓及买入',reported_meeting_date='2026-10-15',restriction_start=None,restriction_end=None,
        explicit_lifting_date=False,official_document=False,authoritative_media=True,source_class='具名媒体的匿名信源报道',market_rumor=False,
        finding='支持特定机构曾受卖出相关指导的报道线索；未证实三个月的净额限制或12月2日解除。'))
    public.append(dict(original_title='监管明确 可动态调整维保比例与追保平仓安排',published_at_bjt='2026-11-25',time_precision='报纸日期',
        issuer='中国证券报',original_source='中国证券报记者引述业内消息与通知内容',url='https://epaper.cs.com.cn/zgzqb/html/2026-11/25/nw.D110000zgzqb_20261125_3-A05.htm',
        summary='报道所述要求针对券商处置两融违约的时点和节奏，涉及开盘及尾盘集中卖出。',
        institution_type='证券公司信用交易业务',asset_type='两融违约处置中的证券卖出',restriction_start=None,restriction_end=None,explicit_lifting_date=False,
        official_document=False,authoritative_media=True,source_class='媒体报道，未取得通知原件',market_rumor=False,
        finding='涉及客户信用头寸的违约处置，未给出机构自营现货、ETF净赎回或股指期货的统一净卖出约束。'))
    pdf=pd.DataFrame(public);pdf['access_channel']='公开网站交叉核验';pdf['wind_news_id']=None
    out('policy_public_evidence',pdf,['published_at_bjt'])

def build_enhanced(idx):
    option_data(idx);cross_assets(idx);policy()
    labels=[]
    for code,g in idx.groupby('wind_code'):
        p=g[['date','wind_code','close']].sort_values('date').copy()
        for h in (1,3,5,20):
            p[f'target_end_{h}d']=p.date.shift(-h);p[f'forward_return_{h}d_pct']=(p.close.shift(-h)/p.close-1)*100
        labels.append(p)
    out('index_forward_labels',concat(labels),['date','wind_code'])
