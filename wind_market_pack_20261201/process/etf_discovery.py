"""Local official exchange symbol directories; Wind verifies each fund and supplies every time series."""
import json,re,warnings
from pathlib import Path
from openpyxl import load_workbook
BASE=Path(__file__).resolve().parent
def exchange_codes():
    result=set()
    sz=BASE/'szse_etf_directory.xlsx'
    if sz.exists():
        with warnings.catch_warnings():
            warnings.simplefilter('ignore',UserWarning)
            w=load_workbook(sz,read_only=True);s=w.active;s.reset_dimensions()
            for row in s.values:
                c=str(row[0]).strip()
                if re.fullmatch(r'\d{6}',c):result.add(c+'.SZ')
            w.close()
    sh=BASE/'sse_directory_response.json'
    if sh.exists():
        try:
            doc=json.loads(sh.read_bytes());rows=doc.get('result') or doc.get('pageHelp',{}).get('data',[])
            for row in rows:
                for key,val in row.items():
                    if ('CODE' in key.upper() or 'DM' in key.upper()) and re.fullmatch(r'5\d{5}',str(val).strip()):result.add(str(val).strip()+'.SH')
        except (ValueError,AttributeError):pass
    extra=BASE/'sse_symbols.json'
    if extra.exists():result.update(json.loads(extra.read_text(encoding='utf8')))
    directory=BASE/'sse_fund_directory.js'
    if directory.exists():
        raw=directory.read_text(encoding='utf8')
        for code,name in re.findall(r'val:"(5\d{5})",val2:"([^"]+)"',raw):
            if 'ETF' in name.upper():result.add(code+'.SH')
    return sorted(result)
