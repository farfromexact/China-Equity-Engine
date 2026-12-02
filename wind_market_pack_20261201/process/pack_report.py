from market_build import *

def fmt(x):return '缺值' if pd.isna(x) else f'{x:,.2f}'
def write_report(m,checks):
    t=m['tables'];load=lambda i:pd.read_csv(ROOT/(FILES[i]+'.csv'),low_memory=False)
    idx=load(0);breadth=load(1);sector=load(2);ff=load(3);member=load(7);etf=load(8);margin=load(9);opt=load(10);cross=load(11)
    meta=info('etf_selection.json',{});q=info('policy_search.json',{});dirs=info('equity_universe.json',{})
    market=breadth[breadth.scope=='ALL_A'];d=m['checks'];samples=member.groupby('board').size().to_dict()
    lastflow=etf.dropna(subset=['estimated_net_creation_cny']).date.max()
    valued_margin=margin.dropna(subset=['mrg_long_bal'])
    lastmargin=valued_margin.date.max() if len(valued_margin) else '缺值'
    ns=int(market.universe_basis.eq('Wind逐日成分').sum()) if 'universe_basis' in market else 0
    recon=int(market.universe_basis.str.contains('重建',na=False).sum()) if 'universe_basis' in market else 0
    units=[]
    for c,g in cross.groupby('wind_code'):
        kind=g.asset_type.iloc[0]
        unit={'rate':'年化百分数','index':'指数点','vol':'年化波动率指数点','fx':'人民币元/美元','continuous':'原合约报价单位'}[kind]
        unit={'GC.CMX':'美元/金衡盎司','HG.CMX':'美元/磅','CL.NYM':'美元/桶'}.get(c,unit)
        units.append(dict(wind_code=c,name=g.asset_name.iloc[0],unit=unit,calendar=g.calendar.iloc[0],first_date=g.date.min(),last_date=g.date.max(),observations=len(g)))
    out('cross_asset_units',pd.DataFrame(units))
    classifications=opt.groupby('underlying').agg(dates=('date','nunique'),unique_contracts=('wind_code','nunique'),listed_contract_days=('wind_code','count'),observed_close=('close','count'),observed_oi=('oi','count'),observed_iv=('iv_pct','count'),bid_rows=('bid1','count'),ask_rows=('ask1','count')).reset_index()
    out('option_product_coverage',classifications)
    flowtable=pd.read_csv(AN/'etf_index_flows.csv')
    observations=[]
    for code,s in idx.groupby('wind_code'):
        s=s.set_index('date');row=s.iloc[-1]
        if '2026-11-20' in s.index:
            observations.append(dict(index_code=code,name=row['name'],start='2026-11-20',end=s.index[-1],start_close=s.loc['2026-11-20','close'],end_close=row.close,interval_return_pct=(row.close/s.loc['2026-11-20','close']-1)*100,dec1_return_pct=row.pct_chg,price_over_ma20_pct=(row.close/row.ma_20-1)*100,price_over_ma55_pct=(row.close/row.ma_55-1)*100))
    obs=pd.DataFrame(observations);out('november_rebound_indexes',obs)
    flags=checks[checks.violations_or_missing.gt(0)]
    ndup=sum(x['duplicate_keys'] for x in t)
    api=m['api']; stats=list(m['api']['errors'])
    lines=['# A股研究数据包质量报告','',f"数据截止于 {END}。全部市场价格、份额、持仓、成分截面与宏观序列取自本机官方 WindPy。首个已记录请求为 {m['first_api_call']}，最后一个为 {m['last_api_call']}。日频日期代表供应商交易日，各行或原始回执另存北京时间提取时刻。",'','## 每张表的覆盖','', '| 文件 | 记录 | 日期数 | 首日 | 末日 | 覆盖说明 |','|---|---:|---:|---|---|---|']
    notes=[f"7个指定指数，含2022年12月起预热",f"全A共{len(market)}日，逐日原始名单{ns}日，上市期重建{recon}日。另含可核实的指数或市值分组",f"日线实际覆盖{sector[sector.level==1].wind_code.nunique()}个一级和{sector[sector.level==2].wind_code.nunique()}个二级指数",f"{ff.wind_code.nunique()}张挂牌合约，12月1日{ff[ff.date==END].wind_code.nunique()}张",f"应有{d[FILES[4]]['expected_bars']:,}根，缺{d[FILES[4]]['missing_bars']:,}根",f"最近20个交易日，应有{d[FILES[5]]['expected_bars']:,}根，缺{d[FILES[5]]['missing_bars']:,}根","收盘对同日日线现金指数，包含各期限之间的价差",f"多头榜{samples.get('long',0):,}行，空头榜{samples.get('short',0):,}行。披露按真实合约",f"{etf.wind_code.nunique()}只ETF，至少一只具备可确认净申赎输入的最新日期为{lastflow}",f"股票标的融资余额最后可用日{lastmargin}，逐指标样本数在表内",f"{opt.underlying.nunique()}个标的，{opt.wind_code.nunique():,}张不同期权，含挂牌但行情字段缺失的合约日",f"{cross.wind_code.nunique()}个Wind代码，各自日历与最后有效日另列",f"截至{q.get('as_of_bjt')}，WND接口无历史新闻权限，12月2日尚未进入可核验期"]
    for a,n in zip(t,notes):lines.append(f"| {a['file']} | {a['rows']:,} | {a['days']} | {a['start'] or '—'} | {a['end'] or '—'} | {n} |")
    lines+=['','## 读数与研究界限','']
    if len(obs):
        rv=obs.set_index('index_code');lines.append(f"从11月20日收盘到12月1日收盘，沪深300的价格回报为 {fmt(rv.loc['000300.SH','interval_return_pct'])}%，中证1000为 {fmt(rv.loc['000852.SH','interval_return_pct'])}%。12月1日单日分别为 {fmt(rv.loc['000300.SH','dec1_return_pct'])}% 和 {fmt(rv.loc['000852.SH','dec1_return_pct'])}%。七个指数的同期对照见 analysis/november_rebound_indexes.csv。")
    if len(market):
        latest=market.sort_values('date').iloc[-1];lines+=['',f"{latest.date} 的全A名单覆盖 {int(latest.member_count):,} 只，{int(latest.return_count):,} 只有成交且涨跌可判定。上涨 {int(latest.up_count):,} 只，下跌 {int(latest.down_count):,} 只，平盘 {int(latest.flat_count):,} 只，个股收益中位数 {fmt(latest.median_return_pct)}%。"]
    lines+=['','研究空头回补时，可按同一张合约连接04和08表及 analysis/member_concentration.csv，核对价格、总OI和空头榜席位的实际变化。会员可代理多类客户，席位榜还存在进出榜效应。当前材料只能用于比较超跌修复、空头回补和趋势反转三种解释。analysis/index_forward_labels.csv 提供对应1、3、5、20日的已实现训练标签，结算区间越过截止日的标签为空。','','## 各模块质量与缺项','',
    f"- **指数与广度。** Wind默认未复权指数价格。收益为收盘价收益，波动率按日对数收益样本标准差年化；ATR采用14日简单平均。广度剔除停牌、无成交与收益缺失；涨跌停按供应商状态。新高新低使用含当日20/60个连续有效交易日的复权日内极值。MA统计同时给出有效分母。WSET配额耗尽后使用{dirs.get('union_count','—')}个历史代码的并集和Wind上市退市日，可能漏掉两个相邻名单之间上市又退市的股票。历史指数成分仅在取得当日名单时填列。市值分组按当日总市值取最大300和最小1000只。字段覆盖与有效日期见analysis/field_coverage.csv。",
    "- **行业。** 分类和真实指数分别来自Wind股票行业代码和指数行情。每日排名在同一级别、同日有收益的指数中计算，前五、后五、成交额排名和最近五天入围次数均有独立列。行业成交额占比使用全A有效成交额作分母，行业归属缺失会使行业内上涨下跌家数覆盖不足。",
    "- **期指。** IF、IH、IC、IM的WSET挂牌日、最后交易日和交割日期逐张保留。基差等于真实期指收盘减标的现金指数收盘，年化采用365个自然日；到期日不年化。同档相对收益与各档价差见07表。价格上涨且OI减少与回补解释相容，单凭OI无法识别哪一方主动下单。分钟缺失集中于Wind未返回数据的历史合约时段。原始明细按request_id和合约日期可追溯。",
    "- **会员。** 多空榜分别按日、合约及会员排名保存。Wind原始比例列保留。另将每侧前5/10/20名持仓手数除以WSD单边合约OI计算集中度；同一合约两侧不相加。席位净额只在两侧均被供应商报告时计算。名单净额、实际会员增减之差及榜单净额的相邻日变化分别保留；缺披露不能记作零。",
    f"- **ETF。** 由Wind核对跟踪指数，按11月30日份额×净值为每个目标指数选择最多五只，属于固定期末样本。候选{meta.get('candidate_count','—')}只，匹配{len(meta.get('matched',[]))}只，入选{len(meta.get('selected',[]))}只。候选代码参考[上交所基金目录](https://www.sse.com.cn/js/common/ssesuggestfunddata.js)及[深交所ETF目录](https://www.szse.cn/api/report/ShowReport?SHOWTYPE=xlsx&CATALOGID=1945&TABKEY=tab1)。净申赎以份额变化乘未复权净值估算。份额折算或净值跳变、截止日源日期无法确认时留空。netasset_total属于最近披露净资产；估算每日规模单列。按指数分类汇总、完整窗口滚动及排名见analysis/etf_index_flows.csv。份额单位分别用[上交所510300总份额](https://star.sse.com.cn/assortment/fund/list/etfinfo/basic/index.shtml?FUNDID=510300)和[深交所159915三季报](https://disc.static.szse.cn/download/disc/disk03/finalpage/2026-10-27/389cd524-d1e2-44e7-b44e-74a961aa94d1.PDF)核对。",
    "- **两融。** ALL_A对历史A股名单中的可观测融资标的求和，另给出各字段的非空标的数量。交易所全证券口径可能含ETF和调出标的的存量。监测余额变化与净买入、融券成交量（股）与融券成交额（元）分别列示。融资集中度取同日余额排前5、10、20只股票占有效余额的比例。12月1日余额缺报的样本保留为空。",
    f"- **期权。** 采用各交易日的Wind optionchain及WSS历史截面。12月1日之前到期的合约也纳入归档。每张合约的乘数、执行价、标的与到期日按当日目录。Wind IV以年化小数返回，百分数另算，原始Greeks保留。ATM取最近同时有成交和IV的成对执行价；25Δ两翼用误差不超过0.05的实际观测值。RR为认购IV减认沽IV，BF为两翼均值减ATM。各到期日仅在两边的OI或成交量全数可用时计算对应PCR。逐笔盘口选最近到期ATM认购、认沽作为日终样本，与全链收盘字段分开；买一{int(opt.bid1.notna().sum()):,}行、卖一{int(opt.ask1.notna().sum()):,}行。GEX记录1%标的价格变动的总Gamma名义敞口；认购正、认沽负仅是情景。实际做市商Gamma符号未知。",
    "- **跨资产。** 利率输出1/5/20期基点变化，价格资产输出收益率。黄金、铜、WTI为供应商商品连续序列，合约切换可影响收益。汇率与境外市场按市场日历和收盘可知时间对齐；跨资产日期是源市场的交易日标签。日度对齐采用保守规则；时钟或境外当日收盘未能确认时使用下一个A股交易日。analysis/cross_asset_units.csv逐代码列出实际日历、单位和覆盖。相关性与领先滞后仅表示样本关联。风险偏好为标普、纳指、铜与反向VIX四个标准分的等权平均；各标准分使用此前60日、至少40个观察，缺一腿即留空。",
    f"- **政策。** 已按11个关键词尝试Wind历史资讯。返回 -40522015（No WND Authority）。本次未取得可验证的Wind原文，也无法提前核验12月2日后续披露。官方补充核对见analysis/policy_official_context.csv。证监会10月19日公告涉及违规转让证券的处罚，11月2日答记者问涉及稳市场工具。两份文件均未给出传闻中的解除日期。股票现货、ETF申赎、期指头寸和特定股东减持分别处理。[证监会10月公告](https://www.csrc.gov.cn/csrc/c101954/c7665433/content.shtml) · [证监会11月答记者问](https://www.csrc.gov.cn/csrc/c100028/c7668092/content.shtml)",
    '','## 发布检查','',f"13张主表共 {sum(a['rows'] for a in t):,} 行，主键重复 {ndup} 行。逐项结果见 analysis/quality_checks.csv，每列空值和最后有效日期见 data_dictionary.csv。API实际尝试 {api['attempts']:,} 次，成功 {api['success']:,} 次，失败 {api['failed']:,} 次；同参数瞬时失败重试 {api['retries']} 次。字段探测、无历史逐笔、日历参数不适用、资讯权限和配额错误均计入失败数。改用缩短时段等条件重发有独立回执。",'']
    if len(flags):
        lines+=['触发检查的项目如下。','']+[f"- {x.file}，{x.check}，{x.violations_or_missing:,} / {x.examined:,}。" for x in flags.itertuples()]
    else:lines.append('已执行的主键、价格范围、生命周期、交易时段、金额符号与计算勾稽检查均未发现违规记录。')
    exact_opt=opt.directory_basis.eq('Wind当日目录')
    lines+=['','## 历史覆盖及独立抽查','']
    lines+=['Wind资讯检索以沪深300为证券范围提交11次关键词请求，权限拒绝发生在返回结果之前。公开资料另存analysis/policy_public_evidence.csv，逐条区分监管原文和媒体报道。10月16日彭博引述匿名信源报道若干大型险企收到持仓和浮亏股票处置指导。11月25日《中国证券报》报道券商应控制两融违约处置的集中卖出。两项报道都未给出12月2日解除机构净卖出限制的日期。[彭博报道](https://www.theedgesingapore.com/news/china/china-moves-prop-stock-market-selling-curbs-buybacks--bloomberg) · [中国证券报原文](https://epaper.cs.com.cn/zgzqb/html/2026-11/25/nw.D110000zgzqb_20261125_3-A05.htm)','']
    lines.append(f"期权覆盖{opt.date.nunique()}个交易日。{int(exact_opt.sum()):,}个合约日有当日Wind目录，另有{int((~exact_opt).sum()):,}个合约日按后续Wind目录的挂牌期筛选，通过该合约当日WSD执行价和实际行情核实。早期样本可能漏掉目录观察日前已终止的合约。目录日期、是否重建、字段回执在11表中分别列出。")
    reg=PROC/'sw_reference_codes.csv'
    if reg.exists():
        ref=pd.read_csv(reg);unquoted=ref[(ref.level==2)&~ref.wind_data]
        lines+=['',f"申万二级分类参考表中有{int(ref.level.eq(2).sum())}个代码，本次有{len(unquoted)}个在Wind未返回有效指数行情。代码为{ '、'.join(unquoted.wind_code) or '无' }。原始行业名录与逐代码请求状态在process/sw_reference_codes.csv。[分类参考表](https://tushare.pro/document/2?doc_id=181)"]
    if not market.empty:
        lines+=['',f"全A有{market.date.nunique()}个广度日期，其中{int(market.quote_method.eq('WSS').sum())}日使用WSS截面，{int(market.quote_method.eq('WSD').sum())}日使用WSD时序。逐日有MA20、MA60及涨跌停数据的日期数分别为{market.above_ma20_pct.notna().sum()}、{market.above_ma60_pct.notna().sum()}、{market.limit_up_count.notna().sum()}。个股原始数据保存在process/equity_days和process/history_equity_days，WSD字段的具体请求键与逐日分区一并保存。"]
        scope_counts=breadth[~breadth.scope.eq('ALL_A')].groupby('scope').date.nunique()
        lines+=['','个股缺少直接复权收盘序列时，用窗口内每一日实际涨跌幅连乘构造相对收盘水平，再比较均线。任一日缺少回报或无成交就舍弃该窗口。各期均线分母按两种方法分别计数。closing_high/low另指收盘新高、新低；new_high/low要求观察到每日复权最高价、最低价。个股价格缺项均维持原状。']
        if 'bracketed_observed_members' in sector:
            lines+=['',f"行业内涨跌家数按当日真实归属统计，有{sector.loc[sector.observed_members.notna(),'date'].nunique()}个日期具备至少一项实测行业广度。bracketed前缀另给出相邻两次Wind历史分类一致时的回溯估计，并保留两端日期；分类发生变化的个股在中间日期不纳入估计。采用未来端点的估计列仅供历史复盘。"]
        if len(scope_counts):lines.append('各分组广度的实际日期数为'+'、'.join(f'{k} {v}日' for k,v in scope_counts.items())+'。')
        check=market[market.date.eq('2024-10-08')]
        if len(check) and int(check.iloc[0].up_count)==5029 and int(check.iloc[0].down_count)==291:
            lines+=['',f"2024年10月8日的重建样本有5,029只上涨、291只下跌，与《中国证券报》当日报道相符；Wind股票成交额合计{check.iloc[0].turnover_cny/1e12:.4f}万亿元。[当日市场报道](https://epaper.cs.com.cn/zgzqb/html/2024-10/09/nw.D110000zgzqb_20241009_3-A01.htm)"]
    margin_meta=info('market_margin_identity.json',{})
    fundfields=['mrg_long_bal','mrg_short_bal','mrg_long_amt','mrg_long_repay','mrg_short_vol','mrg_short_vol_repay','margin_saletradingamount','margin_salerepayamount','margin_combined_cny']
    coverage=[]
    for scope,g in margin.groupby('scope'):
        for field in fundfields:
            if field not in g:continue
            valid=g[g[field].notna()]
            coverage.append(dict(scope=scope,field=field,observed_dates=valid.date.nunique(),first_source_date=valid.date.min() if len(valid) else None,last_source_date=valid.date.max() if len(valid) else None))
    out('margin_coverage_by_scope',pd.DataFrame(coverage),['scope','field'])
    main_margin=margin[margin.scope.eq('ALL_A')]
    lines+=['',f"全A股票样本中，融资余额有{main_margin.mrg_long_bal.notna().sum()}个有效日期，融券卖出金额有{main_margin.margin_saletradingamount.notna().sum()}个有效日期，融券偿还金额有{main_margin.margin_salerepayamount.notna().sum()}个有效日期。WSET、WSS及WSD分别触及供应商配额后停止相应服务请求。逐范围、逐字段的起止日见analysis/margin_coverage_by_scope.csv。"]
    if margin_meta.get('units_to_100m_cny'):
        lines+=['',f"10表另有Wind EDB {margin_meta['indicator']}的市场两融余额合计，原始单位为亿元。2024年1月5日、1月19日分别较公开沪深北合计低0.02和0.06亿元，保留Wind原值及对照差异。融资和融券的分项沿用股票样本。对照见process/market_margin_identity.json。[指标名称来源](https://www.cfachina.org/servicesupport/analygarden/jrl/fxszh6/202311/P020231109484614585882.pdf#page=32) · [1月5日数据](https://www.stcn.com/article/detail/1085434.html) · [1月19日数据](https://www.stcn.com/article/detail/1098854.html)"]
    if d.get('etf_sz_unit',{}).get('verified'):
        lines+=['','159915在9月30日的Wind份额为20,609,454,936份。基金三季报披露总份额20,615,471,290份，其中场外6,016,354份。两者相减与Wind逐份吻合，159915净申赎估算反映场内份额变动。基金全口径净资产在netasset_total中保留。[基金三季报第12页](https://disc.static.szse.cn/download/disc/disk03/finalpage/2026-10-27/389cd524-d1e2-44e7-b44e-74a961aa94d1.PDF#page=12)']
    audit=pd.read_csv(AN/'independent_wsd_date_checks.csv')
    if len(audit):
        counts=audit.result.value_counts()
        lines+=['',f"股票和期权另以单证券、单日WSD对照批量数据。{len(audit)}个字段比对中有{counts.get('一致',0)}个一致，{counts.get('数值有差异',0)}个数值有差异，{counts.get('至少一端缺值',0)}个至少有一端缺值。实际数值、提取时点和两份回执见analysis/independent_wsd_date_checks.csv。"]
    rare=pd.read_csv(AN/'option_high_iv_for_review.csv')
    lines+=['',f"有{len(rare):,}个期权合约日的Wind原始IV高于300%。11表保留实值，复核清单附收盘价、成交量、持仓和Delta，见analysis/option_high_iv_for_review.csv。"]
    lines+=['','分钟线逐日、逐合约缺失的具体K线结束时刻见analysis/minute_coverage_by_contract_day.csv。真实合约成交额、成交量及乘数的交叉核验见analysis/volume_amount_unit_checks.csv。会员榜中的同一席位可跨榜出现，按席位分析使用已按日期、合约和会员去重的analysis/member_net_by_seat.csv。11月20日以来同一批12月合约的价格、总持仓和两榜变动见analysis/november_front_contracts_and_members.csv。',
    '','跨资产在一个A股开盘日前积累多个海外交易日时，价格资产合并这段区间的复合收益，利率合计基点变化。境内回购和部分海外资产的收盘发布晚于A股收盘。跨境相关对齐的实际源日期数量存于analysis/cross_asset_rolling_corr.csv。美债2年、10年序列另以财政部发布的两个日期进行定位核对，见analysis/us_treasury_series_checks.csv。[美国财政部日度利率](https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?field_tdr_date_value=2024&type=daily_treasury_yield_curve)']
    lines+=['','## 复现与程序','',r'在本包目录用已配置WindPy的Python运行 `python -B fetch_wind_market_pack.py all`。仅从本包内已有回执重算用 `python -B fetch_wind_market_pack.py build`。程序使用pandas、NumPy、PyArrow；交易所代码目录由openpyxl只读解析。工作簿使用随包的构建程序。程序不含登录凭据。','',
    'process/api_calls.jsonl记录请求、时间、返回字段、错误和尝试次数。process/raw按请求键存储压缩回执，SDK传入的非有限值或极大占位在序列化阶段记为空。process/equity_days存有可直接研究的个股原始截面。analysis文件夹存有到期曲面、各执行价持仓、跨资产相关性和其他分组汇总。']
    lines+=['','独立目录内的回执和Parquet为复算所需文件。只生成CSV及质检可运行 `python -B fetch_wind_market_pack.py tables`，只生成Excel可运行 `python -B fetch_wind_market_pack.py workbook`。Excel构建使用带有@oai/artifact-tool的Codex桌面Node运行时，也可通过WIND_PACK_ARTIFACT_NODE指定该可执行文件。表格行数和工作簿哈希记录于process/workbook_validation.json及manifest.json。']
    fx=info('fx_series_review.json',{})
    if fx:
        lines+=['','## 在岸人民币现汇覆盖','',f"Wind日线 {fx['wind_code']} 最后一次价格变化在 {fx['last_observed_change']}，随后连续 {fx['repeated_later_observations']} 个观测重复原价。这段行情只留在原始回执，已经剔出收益率与相关性分析。独立尝试 USDCNY.IB 的CFETS 16:30时点，取得 {fx['cfets_observations']} 个合格观测。离岸人民币 USDCNH.FX 单独保留。明细见 [汇率复核](process/fx_series_review.json)。"]
    lines+=['','[后续手动 data go 接入约定](process/data_go_handoff.md)记录按模块和源交易日增量写入Parquet、补晚披露字段及按需导出Excel的交接要求。本轮交付为独立历史包。']
    (ROOT/'quality_report.md').write_text('\n'.join(lines)+'\n',encoding='utf8')
