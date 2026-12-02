"""Compare every file in the temporary research package with its final A-share location."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import time


def digest(path):
    with path.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('project',type=Path)
    parser.add_argument('--receipt',type=Path)
    args=parser.parse_args();source=args.source.resolve(strict=True);project=args.project.resolve(strict=True)
    if source==project or source.parent==project:raise ValueError('Source and destination must be distinct')
    files=[p for p in source.rglob('*') if p.is_file()]
    def compare(p):
        rel=p.relative_to(source)
        target=project.joinpath(*rel.parts[1:]) if rel.parts[0]=='handoff_stage' else project/source.name/rel
        if p.is_symlink() or not target.is_file() or p.stat().st_size!=target.stat().st_size or digest(p)!=digest(target):
            raise ValueError(f'File differs: {rel}')
        return p.stat().st_size
    with ThreadPoolExecutor(max_workers=8) as pool:sizes=list(pool.map(compare,files))
    result=dict(checked_files=len(sizes),bytes=sum(sizes),comparison='all file sizes and SHA-256 equal',
                source=str(source),destination=str(project),completed=time.strftime('%Y-%m-%dT%H:%M:%S%z'))
    if args.receipt:
        args.receipt.parent.mkdir(parents=True,exist_ok=True)
        args.receipt.write_text(json.dumps(result,indent=2,ensure_ascii=False),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':main()
