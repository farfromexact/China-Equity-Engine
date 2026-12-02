"""Build a complete Excel companion. Stream the large data grid into the styled native template."""
import csv
import datetime as dt
import functools
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import zipfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BOOK = ROOT / 'market_pack_20261201.xlsx'
NAMES = ['01 指数日线','02 市场广度','03 行业轮动','04 期指日线','05 期指30分钟','06 期指5分钟',
         '07 基差与价差','08 会员持仓','09 ETF资金流','10 融资融券','11 期权链','12 跨资产','13 政策资讯']
ANALYSES = {'ETF分类净申赎':'etf_index_flows','席位集中度':'member_concentration','到期日曲面':'option_expiries',
            '执行价持仓与Gamma':'option_strike_oi_gamma','跨资产单位与日历':'cross_asset_units',
            '跨资产相关性':'cross_asset_pairwise_correlations','领先滞后':'cross_asset_lead_lag',
            '跨资产风险偏好':'cross_asset_risk_appetite','远期训练标签':'index_forward_labels','反弹区间收益':'november_rebound_indexes',
            '近月期指与席位':'november_front_contracts_and_members','11月广度与资金':'november_breadth_and_funding','大小盘相对表现':'style_relative_performance',
            '分钟缺口':'minute_coverage_by_contract_day','执行价Gamma情景':'gamma_scenario_by_strike',
            '政策公开资料':'policy_public_evidence','质量检查':'quality_checks'}
GRID = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
NUM = re.compile(r'^[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?$')
ISO = re.compile(r'^\d{4}-\d{2}-\d{2}$')
COL = re.compile(r'[A-Z]+')
CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')

def column_type(name, values):
    lower=name.lower()
    if values and all(v in ('True','False') for v in values):return 'bool'
    if (lower.endswith(('_bjt','_time')) or 'timestamp' in lower or 'first_tradedate'==lower or 'last_tradedate'==lower) and any(':' in v for v in values):return 'time'
    if values and all(ISO.fullmatch(v) for v in values):return 'date'
    if (lower=='date' or lower.endswith(('_date','_day')) or lower in ('expiry','start','end','a_date')) and all(ISO.fullmatch(v) for v in values):return 'date'
    if lower in ('wind_news_id','wind_code','underlying','month','delivery_month') or lower.endswith(('_id','_code')) or 'request_id' in lower:return 'text'
    if values and not any(NUM.fullmatch(v) for v in values):return 'text'
    return 'auto'

@functools.lru_cache(maxsize=8192)
def serial(value):
    return (dt.date.fromisoformat(value)-dt.date(1899,12,30)).days

def scalar(v, kind):
    if not v:return None
    if kind=='bool' and v in ('True','False'):return v=='True'
    if kind=='date' and ISO.fullmatch(v):return serial(v)
    if kind=='auto' and NUM.fullmatch(v):
        token=float(v)
        if math.isfinite(token):return int(v) if v.lstrip('+-').isdigit() and len(v)<16 else token
    return v

def metadata(m,source_root):
    supplementary={**ANALYSES,'字段字典':'data_dictionary'}
    sheets=[(n, source_root/t['file']) for n,t in zip(NAMES,m['tables'])]
    sheets += [(name,(source_root if stem=='data_dictionary' else source_root/'analysis')/(stem+'.csv')) for name,stem in supplementary.items()]
    items=[]
    for name, file in sheets:
        with file.open(encoding='utf-8-sig',newline='') as stream:
            rows=csv.reader(stream);columns=next(rows);sample=[]
            for row in rows:
                sample.append(row)
                if len(sample)>=75:break
        types=[];widths=[]
        for i,c in enumerate(columns):
            values=[r[i] for r in sample if r[i]]
            types.append(column_type(c,values))
            lengths=[sum(2 if ord(ch)>255 else 1 for ch in v) for v in values[:12]]
            widths.append(min(320,(max(lengths,default=0)*7+16)) if types[-1] in ('time','text') else 97)
        items.append(dict(name=name,file=str(file.relative_to(source_root)),columns=columns,types=types,widths=widths,
                          sample=[[scalar(v,k) for v,k in zip(row,types)] for row in sample[:3]]))
    notes=['7个指定指数；技术指标使用额外预热数据','全A、可核实历史指数成分及大小市值组',
           '申万一级、二级；行业内广度依赖当日个股覆盖','IF、IH、IC、IM；每个交易日按真实挂牌合约',
           '分合约按日核查缺失根数，详见质量报告','最近20个交易日，按实际返回的K线计',
           '期货与同日现金指数；年化采用剩余自然日','按多空分别排名；披露晚于行情',
           '历史按期末固定ETF样本；缺发布日期时留空','全A为股票标的汇总，各字段附有效观测数',
           '逐合约、逐交易日；历史买卖盘口为抽样','日历、单位与可用时点按资产区分','Wind历史资讯权限不足，政策传闻未核实']
    cover=[dict(title=t['title'],rows=t['rows'],days=t['days'],start=t['start'],end=t['end'],note=notes[i]) for i,t in enumerate(m['tables'])]
    return dict(cover=cover,sheets=items)

def letters(i):
    value=''
    while i:
        i,r=divmod(i-1,26);value=chr(65+r)+value
    return value

def find_node():
    configured=os.environ.get('WIND_PACK_ARTIFACT_NODE')
    if configured:return Path(configured)
    local=Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin'
    for p in [local/'node.exe',local/'node']:
        if p.is_file():return p
    from glob import glob
    candidates=glob(r'C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.*\dependencies\node\bin\node.exe')
    if candidates:return Path(sorted(candidates)[-1])
    exe=shutil.which('node')
    if exe:return Path(exe)
    raise FileNotFoundError('Set WIND_PACK_ARTIFACT_NODE to the bundled artifact-tool Node executable.')

def merge_sheet(zout, entry, xml, data, source_root):
    match=re.search(rb'<((?:\w+:)?)sheetData\b[^>]*>(.*?)</\1sheetData>',xml,re.S)
    if not match:raise ValueError('Cannot locate data grid '+entry)
    prefix=match[1].decode(); header=re.search(rb'<(?:\w+:)?row\b[^>]*\br="1".*?</(?:\w+:)?row>',match[2],re.S)
    if not header:raise ValueError('Missing native header '+entry)
    native=ET.fromstring(xml);sample=native.find(f'.//{{{GRID}}}row[@r="2"]')
    styles={} if sample is None else {COL.match(c.get('r')).group():c.get('s') for c in sample if c.get('s')}
    file=source_root/data['file'];cols=[letters(i+1) for i in range(len(data['columns']))]
    with file.open(encoding='utf-8-sig',newline='') as stream:n=sum(1 for _ in csv.reader(stream))-1
    if n>1_048_575:raise ValueError('Excel row limit '+data['name'])
    extent=f'A1:{cols[-1]}{n+1}'
    before=re.sub(rb'(<(?:\w+:)?dimension\b[^>]*?\bref=")[^"]*',lambda m:m[1]+extent.encode(),xml[:match.start()])
    if not re.search(rb'<(?:\w+:)?dimension\b',before):
        anchor=re.search(rb'<(?:\w+:)?(?:sheetViews|sheetFormatPr|cols)\b',before)
        if not anchor:raise ValueError('Cannot identify worksheet dimension insertion '+entry)
        before=before[:anchor.start()]+f'<{prefix}dimension ref="{extent}"/>'.encode()+before[anchor.start():]
    after=xml[match.end():]
    if b'autoFilter' not in after:after=f'<{prefix}autoFilter ref="{extent}"/>'.encode()+after
    opening=f'<{prefix}sheetData>'.encode()
    ctag=prefix+'c';rowtag=prefix+'row';vtag=prefix+'v';istag=prefix+'is';ttag=prefix+'t'
    sf=[' s="'+styles[c]+'"' if c in styles else '' for c in cols]
    with zout.open(entry,'w',force_zip64=True) as stream, file.open(encoding='utf-8-sig',newline='') as source:
        stream.write(before+opening+header[0]+b'\n');rows=csv.reader(source);next(rows)
        for rownum, row in enumerate(rows,start=2):
            if len(row)!=len(cols):raise ValueError(f'{data["name"]} row {rownum} width')
            sub=[f'<{rowtag} r="{rownum}">']
            for col, style, kind,v in zip(cols,sf,data['types'],row):
                if not v:continue
                start=f'<{ctag} r="{col}{rownum}"{style}'
                if kind=='bool' and v in ('True','False'):
                    sub.append(f'{start} t="b"><{vtag}>{int(v=="True")}</{vtag}></{ctag}>');continue
                if kind=='date' and ISO.fullmatch(v):value=str(serial(v))
                elif kind=='auto' and NUM.fullmatch(v):value=v
                else:
                    value=escape(CONTROL.sub('',v))
                    sub.append(f'{start} t="inlineStr"><{istag}><{ttag} xml:space="preserve">{value}</{ttag}></{istag}></{ctag}>');continue
                sub.append(f'{start}><{vtag}>{value}</{vtag}></{ctag}>')
            sub.append(f'</{rowtag}>\n');stream.write(''.join(sub).encode('utf8'))
        stream.write(f'</{prefix}sheetData>'.encode()+after)
    return n

def check_row(fragment,expected):
    match=re.search(rb'<(?:\w+:)?row\b.*?</(?:\w+:)?row>',fragment,re.S)
    if not match:raise ValueError('Workbook sample row could not be parsed')
    root=ET.fromstring(b'<root xmlns:x="'+GRID.encode()+b'" xmlns="'+GRID.encode()+b'">'+match[0]+b'</root>')
    cells={}
    for c in root[0]:
        addr=COL.match(c.get('r')).group()
        if c.get('t')=='inlineStr':value=''.join(t.text or '' for t in c.iter(f'{{{GRID}}}t'))
        else:
            value=c.findtext(f'{{{GRID}}}v')
            if c.get('t')=='b':value=(value=='1')
            elif c.get('t') not in ('str','s') and value is not None:value=float(value)
        cells[addr]=value
    for i,v in enumerate(expected,1):
        got=cells.get(letters(i))
        if isinstance(v,(int,float)) and not isinstance(v,bool):ok=isinstance(got,(int,float)) and math.isclose(v,got,rel_tol=1e-13,abs_tol=1e-14)
        else:ok=v==got
        if not ok:raise ValueError(f'Workbook sample {letters(i)} differs: {v!r} / {got!r}')

def build(source_root=ROOT,export_dir=ROOT):
    m=json.loads((ROOT/'manifest.json').read_text(encoding='utf8'))
    layout=metadata(m,source_root)
    book=export_dir/BOOK.name
    (HERE/'workbook_layout.json').write_text(json.dumps(layout,ensure_ascii=False,allow_nan=False),encoding='utf8')
    subprocess.run([str(find_node()),str(HERE/'build_workbook.mjs')],check=True,cwd=HERE)
    report={}
    temp=book.with_suffix('.part')
    with zipfile.ZipFile(HERE/'workbook_template.xlsx') as zin, zipfile.ZipFile(temp,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=2,allowZip64=True) as zout:
        data_entries={f'xl/worksheets/sheet{i+2}.xml':v for i,v in enumerate(layout['sheets'])}
        for entry in zin.namelist():
            xml=zin.read(entry)
            if entry in data_entries:
                data=data_entries[entry];n=merge_sheet(zout,entry,xml,data,source_root);report[entry]=dict(sheet=data['name'],source=data['file'],rows=n)
            else:
                if entry=='xl/worksheets/sheet1.xml' and not re.search(rb'<(?:\w+:)?dimension\b',xml):
                    tag=re.search(rb'<((?:\w+:)?)(?:sheetViews|sheetFormatPr|cols)\b',xml)
                    if tag:xml=xml[:tag.start()]+b'<'+tag[1]+b'dimension ref="A1:F23"/>'+xml[tag.start():]
                zout.writestr(entry,xml)
    with zipfile.ZipFile(temp) as archive:
        if archive.testzip():raise ValueError('Workbook CRC check failed')
        names=ET.fromstring(archive.read('xl/workbook.xml')).find(f'{{{GRID}}}sheets')
        if [s.get('name') for s in names]!=['覆盖总览']+[v['name'] for v in layout['sheets']]:raise ValueError('Workbook sheet mapping')
        for entry,r in report.items():
            data=data_entries[entry];want={1:data['columns']}
            if r['rows']:
                with (source_root/data['file']).open(encoding='utf-8-sig',newline='') as src:
                    records=csv.reader(src);next(records);first=next(records);last=first
                    for last in records:pass
                for n,row in [(2,first),(r['rows']+1,last)]:want[n]=[scalar(v,k) for v,k in zip(row,data['types'])]
            with archive.open(entry) as stream:
                count=0;sample=b''
                for chunk in stream:
                    number=count+1
                    if number in want:sample+=chunk
                    ended=chunk.count(b'</row>')+chunk.count(b':row>')
                    if ended and number in want:check_row(sample,want[number]);sample=b''
                    count+=ended
            if count!=r['rows']+1:raise ValueError(f'{entry} row count {count}')
            r['sampled_header_first_last']='pass'
    temp.replace(book)
    with book.open('rb') as stream:sha=hashlib.file_digest(stream,'sha256').hexdigest()
    audit=dict(file=book.name,worksheet_count=len(report)+1,crc='pass',sha256=sha,bytes=book.stat().st_size,sheets=list(report.values()))
    (HERE if export_dir==ROOT else export_dir).joinpath('workbook_validation.json').write_text(json.dumps(audit,indent=2,ensure_ascii=False),encoding='utf8')
    if export_dir==ROOT:
        m['workbook']=audit
        (ROOT/'manifest.json').write_text(json.dumps(m,ensure_ascii=False,indent=2),encoding='utf8')
    print(f'Workbook: {book.name}; {len(report)+1} sheets, {book.stat().st_size:,} bytes',flush=True)
