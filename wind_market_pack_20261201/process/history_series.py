"""Historical WSD grids and public classification references. All numerical observations come from Wind."""
from html.parser import HTMLParser
from market_build import *

class ClassificationTable(HTMLParser):
    def __init__(self):
        super().__init__(); self.rows=[];self.cell=None
    def handle_starttag(self,tag,attrs):
        if tag=='tr':self.row=[]
        if tag in ('td','th'):self.cell=''
    def handle_data(self,text):
        if self.cell is not None:self.cell+=text
    def handle_endtag(self,tag):
        if tag in ('td','th') and self.cell is not None:self.row.append(self.cell.strip());self.cell=None
        if tag=='tr' and self.row:self.rows.append(self.row)

def extra_sectors(api):
    ref=PROC/'sw2021_code_reference.html'
    if not ref.exists():return
    tree=ClassificationTable();tree.feed(ref.read_text(encoding='utf8'))
    directory=info('sector_indices.json',{})
    registry=[]
    for row in tree.rows:
        if len(row)<7 or row[5] not in ('一级行业','二级行业') or not re.fullmatch(r'\d{6}',row[1]): continue
        level=1 if row[5]=='一级行业' else 2;code=row[1]+'.SI';name=row[2 if level==1 else 3]
        raw=api.call('wsd',code,'close,pct_chg,amt,turn','2023-12-01',END,BLANK)
        f=table(raw);quoted=bool(len(f) and f.close.notna().any())
        registry.append(dict(wind_code=code,level=level,reference_name=name,reference_published_2021=row[6],wind_data=quoted,request_id=raw['id'],error=raw['error'],code_reference='https://tushare.pro/document/2?doc_id=181'))
        if quoted:directory[str(level)]=sorted(set(directory.get(str(level),[]))|{code})
    jsave('sector_indices.json',directory)
    pd.DataFrame(registry).to_csv(PROC/'sw_reference_codes.csv',encoding='utf-8-sig',index=False)

def as_grid(r):
    if r['error'] or len(r['fields'])!=1 or len(r['codes'])!=len(r['data']):return pd.DataFrame()
    times=[t[:10] for t in r['times']]
    if any(len(v)!=len(times) for v in r['data']):raise ValueError('WSD matrix dimension '+r['id'])
    return pd.DataFrame(dict(zip(r['codes'],r['data'])),index=pd.Index(times,name='date'))

def request_grids(api,codes,field,dates,batch_size=240,options=BLANK):
    for group in chunks(codes,batch_size):
        if 'wsd' in api.exhausted:break
        r=api.call('wsd',','.join(group),field,dates[0],dates[-1],options)
        if r['error'] in (-40522005,-40522002,-40522004,-40522014) and len(group)>40:
            yield from request_grids(api,group,field,dates,max(30,len(group)//3),options);continue
        frame=as_grid(r)
        if len(frame) and set(frame.columns)==set(group) and set(frame.index).issubset(dates):
            yield r,frame

def option_early(api):
    # Reconstruct candidates using actual dated contract directories, then require independent
    # historical close/OI/volume and daily strike and lot-size confirmation for ETF rows.
    under=info('option_underlyings.json',[]);days=[d for d in calendar(api) if d>=OPSTART]
    target=PROC/'early_options';target.mkdir(exist_ok=True)
    for u in under:
        directories={}
        for day in days:
            r=opt_directory(API(True),day,u)
            if not r['error'] and records(r):directories[day]=r
        if not directories:continue
        first=min(directories);base=directories[first];gap=[d for d in days if d<first]
        if not gap:continue
        terms={row['option_code']:row for row in records(base) if row['first_tradedate'][:10]<=gap[-1]}
        codes=sorted(terms)
        if not codes:continue
        test_code=codes[len(codes)//2];term=terms[test_code]
        tested={}
        for field,native in [('exe_price','strike_price'),('exe_ratio','multiplier'),('contractmultiplier','multiplier')]:
            probe=api.call('wsd',test_code,field,first,first,BLANK)
            g=as_grid(probe);actual=g.iat[0,0] if g.size else None
            if pd.notna(actual) and abs(float(actual)-float(term[native]))<1e-8 and native not in tested:tested[native]=field
        field_map={f:f for f in OPT_FIELDS.split(',')}
        field_map.update(tested)
        grids={};references={}
        for dest,field in field_map.items():
            for raw,grid in request_grids(api,codes,field,gap,240):
                for c in grid:
                    grids[(dest,c)]=grid[c]
                    references[(dest,c)]=raw
        rows=[]
        for c,term in terms.items():
            for day in gap:
                if not term['first_tradedate'][:10]<=day<=term['last_tradedate'][:10]:continue
                vals={k:s.get(day) for k in field_map if (s:=grids.get((k,c))) is not None}
                if all(pd.isna(vals.get(k)) for k in ['close','volume','oi']):continue
                if pd.isna(vals.get('strike_price')):continue
                contract=dict(term)
                contract['strike_price']=vals['strike_price']
                if pd.notna(vals.get('multiplier')):contract['multiplier']=vals['multiplier']
                else:contract['multiplier']=None
                # The static catalog's expiry countdown and option name reflect the reference date.
                contract['expiredate']=None;contract['option_name']=None
                field_receipts={k:references[(k,c)]['id'] for k in vals}
                raw=next(references[(k,c)] for k in ('close','oi','volume') if (k,c) in references)
                rows.append(dict(date=day,wind_code=c,underlying=u,expiry=contract['last_tradedate'][:10],**contract,
                    directory_source_date=first,directory_basis='后续Wind目录按上市期重建，执行价经当日WSD核实',
                    directory_request_id=base['id'],directory_fetched_at_bjt=base['finished'],
                    **{k:vals.get(k) for k in OPT_FIELDS.split(',')},request_id=raw['id'],fetched_at_bjt=raw['finished'],
                    field_receipts=json.dumps(field_receipts,separators=(',',':'))))
        if rows:pd.DataFrame(rows).to_parquet(target/(u+'.parquet'),index=False)
        print('option WSD candidates',u,'verified contract-days',len(rows),'term fields',tested,flush=True)
        if 'wsd' in api.exhausted:break

def historic_stocks(api):
    # Time-series grids are recorded in native code × day order, independent of the WSS endpoint.
    cache=PROC/'stock_history_grids';cache.mkdir(exist_ok=True)
    directory=info('equity_universe.json',{});listings={r['wind_code']:r for r in directory.get('listing_fields',[])}
    if not listings:return
    wss_days={p.stem for p in (PROC/'equity_days').glob('*.parquet')}
    days=[d for d in calendar(api) if d>=ANCHOR and d not in wss_days]
    within=[d for d in days if d>=START];warm=[d for d in days if d<START]
    # Each block contains at most 60 consecutive actual dates. The matrix reader accepts sparse request gaps.
    cal=calendar(api);calendar_i={d:i for i,d in enumerate(cal)}
    def blocks(allowed):
        result=[];block=[]
        for d in allowed:
            if block and (len(block)>=60 or calendar_i[d]!=calendar_i[block[-1]]+1):
                result.append(block);block=[]
            block.append(d)
        if block:result.append(block)
        return list(reversed(result))
    periods=blocks(within)+blocks(warm)
    priorities=[['pct_chg','amt'],['mrg_long_bal','mrg_short_bal','mrg_long_amt','mrg_long_repay'],
                ['close','high','low','adjfactor','maxupordown','mkt_cap_ard'],
                ['indexcode_sw','mrg_short_vol','mrg_short_vol_repay','margin_saletradingamount','margin_salerepayamount']]
    for fields in priorities:
        for dates in periods:
            codes=sorted(c for c,r in listings.items() if (str(r.get('ipo_date') or '')[:10]<=dates[-1]) and (str(r.get('delist_date') or '')[:10]<'1990' or str(r.get('delist_date'))[:10]>=dates[0]))
            for field in fields:
                mark=cache/(dates[0]+'_'+dates[-1]+'_'+field+'.parquet')
                if mark.exists():continue
                gathered=[];meta=[]
                for raw,grid in request_grids(api,codes,field,dates):
                    gathered.append(grid);meta.append(dict(id=raw['id'],field=field,first=dates[0],last=dates[-1],codes=raw['codes'],fetched=raw['finished']))
                if gathered:
                    pd.concat(gathered,axis=1).to_parquet(mark)
                    mark.with_suffix('.json').write_text(json.dumps(meta,ensure_ascii=False),encoding='utf8')
                if 'wsd' in api.exhausted:
                    print('Historical WSD quota',field,dates[0],sum(len(f.columns) for f in gathered),flush=True);return
            print('stock WSD',','.join(fields),dates[0],dates[-1],len(codes),flush=True)

def run(api):
    extra_sectors(api)
    option_early(api)
    historic_stocks(api)
