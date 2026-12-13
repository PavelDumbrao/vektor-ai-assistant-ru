#!/usr/bin/env python3
from __future__ import annotations
import argparse, fcntl, html, json, os, re, tempfile, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import yaml
PROFILE_RE=re.compile(r"^[a-z][a-z0-9_-]{0,63}$"); MOSCOW=ZoneInfo("Europe/Moscow"); REPORT_VERSION="zoom-native-v1"; MAX_BYTES=10*1024*1024
class ZoomWatchError(RuntimeError): pass
def load_env(path):
    out={}
    if not path.is_file(): return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line=raw.strip()
        if not line or line.startswith("#") or "=" not in line: continue
        k,v=line.split("=",1); v=v.strip()
        if len(v)>=2 and v[0]==v[-1] and v[0] in {"'",'"'}: v=v[1:-1]
        out[k.strip()]=v
    return out
def atomic_json(path,payload):
    path.parent.mkdir(parents=True,exist_ok=True); fd,tmp=tempfile.mkstemp(prefix=path.name+".",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(payload,f,ensure_ascii=False,indent=2,sort_keys=True); f.write("\n"); f.flush(); os.fsync(f.fileno())
        os.chmod(tmp,0o600); os.replace(tmp,path)
    finally:
        try: os.unlink(tmp)
        except FileNotFoundError: pass
REPORT_FORMAT_STYLES=frozenset({"short","standard","detailed"}); REPORT_FORMAT_SECTIONS=("participants","decisions","actions","open_questions"); LLM_INSTRUCTIONS_MAX=500; REPORT_FORMAT_SCHEMA="hermes.zoom-report-format/v1"
def default_report_format():
    return {"schema":REPORT_FORMAT_SCHEMA,"style":"standard","sections":{k:True for k in REPORT_FORMAT_SECTIONS},"max_message_chars":3900,"llm_instructions":""}
def _clean_report_format(raw):
    if not isinstance(raw,dict): raise ValueError("not_object")
    out=default_report_format()
    st=str(raw.get("style") or "").strip().lower()
    if st:
        if st not in REPORT_FORMAT_STYLES: raise ValueError("bad_style")
        out["style"]=st
    secs=raw.get("sections")
    if secs is not None:
        if not isinstance(secs,dict): raise ValueError("bad_sections")
        for k,v in secs.items():
            if k not in REPORT_FORMAT_SECTIONS or not isinstance(v,bool): raise ValueError("bad_section")
            out["sections"][k]=v
    mx=raw.get("max_message_chars")
    if mx is not None:
        if not isinstance(mx,int) or isinstance(mx,bool) or not 500<=mx<=3900: raise ValueError("bad_max_message_chars")
        out["max_message_chars"]=mx
    ins=re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\r]"," ",str(raw.get("llm_instructions") or "")).strip()
    if len(ins)>LLM_INSTRUCTIONS_MAX: raise ValueError("bad_llm_instructions")
    out["llm_instructions"]=ins
    return out
def load_report_format(home):
    p=home/"zoom-native"/"report-format.json"
    try: return _clean_report_format(json.loads(p.read_text(encoding="utf-8"))),"ok"
    except FileNotFoundError: return default_report_format(),"default"
    except Exception: return default_report_format(),"invalid"
def summary_format_hint(fmt):
    hint={"short":"Владелец просил максимально сжатый формат: brief 1-2 предложения, не больше 3 пунктов в каждом списке, без общих фраз.",
          "detailed":"Владелец просил подробный формат: до 8 пунктов в списках, включай важный контекст, цифры и названные сроки."}.get(fmt["style"],"")
    parts=([hint] if hint else [])+([ "Дополнительные пожелания владельца к формату отчёта: "+fmt["llm_instructions"] ] if fmt["llm_instructions"] else [])
    return (" "+" ".join(parts)) if parts else ""
REPORT_TARGET_SCHEMA="hermes.zoom-targets/v1"; TG_USERNAME_RE=re.compile(r"^[A-Za-z0-9_]{4,32}$")
def default_report_targets():
    return {"schema":REPORT_TARGET_SCHEMA,"groups":[],"team":[]}
def _clean_report_targets(raw):
    if not isinstance(raw,dict): raise ValueError("not_object")
    out=default_report_targets()
    groups=raw.get("groups")
    if groups is not None:
        if not isinstance(groups,list) or len(groups)>5: raise ValueError("bad_groups")
        clean=[]
        for g in groups:
            if not isinstance(g,dict): raise ValueError("bad_group")
            cid=g.get("chat_id")
            if not isinstance(cid,int) or isinstance(cid,bool) or cid==0 or abs(cid)>10**13: raise ValueError("bad_chat_id")
            title=re.sub(r"\s+"," ",str(g.get("title") or "")).strip()[:128]
            en=g.get("enabled",True)
            if not isinstance(en,bool): raise ValueError("bad_enabled")
            clean.append({"chat_id":cid,"title":title,"enabled":en})
        if len({g["chat_id"] for g in clean})!=len(clean): raise ValueError("duplicate_chat_id")
        out["groups"]=clean
    team=raw.get("team")
    if team is not None:
        if not isinstance(team,list) or len(team)>20: raise ValueError("bad_team")
        clean=[]
        for t in team:
            if not isinstance(t,dict): raise ValueError("bad_member")
            zn=re.sub(r"\s+"," ",str(t.get("zoom_name") or "")).strip()
            if not zn or len(zn)>128: raise ValueError("bad_zoom_name")
            un=str(t.get("username") or "").strip().lstrip("@")
            if un and not TG_USERNAME_RE.fullmatch(un): raise ValueError("bad_username")
            uid=t.get("telegram_user_id")
            if uid is not None and (not isinstance(uid,int) or isinstance(uid,bool) or uid<=0 or uid>10**13): raise ValueError("bad_user_id")
            disp=re.sub(r"\s+"," ",str(t.get("display") or "")).strip()[:128]
            clean.append({"zoom_name":zn,**({"username":un} if un else {}),**({"telegram_user_id":uid} if uid is not None else {}),**({"display":disp} if disp else {})})
        out["team"]=clean
    return out
def load_report_targets(home):
    p=home/"zoom-native"/"report-targets.json"
    try: return _clean_report_targets(json.loads(p.read_text(encoding="utf-8"))),"ok"
    except FileNotFoundError: return default_report_targets(),"default"
    except Exception: return default_report_targets(),"invalid"
def resolve_mention(team,owner):
    o=str(owner or "").casefold().strip()
    if not o: return None
    for t in team if isinstance(team,list) else []:
        if str(t.get("zoom_name") or "").casefold().strip()==o: return t
    best=None; bestlen=0
    for t in team if isinstance(team,list) else []:
        zn=str(t.get("zoom_name") or "").casefold().strip()
        if zn and (zn in o or o in zn) and len(zn)>bestlen: best=t; bestlen=len(zn)
    return best
def build_group_message(m,s,targets):
    acts=s.get("actions") if isinstance(s,dict) else None
    if not acts: return None
    team=targets.get("team") or []
    esc=lambda v: html.escape(str(v or ""),quote=False)
    topic=re.sub(r"\s+"," ",str(m.get("topic") or "Zoom-встреча")).strip()
    lines=[f"📋 <b>Задачи по встрече:</b> {esc(topic)}",f"🗓 {fmt_time(m.get('start_time'))}",""]
    for x in acts:
        if not isinstance(x,dict): continue
        act=re.sub(r"\s+"," ",str(x.get("action") or "")).strip()
        if not act: continue
        t=resolve_mention(team,x.get("owner"))
        if t and t.get("username"): who="@"+t["username"]
        elif t and t.get("telegram_user_id"): who=f'<a href="tg://user?id={t["telegram_user_id"]}">{esc(t.get("display") or t.get("zoom_name"))}</a>'
        else: who=esc(t.get("display") or t.get("zoom_name")) if t else "ответственный не указан"
        dl=re.sub(r"\s+"," ",str(x.get("deadline") or "")).strip()
        lines.append(f"• {who} — {esc(act)} — {esc(dl) if dl else 'срок не указан'}")
        if len(lines)>=16: break
    share=str(m.get("share_url") or "").strip()
    if share: lines += ["",f"Запись и расшифровка: {esc(share)}"]
    msg="\n".join(lines)
    return (msg[:3898].rstrip()+"…") if len(msg)>3900 else msg
INBOX_RETENTION_DAYS=14
def sweep_inbox(home,max_age_days=INBOX_RETENTION_DAYS):
    inbox=home/"zoom-native"/"inbox"; removed=0
    if not inbox.is_dir(): return removed
    cutoff=time.time()-max_age_days*86400
    for f in sorted(inbox.glob("*.json")):
        try:
            if f.is_file() and f.stat().st_mtime<cutoff: f.unlink(); removed+=1
        except OSError: pass
    return removed
def http_json(method,url,headers=None,body=None,timeout=30):
    data=None; hdr=dict(headers or {})
    if body is not None: data=json.dumps(body).encode(); hdr["Content-Type"]="application/json"
    req=urllib.request.Request(url,data=data,headers=hdr,method=method)
    try:
        with urllib.request.urlopen(req,timeout=timeout) as r:
            raw=r.read(); return int(r.status), json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw=e.read()
        try: payload=json.loads(raw) if raw else {}
        except Exception: payload={}
        return int(e.code),payload
def connections(key,app):
    q=urllib.parse.urlencode({"app":app,"status":"ACTIVE"})
    st,p=http_json("GET","https://api.maton.ai/connections?"+q,{"Authorization":"Bearer "+key,"Accept":"application/json"})
    if st!=200: raise ZoomWatchError("maton_connections_http_"+str(st))
    xs=p.get("connections") or p.get("items") or p.get("data") or []
    if isinstance(xs,dict): xs=list(xs.values())
    return [x for x in xs if isinstance(x,dict) and (x.get("app") or x.get("slug") or x.get("app_slug"))==app and str(x.get("status") or x.get("state") or "").upper()=="ACTIVE"]
def choose_connection(env,key,app):
    name="MATON_"+app.upper().replace("-","_")+"_CONNECTION_ID"; explicit=env.get(name,"").strip()
    ids=[str(x.get("connection_id") or x.get("id") or "").strip() for x in connections(key,app)]; ids=[x for x in ids if x]
    if explicit:
        if explicit not in ids: raise ZoomWatchError(app+"_connection_not_active")
        return explicit
    if len(ids)!=1: raise ZoomWatchError(app+"_connection_count_"+str(len(ids)))
    return ids[0]
def maton_get(key,cid,path,query=None):
    if not path.startswith(("/zoom/v2/","/zoom-admin/v2/")): raise ZoomWatchError("unsafe_maton_path")
    url="https://api.maton.ai"+path
    if query: url+="?"+urllib.parse.urlencode({k:v for k,v in query.items() if v not in (None,"")})
    st,p=http_json("GET",url,{"Authorization":"Bearer "+key,"Maton-Connection":cid,"Accept":"application/json"})
    if st!=200: raise ZoomWatchError("maton_zoom_http_"+str(st)+"_"+str(p.get("code","")))
    return p
def enc_uuid(value):
    s=str(value or "").strip()
    if not s: raise ZoomWatchError("meeting_uuid_missing")
    once=urllib.parse.quote(s,safe=""); return urllib.parse.quote(once,safe="") if s.startswith("/") or "//" in s else once
def list_recordings(key,cid,days=3):
    now=datetime.now(timezone.utc)
    p=maton_get(key,cid,"/zoom/v2/users/me/recordings",{"from":(now-timedelta(days=days)).date().isoformat(),"to":now.date().isoformat(),"page_size":100})
    xs=[x for x in p.get("meetings") or [] if isinstance(x,dict) and x.get("uuid")]; xs.sort(key=lambda x:str(x.get("start_time") or "")); return xs
def recording_bundle(key,zoom,admin,uuid):
    e=enc_uuid(uuid); tries=[]
    if admin: tries.append((admin,"/zoom-admin/v2/meetings/"+e+"/recordings"))
    tries.append((zoom,"/zoom/v2/meetings/"+e+"/recordings")); last=None
    for cid,path in tries:
        try: return maton_get(key,cid,path,{"include_fields":"download_access_token","ttl":60})
        except Exception as exc: last=exc
    raise ZoomWatchError("recording_bundle_failed_"+(type(last).__name__ if last else "unknown"))
def transcript_file(bundle):
    for f in bundle.get("recording_files") or []:
        if not isinstance(f,dict): continue
        if str(f.get("status") or "").lower() not in ("","completed"): continue
        if str(f.get("file_type") or "").upper()=="TRANSCRIPT" or str(f.get("recording_type") or "").lower()=="audio_transcript": return f
    return None
def download_vtt(bundle,f):
    url=str(f.get("download_url") or "").strip(); token=str(bundle.get("download_access_token") or "").strip()
    if not url: raise ZoomWatchError("transcript_download_url_missing")
    if not token: raise ZoomWatchError("download_access_token_missing")
    req=urllib.request.Request(url,headers={"Authorization":"Bearer "+token,"Accept":"text/vtt,text/plain,*/*"})
    with urllib.request.urlopen(req,timeout=45) as r: data=r.read(MAX_BYTES+1)
    if len(data)>MAX_BYTES: raise ZoomWatchError("transcript_too_large")
    return data.decode("utf-8",errors="replace")
def parse_vtt(vtt):
    out=[]; ts=None; voice=re.compile(r"<v\s+([^>]+)>(.*?)</v>",re.I); tags=re.compile(r"<[^>]+>")
    for raw in (vtt or "").replace("\r\n","\n").split("\n"):
        line=raw.strip()
        if not line or line=="WEBVTT" or line.startswith(("NOTE","Kind:","Language:")): continue
        if "-->" in line: ts=line.split("-->",1)[0].strip(); continue
        if re.fullmatch(r"\d+",line): continue
        m=voice.search(line)
        if m:
            who=re.sub(r"\s+"," ",m.group(1)).strip(); txt=re.sub(r"\s+"," ",tags.sub("",m.group(2))).strip()
            if txt: out.append((f"[{ts}] " if ts else "")+who+": "+txt)
        else:
            txt=re.sub(r"\s+"," ",tags.sub("",line)).strip()
            if txt: out.append((f"[{ts}] " if ts else "")+txt)
    return "\n".join(out),len(out)
def participants(key,cid,uuid):
    e=enc_uuid(uuid); token=""; names=[]
    for _ in range(5):
        q={"page_size":300}
        if token: q["next_page_token"]=token
        p=maton_get(key,cid,"/zoom/v2/past_meetings/"+e+"/participants",q)
        for x in p.get("participants") or []:
            if isinstance(x,dict):
                n=re.sub(r"\s+"," ",str(x.get("name") or "")).strip()
                if n and n not in names: names.append(n)
        token=str(p.get("next_page_token") or "")
        if not token: break
    return names
def resolve_secret(value,env):
    s=str(value or "").strip(); m=re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",s)
    if m: return env.get(m.group(1),"").strip()
    return s or env.get("LLM_API_KEY","").strip()
def extract_json(text):
    s=(text or "").strip(); a,b=s.find("{"),s.rfind("}")
    if a<0 or b<=a: raise ZoomWatchError("summary_json_missing")
    x=json.loads(s[a:b+1])
    if not isinstance(x,dict): raise ZoomWatchError("summary_json_invalid")
    return x
def summarize(home,env,names,transcript,fmt=None):
    fmt=fmt or default_report_format()
    cfg=yaml.safe_load((home/"config.yaml").read_text(encoding="utf-8")) or {}; m=cfg.get("model") or {}
    base=str(m.get("base_url") or "").rstrip("/"); model=str(m.get("default") or "").strip(); api=resolve_secret(m.get("api_key"),env)
    if not (base and model and api): raise ZoomWatchError("llm_config_incomplete")
    sys=("Ты анализируешь транскрипт рабочей Zoom-встречи. Верни ТОЛЬКО JSON на русском. "
         "Опирайся только на явно сказанное в транскрипте и подтверждённый список участников. "
         "Не приписывай участникам намерения и не называй техническую функцию системы, если она прямо не названа. "
         "Не додумывай решения, ответственных, сроки или открытые вопросы. Предложение не является решением. "
         "Для actions поле owner может быть не null только если ответственный прямо назван по имени/роли либо сам говорящий явно обещает сделать действие от первого лица. "
         "Фраза в повелительном наклонении вроде 'сделай' или 'предложи' без явно названного адресата НЕ позволяет определить owner; ставь null. "
         "Никогда не назначай автора просьбы ответственным только потому, что он произнёс эту просьбу. "
         "В open_questions включай только явно озвученные и оставшиеся без ответа вопросы; иначе верни пустой список. "
         "Если ответственный или срок не названы явно, используй null."+summary_format_hint(fmt))
    usr=("Подтверждённые участники Zoom: "+(", ".join(names) if names else "не удалось получить")+"\n\nТранскрипт с таймкодами:\n"+transcript[:160000]+
         '\n\nJSON: {"brief":"3-6 предложений","decisions":["..."],"actions":[{"owner":null,"action":"...","deadline":null}],"open_questions":["..."]}')
    st,p=http_json("POST",base+"/chat/completions",{"Authorization":"Bearer "+api,"Accept":"application/json"},
                   {"model":model,"messages":[{"role":"system","content":sys},{"role":"user","content":usr}],"temperature":0.1,"max_tokens":2400},120)
    if st!=200: raise ZoomWatchError("summary_http_"+str(st))
    choices=p.get("choices") or []; content=str((((choices[0] if choices else {}).get("message") or {}).get("content")) or "")
    d=extract_json(content); brief=re.sub(r"\s+"," ",str(d.get("brief") or "")).strip()
    if not brief: raise ZoomWatchError("summary_brief_missing")
    def sl(v,n):
        r=[]
        for x in v if isinstance(v,list) else []:
            t=re.sub(r"\s+"," ",str(x or "")).strip()
            if t: r.append(t)
            if len(r)>=n: break
        return r
    acts=[]
    dcap,acap=(3,3) if fmt["style"]=="short" else ((8,8) if fmt["style"]=="detailed" else (10,12))
    for x in d.get("actions") if isinstance(d.get("actions"),list) else []:
        if not isinstance(x,dict): continue
        act=re.sub(r"\s+"," ",str(x.get("action") or "")).strip()
        if act: acts.append({"owner":re.sub(r"\s+"," ",str(x.get("owner") or "")).strip() or None,"action":act,"deadline":re.sub(r"\s+"," ",str(x.get("deadline") or "")).strip() or None})
        if len(acts)>=acap: break
    return {"brief":brief,"decisions":sl(d.get("decisions"),dcap),"actions":acts,"open_questions":sl(d.get("open_questions"),dcap)}
def fmt_time(v):
    try:
        d=datetime.fromisoformat(str(v or "").replace("Z","+00:00")); d=d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        return d.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M МСК")
    except Exception: return "не удалось получить"
def build_message(m,names,s,fmt=None):
    fmt=fmt or default_report_format(); secs=fmt["sections"]
    topic=re.sub(r"\s+"," ",str(m.get("topic") or "Zoom-встреча")).strip(); uuid=str(m.get("uuid") or "")
    p=[f"📋 Zoom-встреча: {topic}",f"Когда: {fmt_time(m.get('start_time'))}"]
    if secs["participants"]: p.append("Участники: "+(", ".join(names) if names else "не удалось получить"))
    p += ["","Кратко:",s["brief"]]
    if secs["decisions"]:
        p += ["","К чему пришли:"]; p += [f"• {x}" for x in s.get("decisions") or []] or ["• Явных решений не зафиксировано"]
    if secs["actions"]:
        p += ["","Что сделать:"]; acts=s.get("actions") or []
        if acts:
            for x in acts: p.append(f"• {x.get('owner') or 'ответственный не указан'} — {x.get('action')} — {x.get('deadline') or 'срок не указан'}")
        else: p.append("• Подтверждённых задач не зафиксировано")
    if secs["open_questions"]:
        p += ["","Открытые вопросы:"]; p += [f"• {x}" for x in s.get("open_questions") or []] or ["• Явных открытых вопросов не зафиксировано"]
    share=str(m.get("share_url") or "").strip()
    p += ["",(f"Источник: запись и расшифровка Zoom-встречи: {share}" if share else f"Источник: расшифровка Zoom-встречи {uuid}.")]; msg="\n".join(p)
    limit=max(500,min(3900,int(fmt.get("max_message_chars") or 3900)))
    return (msg[:limit-2].rstrip()+"…") if len(msg)>limit else msg
# 2026-11-06: bots on the local Bot API server must never be called through the cloud API:
# one cloud request logs the bot into the cloud and breaks update delivery to the local server.
CLOUD_BOT_API="https://api.telegram.org/bot"; TELEGRAM_API_BASE=CLOUD_BOT_API
def telegram_api_base(tg):
    tg=tg or {}; return str((tg.get("extra") or {}).get("base_url") or tg.get("base_url") or "").strip().rstrip("/") or CLOUD_BOT_API
def owner_context(home,env):
    global TELEGRAM_API_BASE
    cfg=yaml.safe_load((home/"config.yaml").read_text(encoding="utf-8")) or {}; tg=((cfg.get("platforms") or {}).get("telegram") or {})
    TELEGRAM_API_BASE=telegram_api_base(tg)
    token=str(env.get("TELEGRAM_BOT_TOKEN") or tg.get("token") or "").strip()
    if token.startswith("$"+"{") and token.endswith("}"): token=env.get(token[2:-1],"").strip()
    settings=json.loads((home/"plugins/passive-secretary/settings.json").read_text(encoding="utf-8")); owners=settings.get("owner_telegram_user_ids") or []
    if not token: raise ZoomWatchError("telegram_bot_token_missing")
    if len(owners)!=1: raise ZoomWatchError("exactly_one_owner_required")
    return token,int(owners[0])
def send_telegram(token,chat_id,msg,parse_mode=None):
    body={"chat_id":str(chat_id),"text":msg,"disable_web_page_preview":"true"}
    if parse_mode: body["parse_mode"]=parse_mode
    req=urllib.request.Request(TELEGRAM_API_BASE+token+"/sendMessage",data=urllib.parse.urlencode(body).encode(),method="POST")
    with urllib.request.urlopen(req,timeout=30) as r: p=json.load(r)
    if not isinstance(p,dict) or p.get("ok") is not True: raise ZoomWatchError("telegram_send_failed")
def main():
    ap=argparse.ArgumentParser(); ap.add_argument("--profile",required=True); ap.add_argument("--shadow",action="store_true"); ap.add_argument("--process-existing",action="store_true"); ap.add_argument("--lookback-days",type=int,default=3); a=ap.parse_args()
    if not PROFILE_RE.fullmatch(a.profile): raise SystemExit("invalid_profile")
    home=Path("/home")/a.profile/".hermes"; env=load_env(home/".env")
    fmt,fmt_state=load_report_format(home); targets,targets_state=load_report_targets(home)
    for k,v in env.items(): os.environ.setdefault(k,v)
    key=env.get("MCP_MATON_API_KEY","").strip()
    if not key: raise SystemExit("maton_key_missing")
    if not env.get("MATON_ZOOM_CONNECTION_ID"):
        bp=home/"zoom-native"/"binding.json"
        if bp.is_file():
            try:
                bcid=str((json.loads(bp.read_text(encoding="utf-8")) or {}).get("zoom_connection_id") or "").strip()
                if bcid: env["MATON_ZOOM_CONNECTION_ID"]=bcid
            except Exception: pass
    try:
        zoom=choose_connection(env,key,"zoom")
    except ZoomWatchError as exc:
        if "connection_count_0" in str(exc):
            print(f"SKIP profile={a.profile} reason=zoom_connection_missing")
            return 0
        raise
    try: admin=choose_connection(env,key,"zoom-admin")
    except ZoomWatchError: admin=None
    shadow=a.shadow or env.get("HERMES_ZOOM_DELIVERY","shadow").strip().lower()!="send"
    sd=home/"zoom-watch"; sd.mkdir(parents=True,exist_ok=True); os.chmod(sd,0o700); sp=sd/"state.json"
    with (sd/"watcher.lock").open("a+") as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB); inbox_removed=sweep_inbox(home); meetings=list_recordings(key,zoom,max(1,min(30,a.lookback_days)))
        state=json.loads(sp.read_text(encoding="utf-8")) if sp.is_file() else {"schema_version":1,"report_version":REPORT_VERSION,"processed_keys":[],"shadow_processed_keys":[],"ignored_before_activation":[],"pending":{}}
        processed=set(state.get("processed_keys") or []); shadow_processed=set(state.get("shadow_processed_keys") or []); ignored=set(state.get("ignored_before_activation") or []); sk=lambda u:f"{u}:{REPORT_VERSION}"; group_sent=set(state.get("group_sent_keys") or []); pending_groups=dict(state.get("pending_groups") or {})
        if not sp.is_file() and meetings and not a.process_existing:
            ignored.update(sk(str(m["uuid"])) for m in meetings); state["ignored_before_activation"]=sorted(ignored); state["last_checked_at"]=datetime.now(timezone.utc).isoformat(); atomic_json(sp,state); print("BOOTSTRAP_SEEDED count="+str(len(ignored))); return 0
        cand=[m for m in meetings if sk(str(m.get("uuid") or "")) not in processed and sk(str(m.get("uuid") or "")) not in shadow_processed and (a.process_existing or sk(str(m.get("uuid") or "")) not in ignored)][:3]
        ready=sent=gsent=0; pending=dict(state.get("pending") or {}); token=owner=None
        if not shadow: token,owner=owner_context(home,env)
        for m in cand:
            uuid=str(m.get("uuid") or "")
            try:
                b=recording_bundle(key,zoom,admin,uuid); tf=transcript_file(b)
                if not tf:
                    pending[uuid]={"status":"transcript_pending","last_checked_at":datetime.now(timezone.utc).isoformat()}; print(json.dumps({"uuid":uuid,"status":"transcript_pending"})); continue
                text,segs=parse_vtt(download_vtt(b,tf))
                if not text: pending[uuid]={"status":"transcript_empty","last_checked_at":datetime.now(timezone.utc).isoformat()}; continue
                try: names=participants(key,zoom,uuid)
                except Exception: names=[]
                summ=summarize(home,env,names,text,fmt); msg=build_message(m,names,summ,fmt); ready+=1
                if shadow:
                    shadow_processed.add(sk(uuid)); ignored.discard(sk(uuid))
                    pending[uuid]={"status":"shadow_ready","segments":segs,"participants":len(names),"message_chars":len(msg),"last_checked_at":datetime.now(timezone.utc).isoformat()}
                    state["shadow_processed_keys"]=sorted(shadow_processed)
                    atomic_json(sp,state)
                    print(json.dumps({"uuid":uuid,"status":"shadow_ready","segments":segs,"participants":len(names),"message_chars":len(msg)},ensure_ascii=False)); continue
                send_telegram(token,owner,msg); processed.add(sk(uuid)); pending.pop(uuid,None); sent+=1; state.update({"processed_keys":sorted(processed),"last_sent_uuid":uuid,"last_sent_at":datetime.now(timezone.utc).isoformat()})
                if targets["groups"] and (summ.get("actions") or []):
                    try:
                        gmsg=build_group_message(m,summ,targets)
                        if gmsg:
                            for g in targets["groups"]:
                                if g.get("enabled") is False: continue
                                gk=f"{uuid}:{g['chat_id']}"
                                if gk in group_sent: continue
                                try: send_telegram(token,g["chat_id"],gmsg,parse_mode="HTML"); group_sent.add(gk); pending_groups.pop(gk,None); gsent+=1
                                except Exception as exc: pending_groups[gk]={"chat_id":int(g["chat_id"]),"text":gmsg,"error":type(exc).__name__,"last_checked_at":datetime.now(timezone.utc).isoformat()}
                    except Exception: pass
                atomic_json(sp,state)
            except Exception as exc:
                pending[uuid]={"status":"error","error":type(exc).__name__,"last_checked_at":datetime.now(timezone.utc).isoformat()}; print(json.dumps({"uuid":uuid,"status":"error","error":type(exc).__name__},ensure_ascii=False))
        if not shadow and pending_groups:
            for gk in sorted(pending_groups.keys())[:3]:
                item=pending_groups[gk]
                try: send_telegram(token,item["chat_id"],item["text"],parse_mode="HTML"); group_sent.add(gk); pending_groups.pop(gk,None); gsent+=1
                except Exception as exc: item["error"]=type(exc).__name__; item["last_checked_at"]=datetime.now(timezone.utc).isoformat()
        state.update({"processed_keys":sorted(processed),"ignored_before_activation":sorted(ignored),"pending":pending,"group_sent_keys":sorted(group_sent),"pending_groups":pending_groups,"last_checked_at":datetime.now(timezone.utc).isoformat()}); atomic_json(sp,state)
        print(f"OK candidates={len(cand)} ready={ready} sent={sent} shadow={str(shadow).lower()} inbox_removed={inbox_removed} fmt={fmt_state}/{fmt['style']} targets={targets_state}/{len(targets['groups'])}groups groups_sent={gsent}")
    return 0
if __name__=="__main__": raise SystemExit(main())
