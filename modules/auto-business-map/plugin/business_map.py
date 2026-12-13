from __future__ import annotations
from pathlib import Path
import json, os

MAP = Path(os.environ.get('HERMES_HOME','~/.hermes')).expanduser()/'business-map'/'BUSINESS_MAP.json'

def available() -> bool:
    return MAP.is_file() and MAP.stat().st_size > 10

def _load() -> dict:
    data=json.loads(MAP.read_text(encoding='utf-8'))
    if not isinstance(data,dict): raise ValueError('invalid_business_map')
    return data

def _match(query: str, value) -> bool:
    return query.lower() in json.dumps(value,ensure_ascii=False).lower()
def get_map(args: dict) -> dict:
    data=_load(); section=str(args.get('section') or 'overview'); query=str(args.get('query') or '').strip()[:120]
    if section == 'overview':
        result={
            'generated_at':data.get('generated_at'),'archive_snapshot':data.get('archive_snapshot'),
            'company':data.get('company'),'domains':[
                {k:d.get(k) for k in ('name','purpose','current_focus','risks','sources')}
                for d in [x if isinstance(x,dict) else {'name':str(x)} for x in data.get('domains',[])]],
            'owner_attention':data.get('owner_attention',[]),
        }
    elif section == 'risks':
        result={'owner_attention':data.get('owner_attention',[]),'domains':[
            {'name':d.get('name'),'risks':d.get('risks',[])} for d in [x if isinstance(x,dict) else {'name':str(x)} for x in data.get('domains',[])] if d.get('risks')]}
    else:
        key={'domains':'domains','people':'people','projects':'projects','systems':'systems','sources':'source_catalog','all':None}.get(section)
        if section not in {'domains','people','projects','systems','sources','all'}:
            raise ValueError('invalid_section')
        result=data if key is None else {key:data.get(key,[]),'generated_at':data.get('generated_at')}
    if query:
        filtered={}
        for k,v in result.items():
            if isinstance(v,list): filtered[k]=[x for x in v if _match(query,x)]
            elif _match(query,v): filtered[k]=v
        filtered['query']=query; result=filtered
    return result
