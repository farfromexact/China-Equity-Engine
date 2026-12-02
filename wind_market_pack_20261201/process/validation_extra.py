from market_build import *

def audit_observations():
    audit=[]
    def comparison(asset,day,code,field,bulk,raw,lookup,key):
        reference=lookup.get(field)
        if pd.isna(bulk) or pd.isna(reference):status='至少一端缺值'
        elif np.isclose(float(bulk),float(reference),rtol=1e-8,atol=1e-8):status='一致'
        else:status='数值有差异'
        audit.append(dict(asset=asset,date=day,wind_code=code,field=field,bulk_value=bulk,independent_wsd_value=reference,
            result=status,bulk_request_id=key,independent_wsd_request_id=raw['id'],extracted_at_bjt=raw['finished']))
    options=pd.read_csv(ROOT/(FILES[10]+'.csv'),usecols=['wind_code','date','close','volume','oi','request_id']).set_index(['date','wind_code'])
    for item in info('option_wsd_date_checks.json',[]):
        raw=read_raw(item['id']);v=table(raw);key=item['date'],item['wind_code']
        if v.empty or key not in options.index or v.iloc[0]['date']!=key[0]:continue
        row=options.loc[key]
        for field in ('close','oi','volume'):
            comparison('期权日行情',*key,field,row[field],raw,v.iloc[0],row['request_id'])
    for raw in source('wsd',lambda a:a[0] in ('600000.SH','000001.SZ') and a[1]=='close,pct_chg,amt,mrg_long_bal'):
        ref=table(raw)
        if len(ref)!=1:continue
        day=ref.date.iloc[0];code=raw['codes'][0]
        candidates=[PROC/folder/(day+'.parquet') for folder in ('equity_days','history_equity_days')]
        path=next((p for p in candidates if p.exists()),None)
        if path is None:continue
        frame=pd.read_parquet(path).set_index('wind_code')
        if code not in frame.index:continue
        row=frame.loc[code]
        for field in ('close','pct_chg','amt','mrg_long_bal'):
            comparison('股票日行情与两融',day,code,field,row.get(field),raw,ref.iloc[0],row.get(field+'_request_id',row.get('request_id')))
    out('independent_wsd_date_checks',pd.DataFrame(audit),['asset','date','wind_code','field'])
    units=[]
    for k in (3,4,5):
        f=pd.read_csv(ROOT/(FILES[k]+'.csv'));amount='amt' if 'amt' in f else 'amount'
        for prod,g in f.groupby('product'):
            mult=300 if prod in ('IF','IH') else 200
            v=g[g.volume.gt(0)&g[amount].gt(0)&g.low.gt(0)&g.high.gt(0)]
            vwap=v[amount]/(mult*v.volume)
            units.append(dict(table=FILES[k],product=prod,amount_field=amount,volume_field='volume',amount_unit='人民币元',volume_unit='手',multiplier=mult,observed=len(v),
                implied_vwap_in_low_high=int((vwap.ge(v.low-.011)&vwap.le(v.high+.011)).sum()),implied_vwap_to_close_median=(vwap/v.close).median()))
    f=pd.read_csv(ROOT/(FILES[8]+'.csv'));s=f[f.amt.gt(0)&f.volume.gt(0)&f.close.gt(0)]
    units.append(dict(table=FILES[8],product='ETF',amount_field='amt',volume_field='volume',amount_unit='人民币元',volume_unit='份',multiplier=1,observed=len(s),implied_vwap_to_close_median=(s.amt/s.volume/s.close).median()))
    out('volume_amount_unit_checks',pd.DataFrame(units))
    cross=pd.read_csv(ROOT/(FILES[11]+'.csv')).set_index(['date','wind_code'])
    treasury_url='https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?field_tdr_date_value=2024&type=daily_treasury_yield_curve'
    rates=[]
    for day,code,term,value in [('2024-01-02','G0000887',2,4.33),('2024-01-02','G0000891',10,3.95),('2024-01-08','G0000887',2,4.36),('2024-01-08','G0000891',10,4.01)]:
        obs=cross.loc[(day,code)]
        rates.append(dict(date=day,wind_code=code,years=term,wind_pct=obs.close,us_treasury_pct=value,match=bool(np.isclose(obs.close,value)),wind_request_id=obs.request_id,reference=treasury_url))
    out('us_treasury_series_checks',pd.DataFrame(rates))
    opt=pd.read_csv(ROOT/(FILES[10]+'.csv'),usecols=['date','wind_code','underlying','expiry','us_impliedvol','close','volume','oi','delta','request_id'])
    extreme=opt[opt.us_impliedvol.gt(3)].copy()
    extreme['review_reason']='Wind原始年化IV超过300%，价格和成交量留作核对'
    out('option_high_iv_for_review',extreme,['date','underlying','wind_code'])

def style_and_funding():
    daily=pd.read_csv(ROOT/(FILES[0]+'.csv'));wide=daily[daily.wind_code.isin(['000300.SH','000852.SH'])]
    records_=pd.DataFrame(index=sorted(wide.date.unique()))
    for n in [1,5,20]:
        col=f'ret_{n}d_pct';w=wide.pivot(index='date',columns='wind_code',values=col)
        records_[f'small_minus_large_{n}d_pp']=w['000852.SH']-w['000300.SH']
    signal=records_.small_minus_large_5d_pp;prior=signal.shift()
    records_['relative_leader_change_5d']=np.select([(signal>0)&(prior<=0),(signal<0)&(prior>=0)],['中证1000转为领先','沪深300转为领先'],default='')
    b=pd.read_csv(ROOT/(FILES[1]+'.csv'));all_a=b[b.scope.eq('ALL_A')].set_index('date')
    for col in ('cap_large_minus_small_up_share_pp','csi300_minus1000_up_share_pp'):
        if col in all_a:records_[col]=all_a[col]
    records_.index.name='date';out('style_relative_performance',records_.reset_index())
    study=records_[records_.index>='2026-11-20'].copy()
    for code in ('000300.SH','000852.SH'):
        g=wide[wide.wind_code.eq(code)].set_index('date');study[code+'_return_pct']=g.ret_1d_pct
    study['all_a_advancers']=all_a.up_count;study['all_a_decliners']=all_a.down_count
    margin=pd.read_csv(ROOT/(FILES[9]+'.csv'));fund=margin[margin.scope.eq('ALL_A')].set_index('date')
    for field in ('mrg_long_bal','net_financing_1d_cny','net_financing_5d_cny','net_financing_20d_cny'):
        if field in fund:study[field]=fund[field]
    etf=pd.read_csv(AN/'etf_index_flows.csv')
    for c in sorted(etf.index_code.unique()):
        g=etf[etf.index_code.eq(c)].set_index('date')
        study[c+'_estimated_etf_flow_cny']=g.estimated_net_creation_cny
        study[c+'_usable_etfs']=g.usable_etfs
    out('november_breadth_and_funding',study.reset_index())

def stock_dictionary(first_time,last_time):
    import pyarrow.parquet as pq
    items=[]
    for folder in ('equity_days','history_equity_days'):
        stats={};nrows=0
        for p in sorted((PROC/folder).glob('*.parquet')):
            meta=pq.ParquetFile(p).metadata;nrows+=meta.num_rows
            for g in range(meta.num_row_groups):
                group=meta.row_group(g)
                for n in range(group.num_columns):
                    col=group.column(n);name=col.path_in_schema;acc=stats.setdefault(name,[0,None,False])
                    if not col.statistics or not col.statistics.has_null_count:
                        if group.num_rows:acc[2]=True
                        continue
                    count=group.num_rows-col.statistics.null_count;acc[0]+=count
                    if count:acc[1]=p.stem
        fixed={'wind_code':('Codes','Wind代码'),'date':('Times / WSS tradeDate','交易日'),'pct_chg':('pct_chg','%'),'amt':('amt','人民币元'),
            'trade_status':('trade_status','供应商状态'),'mkt_cap_ard':('mkt_cap_ard','人民币元'),'adjfactor':('adjfactor','累计复权因子'),
            'maxupordown':('maxupordown','涨停=1、跌停=-1、其他=0'),'indexcode_sw':('indexcode_sw','申万分类代码'),
            'sw_l1':('indexcode_sw (industryType=1)','申万一级代码'),'sw_l2':('indexcode_sw (industryType=2)','申万二级代码'),
            'close':('close','元/股'),'high':('high','元/股'),'low':('low','元/股')}
        for field,(count,last,unknown) in stats.items():
            source,unit=fixed.get(field,(field,'人民币元' if field.startswith(('mrg_','margin_sale')) and 'vol' not in field else '股' if 'vol' in field else '标识/文本'))
            if field.startswith('in_'):source='WSET sectorconstituent';unit='布尔，当日名单未知留空'
            if field.endswith('request_id'):source='本包回执';unit='回执键'
            if field=='fetched_at_bjt':source='本包请求结束时刻';unit='北京时间'
            items.append(dict(table='process/'+folder+'/*.parquet',column=field,wind_field_or_axis=source,wind_code_reference='wind_code',unit=unit,value_type='股票原始字段或请求身份',definition='WSS逐日截面或WSD按历史日期提取。各字段可通过所属分区和回执识别，目录范围见universe_basis。',first_extraction_bjt=first_time,last_extraction_bjt=last_time,actual_request_time_reference='fetched_at_bjt、字段_request_id、process/raw 和 process/api_calls.jsonl',non_null=None if unknown else count,null=None if unknown else nrows-count,last_nonnull_source_axis_date=last))
    return items

def artifact_inventory(m):
    from pack_quality import digest
    files=[p for p in [ROOT/'quality_report.md',ROOT/'data_dictionary.csv',ROOT/'fetch_wind_market_pack.py',*PROC.glob('*.py'),*PROC.glob('*.mjs')] if p.is_file()]
    m['support_files']={p.relative_to(ROOT).as_posix():{'bytes':p.stat().st_size,'sha256':digest(p)} for p in files}
    m['analysis_files']={p.name:{'sha256':digest(p),'bytes':p.stat().st_size} for p in sorted(AN.glob('*.csv'))}
    m['data_partitions']={}
    for folder in ['raw','equity_days','history_equity_days','stock_history_grids','early_options']:
        loc=PROC/folder
        if loc.exists():
            collection=list(loc.glob('*.json.gz' if folder=='raw' else '*.parquet'))
            m['data_partitions'][folder]=dict(count=len(collection),bytes=sum(p.stat().st_size for p in collection))
    archive=PROC/'raw_and_partition_hashes.csv.gz'
    with gzip.open(archive,'wt',encoding='utf-8',newline='') as stream:
        writer=csv.writer(stream);writer.writerow(['relative_path','bytes','sha256'])
        for folder in m['data_partitions']:
            loc=PROC/folder
            for p in sorted(loc.glob('*.json.gz' if folder=='raw' else '*.parquet')):
                writer.writerow([p.relative_to(ROOT).as_posix(),p.stat().st_size,digest(p)])
    m['raw_inventory']=dict(file=archive.relative_to(ROOT).as_posix(),sha256=digest(archive))
    return m
