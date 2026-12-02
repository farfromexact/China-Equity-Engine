from market_build import *
from collections import Counter
import platform

TITLES=['主要指数日线','市场广度','申万行业轮动','真实期指日线','期指30分钟','期指5分钟','期现基差与跨期','中金所会员排名','ETF份额与净申赎','融资融券','指数及ETF期权','全球与跨资产','Wind政策资讯']
KEYS=[['date','wind_code'],['date','scope'],['date','level','wind_code'],['date','wind_code'],['timestamp_bjt','wind_code'],['timestamp_bjt','wind_code'],['date','wind_code'],['date','wind_code','board','ranks'],['date','wind_code'],['date','scope'],['date','wind_code'],['date','wind_code'],['wind_news_id']]
RAW_FIELDS=set('open high low close pre_close volume amt pct_chg turn swing settle pre_settle oi amount position ranks member_name long_position long_position_increase long_potion_rate short_position short_position_increase short_position_rate net_long_position net_long_position_increase net_short_position net_short_position_increase net_position_rate vol vol_increase vol_rate unit_total nav nav_adj netasset_total fund_splitratio us_code us_name option_var option_code option_name exe_type strike_price month call_put first_tradedate last_tradedate expiredate settle_method multiplier us_impliedvol delta gamma vega theta bid1 ask1'.split())
STANDARD={'date':('日期','Wind日频Times、WSET日期列，或WSS的tradeDate参数。WSS.Times为请求时间。'),'wind_code':('Wind证券代码','Wind返回的代码。跨资产EDB行使用指标ID。'),'request_id':('回执键','process/raw/<request_id>.json.gz'),'fetched_at_bjt':('北京时间','相应Wind请求结束时刻，带+08:00。'),'tenor':('档位','按每个交易日的真实交割日排序。'),'maturity_slot':('序位','每品种当日按到期日升序。'),'dte_calendar':('自然日','交割日期减交易日期。'),'annualized_basis_pct':('%/年','100×(期货收盘/同日现货收盘−1)×365/剩余自然日。到期当天留空。'),'basis_points':('指数点','同日真实合约收盘价减现金指数收盘价。此处points为指数点。'),'basis_pct':('%','基差点数/现金指数收盘×100。'),'price_oi_quadrant':('分类','本合约收盘对前收盘的方向与总持仓日差组合，平仓方向和最终投资者均无法从总OI识别。'),'estimated_aum_cny':('人民币元','份额×未复权单位净值。'),'estimated_net_creation_cny':('人民币元','相邻交易日实际份额差×当天单位净值。折算、净值跳变或截止日源日期不明时留空。'),'share_change_units':('基金份','相邻交易日原始基金份额之差。'),'netasset_total':('人民币元','Wind基金净资产原始披露值，可多日重复，属于公告口径。每日估算规模见estimated_aum_cny。'),'unit_total':('基金份','Wind原始基金总份额。已与交易所/管理人同日披露核验。'),'nav':('元/份','Wind未复权单位净值。'),'nav_adj':('元/份','Wind复权单位净值，仅用于识别净值断点。'),'fund_splitratio':('原始比例','Wind基金份额折算比例，无值保留为空。'),'gross_gamma_cny_per_1pct':('人民币元/标的变动1%','abs(Gamma)×OI×乘数×标的价格²×0.01，按单边OI计。'),'call_long_put_short_scenario_cny':('人民币元/标的变动1%','纯情景：认购取正、认沽取负，未观测做市商净头寸。'),'gross_gamma_observed_cny':('人民币元/标的变动1%','有效合约的无符号Gamma敞口之和。'),'us_impliedvol':('年化小数','Wind原始隐含波动率，0.25对应25%。'),'iv_pct':('%/年','有效Wind隐含波动率×100。'),'delta':('Wind原生Delta','供应商报告值，未重估。'),'gamma':('每单位标的价格的Delta变化','供应商报告值。'),'vega':('Wind原生Vega','保留供应商数值，未单独验证标度。'),'theta':('Wind原生Theta','保留供应商数值，未单独验证时间单位。'),'multiplier':('ETF份/张或元/指数点','取自每张期权的Wind当日目录，调整合约沿用目录中的当日乘数。'),'settle_method':('类别','Wind交割方式。'),'asof_alignment':('类别','领先滞后分析中的保守可用交易日。'),'close_change':('指数点','本合约当天收盘减Wind前收盘。'),'mrg_short_vol':('股','融券卖出量。'),'mrg_short_vol_repay':('股','融券偿还量。'),'limit_status_count':('只','有有效涨跌停状态且成交的股票数。'),'breadth_minus_index_pp':('百分点','个股收益中位数减对应基准当日收益。'),'index_up_majority_down':('0/1','基准上涨，同时超过半数有有效收益的交易股票下跌。'),'universe_basis':('范围','当日Wind成分、历史名单并集与上市期重建，或当日市值分组。'),'calendar':('日历','该序列实际使用的Wind日历，原始Times见回执。')}
def definition(file,col):
    ix=FILES.index(file) if file in FILES else -1
    unit,desc=STANDARD.get(col,('',''))
    if not unit:
        if col.startswith(('mrg_','margin_sale')) and not col.endswith('observed'):unit='股' if 'vol' in col else '人民币元'
        elif col in ('open','high','low','close','settle','pre_settle','pre_close','spot_close','strike_price','bid1','ask1'):
            unit=('按wind_code的asset_type/代码计价，详见cross_asset_units.csv' if ix==11 else '元/份' if ix==8 else '指数点或元/ETF份' if ix==10 else '指数点')
        elif col in ('amt','amount') or 'turnover_cny' in col or col.endswith('_cny') or col in ('financing_buy_minus_repay',):unit='人民币元'
        elif col in ('volume','vol','oi','position','vol_increase','oi_change','volume_change') or ('position' in col and 'rate' not in col) or col.startswith('member_net_'):unit='份' if ix==8 else '股' if ix==0 else '张/手'
        elif col.endswith('_pp'):unit='百分点'
        elif col.endswith('_bp'):unit='基点'
        elif col.endswith('_pct') or col in ('pct_chg','turn','swing') or col.endswith('_rate'):unit='%'
        elif col.startswith(('ma_','ema_','atr_','spread_vs_')):unit='指数点'
        elif col=='unit_total':unit='份'
        elif col.endswith('date') or col.endswith('tradedate') or col=='published_at_bjt':unit='日期/北京时间'
        elif 'timestamp' in col or col.endswith('_bjt'):unit='北京时间'
        elif 'request_id' in col:unit='回执键'
        elif col=='expiredate':unit='Wind目录的剩余天数'
        elif 'count' in col or 'eligible' in col or 'members' in col or col.endswith(('_observed','_expected')):unit='数量'
        elif 'rank' in col or col in ('level','ranks','top5_days_last5'):unit='名次/层级/天数'
        elif 'corr' in col:unit='Pearson系数'
        elif col in ('above_ma','complete_membership','entered_top5','balance_increase_on_index_decline','official_document','authoritative_media','market_rumor'):unit='布尔或0/1'
        elif col=='month' or col=='delivery_month':unit='YYYYMM'
        elif col in ('estimated_size_for_selection',):unit='人民币元'
        else:unit='标识/文本'
    if not desc:
        if col.startswith('excess_'):desc='同期限收益率减去对应基准收益率。'
        elif col.startswith('ret_'):desc='按该标的有效市场交易日计算的收盘价收益，百分数。'
        elif col.startswith('ema_'):desc='指定跨度的指数加权均线，adjust=False，使用预热样本。'
        elif col.startswith('ma_'):desc='指定窗口收盘价算术平均。'
        elif col.startswith('atr_'):desc='最高低差与相对前收盘的绝对缺口之最大值，14日简单均值。'
        elif col.startswith('rv') or 'volatility' in col:desc='日对数收益样本标准差×√252×100。'
        elif col.startswith('max_drawdown'):desc='窗口内部按时间先峰后谷的最深回撤，负百分数。'
        elif col.startswith('spread_vs_'):desc='本行合约收盘减同品种同日指定档位合约收盘。'
        elif col.startswith('flow_') and col.endswith('cny'):desc='完整窗口内估算净申赎之和，缺任何日期时留空。'
        elif col in RAW_FIELDS:desc='Wind原始返回列；字段名、代码、请求和提取时刻见本行回执。'
        elif col.endswith('_observed') or 'eligible' in col:desc='该指标的有效输入数，作为覆盖分母。'
        elif col.startswith(('new_high','new_low')):desc='连续20或60个有价市场交易日的复权日内高/低点触及窗口极值，含当日。'
        elif col.startswith('above_ma'):desc='复权收盘高于指定均线的股票数除以该均线有效股票数。'
        elif 'financing_' in col:desc='按指定期间比较融资余额，集中度用有值融资余额合计作分母。'
        else:desc='身份、质量或派生列。算法和关联字段见同包process下相应构建模块。'
    source_field=col if col in RAW_FIELDS else ''
    aliases={'delivery_date':'last_delivery_month','listed_date':'contract_issue_date','delivery_month':'delivery_month','last_trade_date':'last_trade_date','expiry':'last_tradedate','spot_close':'close','underlying':'us_code','directory_request_id':'','spot_code':'','industry_name':'sec_name','name':'sec_name','asset_name':'sec_name / EDB series identity','date':'Times / WSET.date / WSS.tradeDate','wind_code':'Codes / wind_code / option_code','book_timestamp_bjt':'WST.Times'}
    if col in aliases:source_field=aliases[col]
    if col.startswith(('mrg_','margin_sale')) and not col.endswith('_observed'):source_field=col
    kind='实际/元数据' if source_field else '计算'
    if 'estimated_' in col or col.startswith('flow_') and col.endswith('cny'):kind='估算'
    if 'scenario' in col or 'risk_appetite' in col:kind='模型情景'
    if col in ('delta','gamma','vega','theta','us_impliedvol'):kind='Wind模型原值'
    if 'request_id' in col or col.endswith('_bjt') or ('flag' in col) or col in ('scope','universe_basis','greeks_source','contract_type','board','endpoint','asset_type','calendar'):kind='过程/标识'
    if ix==9 and source_field.startswith(('mrg_','margin_sale')):kind='供应商字段按样本求和或Wind直接返回，以source区分'
    return source_field,unit,kind,desc

_DEFINITIONS={
 'unit_total':('基金份','Wind公布的ETF份额序列。159915已与基金季报明确披露的场内份额逐份核对；510300已与上交所份额核对。'),
 'estimated_aum_cny':('人民币元','Wind份额×未复权单位净值，估算该份额口径对应的规模。'),
 'expiredate':('自然日','Wind当日目录返回剩余日数；到期日期取last_tradedate。'),
 'both_top20':('布尔','同一日、同一合约、同一会员同时进入多空两榜。'),
 'matched_member_net_oi':('手','同名会员在两榜上明确披露的多头手数减空头手数；单边可见时留空。'),
 'matched_member_net_change':('手','同时上两榜的同名席位，多头日增减减去空头日增减。'),
 'ranked_long_oi':('手','同一会员在多头榜报告的多头持仓。'),'ranked_short_oi':('手','同一会员在空头榜报告的空头持仓。'),
 'ranked_long_change':('手','多头榜中该会员报告的日持仓增减。'),'ranked_short_change':('手','空头榜中该会员报告的日持仓增减。'),
 'directory_source_date':('交易日','实际取得的合约目录日期。早期期权目录重建时可晚于行情交易日。'),
 'directory_basis':('类别','当日Wind目录，或通过临近Wind目录中挂牌期筛选并用WSD当日执行价验证。'),
 'field_receipts':('JSON，回执键','WSD分字段历史查询的字段至回执映射。WSS截面使用单一request_id。'),
 'up_amount_pct':('%','上涨股票成交额除以成交且有有效收益的股票成交额。'),
 'down_amount_pct':('%','下跌股票成交额除以成交且有有效收益的股票成交额。'),
 'up_pct':('%','上涨只数除以有成交且能判断涨跌的只数。'),
 'net_advances_pct':('%','上涨只数减下跌只数，再除以能判断涨跌的只数。'),
 'market_turnover_share_pct':('%','Wind行业指数成交额除以当日全A可用股票成交额。'),
 'up_count_amount_corr_20d':('Pearson系数','连续20个A股交易日的上涨股票数与总体成交额相关系数。'),
 'top5_days_last5':('交易日','过去五日处于同级行业涨幅排名前五的天数。'),
 'entered_top5':('布尔','当前日进入同层级涨幅前五且上一日排名在前五之外。'),
 'pcr_volume':('倍','完整样本中的认沽成交量除以认购成交量。'),
 'pcr_oi':('倍','完整样本中的认沽持仓量除以认购持仓量。'),
 'rr25_call_minus_put_pp':('波动率百分点','25绝对Delta认购IV减认沽IV，以实际观测最接近且误差不超过0.05的合约计算。'),
 'bf25_pp':('波动率百分点','25 Delta认购和认沽IV的均值减ATM IV。'),
 'atm_iv_pct':('%/年','距现货最近、标准乘数、认购及认沽均具有效IV和正成交量的执行价，取两侧IV平均。'),
 'put_minus_call_skew_pp':('波动率百分点','实际25 Delta认沽IV减认购IV。'),
 'top20_net_member_change':('手','两边各自独立的前20名当日持仓增减合计之差。'),
 'top20_list_net_change':('手','同一合约两榜前20名合计净额的相邻交易日变动，含席位进出榜影响。'),
 'risk_appetite_equal_weight_z':('标准分','标普、纳指、铜及反向VIX的标准分等权平均，各腿使用此前60个A股交易日并要求至少40个有效观测。'),
 'mrg_long_bal':('人民币元','融资余额。'),'mrg_short_bal':('人民币元','融券余额。'),
 'mrg_long_amt':('人民币元','融资买入额。'),'mrg_long_repay':('人民币元','融资偿还额。'),
 'margin_saletradingamount':('人民币元','Wind融券卖出金额。'),'margin_salerepayamount':('人民币元','Wind融券偿还金额。'),
 'sector_reference':('来源','代码目录用于定位Wind标的；行情来源见回执。'),
 'return_codes_requested':('只','该组当日已收到涨跌幅请求回执的代码数，含供应商返回的空值。'),
 'amount_codes_requested':('只','该组当日已收到成交额请求回执的代码数，含供应商返回的空值。')}
_DERIVED_FIELDS={
 'basis_points':'close (期货), close (现货)','basis_pct':'close (期货/现货)','annualized_basis_pct':'close (期货/现货), last_delivery_month',
 'price_oi_quadrant':'close, pre_close, oi','volume_oi_change_corr_20d':'volume, oi','close_change':'close, pre_close','oi_change':'oi','volume_change':'volume',
 'estimated_aum_cny':'unit_total, nav','estimated_net_creation_cny':'unit_total, nav, nav_adj, fund_splitratio','share_change_units':'unit_total',
 'iv_pct':'us_impliedvol','iv_minus_rv_pp':'us_impliedvol, close (标的)','gross_gamma_cny_per_1pct':'gamma, oi, multiplier, close (标的)',
 'call_long_put_short_scenario_cny':'gamma, oi, multiplier, close (标的), call_put','matched_member_net_oi':'long_position, short_position','matched_member_net_change':'long_position_increase, short_position_increase',
 'both_top20':'ranks, member_name','atm_iv_pct':'us_impliedvol, strike_price, call_put, volume, close','pcr_volume':'volume, call_put','pcr_oi':'oi, call_put'}

def detailed(file,col):
    sc,unit,kind,desc=definition(file,col)
    if col in _DEFINITIONS:unit,desc=_DEFINITIONS[col]
    if col.endswith(('_observed','_queried')) and file==FILES[9]:
        sc=col.rsplit('_',1)[0];unit='只';kind='覆盖计数'
        desc='有有效返回值的股票数量。' if col.endswith('_observed') else '本组该字段实际收到Wind回执的股票数；未发出完整分组请求时汇总金额留空。'
    if file==FILES[5] or file==FILES[4]:
        if col=='amount':sc='WSI amt → returned amount'
        if col=='position':sc='WSI oi → returned position'
    if col=='volume' and file==FILES[0]:desc='指数成分成交股数，Wind原始volume。'
    if col.startswith('relative_rate_change_'):
        sc='close (利率)';unit='%';kind='计算';desc='收益率或回购利率水平的相对百分比变化；债券价格回报需要独立的债券价格或指数。'
    if col.startswith('above_ma'):
        sc='close, adjfactor / pct_chg, amt';desc='连续成交窗口优先使用复权收盘，缺少直接价格时用各日实际涨跌幅连乘的相对收盘水平与同窗口均值比较。'
    if col.startswith('closing_'):
        sc='close, adjfactor / pct_chg, amt';unit='只';desc='按连续有效收盘水平判断20/60日收盘新高或新低，含当日。优先复权收盘，其次用连续有效日收益连乘；eligible是有效股票数。'
    if col.startswith('bracketed_'):
        sc='indexcode_sw, pct_chg, amt';kind='估算';unit='人民币元' if col.endswith('_cny') else '只'
        desc='使用实测归属并补入前后两次已取得的Wind分类均相同的股票。两端归类不同或任一端不明则排除。实际涨跌来自当日，行业归类为回溯估计。'
    if col in ('classification_left_date','classification_right_date'):
        sc='WSS tradeDate';kind='计算口径';unit='交易日';desc='行业归属回溯估计所用的真实Wind分类截面日期。'
    if col in ('margin_combined_edb_raw','margin_combined_cny','wind_edb_code'):
        sc='EDB M0075992 (CLOSE)';unit='亿元' if col.endswith('_raw') else '人民币元' if col.endswith('_cny') else 'EDB代码'
        kind='供应商原值' if not col.endswith('_cny') else '单位换算';desc='Wind市场融资融券余额合计，原始及换算列均保留。'
    if col in ('open','high','low','close','settle','pre_settle','pre_close') and file in (FILES[3],FILES[4],FILES[5],FILES[6]):unit='指数点'
    if col=='name' and file==FILES[0]:sc='用户给定的代码与指数名称映射'
    if not sc:
        if col in _DERIVED_FIELDS:sc=_DERIVED_FIELDS[col]
        elif col.startswith(('ret_','ma_','ema_','rv','max_drawdown','forward_return','excess_','change_')):sc='close'
        elif col.startswith(('top5_financ','top10_financ','top20_financ','net_financing_')):sc='mrg_long_bal'
        elif col.startswith(('new_high','new_low','above_ma','ma20_','ma60_')):sc='close, high, low, adjfactor, amt'
        elif col.startswith('flow_') and col.endswith('cny'):sc='unit_total, nav, nav_adj, fund_splitratio'
        elif col.startswith(('up_','down_','flat_','median_','return_count','net_advances','index_up_')):sc='pct_chg, amt (股票), close (基准)'
        elif col.startswith(('limit_up','limit_down','limit_status')):sc='maxupordown, amt'
        elif col.startswith('spread_vs_'):sc='close (两档真实期货)'
        elif col.startswith('ranked_'):sc=('long' if 'long' in col else 'short')+('_position_increase' if 'change' in col else '_position')
    return sc,unit,kind,desc

def digest(p):
    with p.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()
def jsdefault(x):
    if isinstance(x,(np.integer,np.floating,np.bool_)):return x.item()
    return str(x)
def finish():
    from validation_extra import audit_observations,artifact_inventory,stock_dictionary,style_and_funding
    audit_observations()
    style_and_funding()
    now_bjt=now(); fields=[];tables=[];nulls=[];checks=[]
    for ix,name in enumerate(FILES):
        path=ROOT/(name+'.csv');f=pd.read_csv(path,low_memory=False);d='date' if 'date' in f else 'published_at_bjt'
        keys=KEYS[ix]
        stats=dict(file=path.name,title=TITLES[ix],rows=len(f),fields=len(f.columns),start=f[d].min() if len(f) else None,end=f[d].max() if len(f) else None,days=f[d].nunique(),key=keys,duplicate_keys=int(f.duplicated(keys).sum()),sha256=digest(path),bytes=path.stat().st_size)
        for col in ['wind_code','scope','product','underlying']:
            if col in f:stats[col+'_count']=f[col].nunique()
        stats['extra_checks']=CHECKS.get(name,{})
        source_clock=next((c for c in ['fetched_at_bjt','latest_fetch_bjt','directory_fetched_at_bjt'] if c in f),None)
        prices=[c for c in ('open','high','low','close','settle') if c in f]
        def check(label,count,n):checks.append(dict(file=name,check=label,violations_or_missing=int(count),examined=int(n)))
        check('duplicate_primary_key',stats['duplicate_keys'],len(f));check('after_requested_end',f[d].gt('2026-12-02' if ix==12 else END).sum(),len(f))
        if prices:
            for c in prices:check('nonpositive_'+c,num(f[c]).le(0).sum(),f[c].count())
        if {'open','high','low','close'}<=set(f):
            a=f[['open','high','low','close']].dropna()
            check('OHLC_envelope',(a.low.gt(a[['open','close']].min(axis=1))|a.high.lt(a[['open','close']].max(axis=1))|a.high.lt(a.low)).sum(),len(a))
        if ix in (3,4,5,6,7):check('not_real_future',(~f.wind_code.str.fullmatch(r'(IF|IH|IC|IM)\d{4}\.CFE',na=False)).sum(),len(f))
        if ix==3:check('outside_listing_or_delivery',((f.date<f.listed_date)|(f.date>f.last_trade_date)|(f.dte_calendar<0)).sum(),len(f))
        if ix in (4,5):
            times=f.timestamp_bjt.str[11:19]
            check('minute_outside_day_session',(~(times.between('09:30:01','11:30:00')|times.between('13:00:01','15:00:00'))).sum(),len(f))
        if ix==6:check('basis_reconciliation',(f.basis_points-(f.close-f.spot_close)).abs().gt(1e-6).sum(),f.basis_points.count())
        if ix==7:check('rank_outside_top20',(~f.ranks.between(1,20)).sum(),len(f))
        if ix==10:
            check('option_outside_life',((f.date<f.first_tradedate.str[:10])|(f.date>f.expiry)).sum(),len(f))
            check('crossed_valid_book',(f.bid1>f.ask1).sum(),f[['bid1','ask1']].dropna().shape[0])
        if ix==1:check('breadth_count_reconciliation',((f.up_count+f.down_count+f.flat_count)!=f.return_count).sum(),len(f))
        if ix==8:
            delta=(f.share_change_units*f.nav-f.estimated_net_creation_cny).abs()
            check('flow_reconciliation_tolerance_1_CNY',delta.gt(1).sum(),delta.count())
        for c in set(f)&{'volume','amt','amount','position','oi','unit_total','mrg_long_bal','mrg_short_bal'}:
            check('negative_'+c,num(f[c]).lt(0).sum(),f[c].count())
        if source_clock and f[source_clock].notna().any():
            first=f[source_clock].dropna().min();last=f[source_clock].dropna().max()
        else:first=last=None
        for col in f.columns:
            non=f[col].notna();sc,u,k,desc=detailed(name,col)
            dtlast=f.loc[non,d].max() if non.any() else None
            fields.append(dict(table=name,column=col,wind_field_or_axis=sc,wind_code_reference='wind_code / underlying / 表内scope或逐日成分与回执',unit=u,value_type=k,definition=desc,first_extraction_bjt=first,last_extraction_bjt=last,actual_request_time_reference='request_id / directory_request_id / process/api_calls.jsonl及原始股票分区',non_null=int(non.sum()),null=int((~non).sum()),last_nonnull_source_axis_date=dtlast))
            nulls.append(dict(table=name,field=col,missing=int((~non).sum()),total=len(f),last_nonnull_date=dtlast))
        tables.append(stats)
    pd.DataFrame(fields).to_csv(ROOT/'data_dictionary.csv',index=False,encoding='utf-8-sig');out('field_coverage',pd.DataFrame(nulls));out('quality_checks',pd.DataFrame(checks))
    diary=[json.loads(line) for line in (PROC/'api_calls.jsonl').read_text(encoding='utf8').splitlines()]
    failures=[x for x in diary if x['error']];counts=Counter((x['method'],x['error']) for x in failures)
    attempts=[x for x in diary if x['method']!='start'];errors=[dict(endpoint=k[0],error=k[1],count=v) for k,v in sorted(counts.items(),key=str)]
    jsave('failed_requests.json',[{k:v for k,v in x.items() if k in ('id','method','error','message','attempt','finished')} for x in failures])
    scope=info('etf_selection.json',{});univ=info('equity_universe.json',{})
    manifest=dict(cutoff=END,timezone='Asia/Shanghai (UTC+08:00)',build_time_bjt=now_bjt,first_api_call=diary[0]['started'],last_api_call=diary[-1]['finished'],requested_date_ranges=dict(daily=[START,END],intraday_30m=['2026-10-01',END],intraday_5m=[calendar(API(True))[-20],END],options=[OPSTART,END],policy=['2026-08-01','2026-12-02']),wind_endpoint='local official WindPy',python=platform.python_version(),tables=tables,checks=CHECKS,api=dict(attempts=len(attempts),success=sum(not x['error'] for x in attempts),failed=len(failures),retries=sum(x.get('attempt',1)>1 for x in attempts),errors=errors,log='process/api_calls.jsonl',raw='process/raw/<request_id>.json.gz'),etf=dict(candidate_count=scope.get('candidate_count'),matched=len(scope.get('matched',[])),selected=len(scope.get('selected',[]))),equity=dict(historical_catalogs=univ.get('snapshots'),union_count=univ.get('union_count')),policy=info('policy_search.json',{}),analysis_files={p.name:{'sha256':digest(p),'bytes':p.stat().st_size} for p in AN.glob('*.csv')})
    manifest['future_manual_data_go']={'owner':'farfromexact/China-Equity-Engine','status':'independent_manual_entry','entry':'../data.py go','path':'process/data_go_handoff.md','sha256':digest(PROC/'data_go_handoff.md')}
    manifest['onshore_fx_review']=info('fx_series_review.json',{})
    (ROOT/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2,default=jsdefault),encoding='utf8')
    from pack_report import write_report
    write_report(manifest,pd.DataFrame(checks))
    for path in sorted(AN.glob('*.csv')):
        if path.stem in ('field_coverage','quality_checks'):continue
        f=pd.read_csv(path,low_memory=False)
        for col in f:
            sc,u,k,desc=detailed(path.stem,col)
            non=f[col].notna();date=next((c for c in ('date','a_date','published_date') if c in f),None)
            fields.append(dict(table='analysis/'+path.stem,column=col,wind_field_or_axis=sc,wind_code_reference='该表代码、标的或分组及其来源明细',unit=u,value_type=k,definition=desc,first_extraction_bjt=manifest['first_api_call'],last_extraction_bjt=manifest['last_api_call'],actual_request_time_reference='此处为原始请求的全包时间区间；详见对应明细的回执',non_null=int(non.sum()),null=int((~non).sum()),last_nonnull_source_axis_date=f.loc[non,date].max() if date and non.any() else None))
    fields.extend(stock_dictionary(manifest['first_api_call'],manifest['last_api_call']))
    pd.DataFrame(fields).to_csv(ROOT/'data_dictionary.csv',index=False,encoding='utf-8-sig')
    artifact_inventory(manifest)
    (ROOT/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2,default=jsdefault),encoding='utf8')
