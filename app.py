import os, re, sqlite3, asyncio, calendar, hashlib, json
from datetime import date, datetime, timezone, timedelta
from collections import Counter
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from contextlib import asynccontextmanager
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
import secrets, base64
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pathlib import Path
BASE=Path(__file__).parent
DB=os.getenv('RADAR_DB',str(BASE/'radar.sqlite3'))
SEARCH=os.getenv('SEARXNG_URL','http://localhost:8080').rstrip('/')
EXA_KEY=os.getenv('EXA_API_KEY','').strip()
PROVIDER='exa' if EXA_KEY else os.getenv('RADAR_SEARCH_PROVIDER','ddgs' if os.getenv('RENDER') else 'searxng')
NTFY=os.getenv('NTFY_URL','').rstrip('/')
INTERVAL=max(900,int(os.getenv('SCAN_INTERVAL_SECONDS','86400')))
MONTHS='January February March April May June July August September October November December'.split()
MONTH_RX='|'.join(MONTHS+[m[:3] for m in MONTHS])
SOURCES={'web':'', 'reddit':'site:reddit.com', 'instagram':'site:instagram.com', 'facebook':'site:facebook.com', 'forums':'(forum OR community)', 'marketplaces':'(weddingbazaar OR wedmegood OR weddingwire OR venuelook)', 'matrimony':'(bharatmatrimony OR shaadi.com OR jeevansathi)'}
INTENT=re.compile(r'looking for|need(?:ing)?\s+(?:a\s+)?(?:wedding\s+)?photograph|photographer\s+(?:needed|required|recommendations)|recommend.{0,35}photograph|seeking.{0,30}photograph|photograph.{0,30}(?:recommendations|quotation|required)|videographer\s+(?:needed|required)',re.I)
BUYER=re.compile(r'\b(?:looking for|seeking|need(?:ing)?|require(?:d)?|recommend(?:ations)? for|recommend me|suggest(?:ions)? for)\s+(?:[\w-]+\s+){0,7}(?:photographers?|videographers?|photography|videography)\b|\b(?:photographers?|videographers?)\s+(?:needed|required)\b',re.I)
VENDOR=re.compile(r'\b(?:book now|our packages|our photography|we offer|we specialise|we specialize|our services|best wedding photographers|top \d+ wedding photographers|photographers near me|directory|price list)\b',re.I)
PAST=re.compile(r'our wedding (?:was|took place)|got married|wedding photos are here|wedding anniversary',re.I)

def conn():
    c=sqlite3.connect(DB); c.row_factory=sqlite3.Row; return c

def init():
    with conn() as c:
        c.executescript('CREATE TABLE IF NOT EXISTS leads(id TEXT PRIMARY KEY, payload TEXT NOT NULL, note TEXT DEFAULT "", status TEXT DEFAULT "new"); CREATE TABLE IF NOT EXISTS watches(id INTEGER PRIMARY KEY,city TEXT,months INTEGER,sources TEXT, UNIQUE(city,months)); CREATE TABLE IF NOT EXISTS seen(watch_id INTEGER,lead_id TEXT,PRIMARY KEY(watch_id,lead_id));')

def end_date(start,months):
    n=start.year*12+start.month-1+months; y,m=divmod(n,12); m+=1
    return date(y,m,min(start.day,calendar.monthrange(y,m)[1]))

def event_dates(text):
    for match in re.finditer(r'\b('+MONTH_RX+r')\s+(20\d{2})\b',text,re.I):
        m=next(i for i,x in enumerate(MONTHS,1) if x.lower().startswith(match[1].lower())); y=int(match[2]); yield date(y,m,1),date(y,m,calendar.monthrange(y,m)[1]),match[0]
    for match in re.finditer(r'\b(\d{1,2})\s+('+MONTH_RX+r')\s+(20\d{2})\b',text,re.I):
        try:
            d=date(int(match[3]),next(i for i,x in enumerate(MONTHS,1) if x.lower().startswith(match[2].lower())),int(match[1])); yield d,d,match[0]
        except ValueError: pass

def assess(row,city,months,today=None):
    today=today or date.today()
    title=str(row.get('title') or '')[:500]
    # Provider excerpts are evidence for review, not proof of current booking status.
    excerpt=str(row.get('content') or '')[:7000]
    txt=title+' '+excerpt
    url=str(row.get('url') or '')
    try: u=urlsplit(url); host=(u.hostname or '').lower()
    except ValueError: return None,'invalid_url'
    if u.scheme not in ('http','https') or not host or u.username or u.password: return None,'invalid_url'
    def domain(d): return host==d or host.endswith('.'+d)
    social=domain('reddit.com') or domain('facebook.com') or domain('instagram.com')
    if domain('reddit.com') and '/comments/' not in u.path: return None,'not_original_post'
    if domain('facebook.com') and not re.search(r'/posts/|/permalink/',u.path): return None,'not_original_post'
    if domain('instagram.com') and not re.search(r'^/(p|reel)/',u.path): return None,'not_original_post'
    if not re.search(r'\bwedding\b|\bmarriage\b|\bnikah\b',txt,re.I) or not re.search(r'photograph|videograph',txt,re.I): return None,'wrong_service'
    aliases={'bangalore':['bangalore','bengaluru','bangaluru'],'bengaluru':['bangalore','bengaluru','bangaluru'],'calicut':['calicut','kozhikode'],'kozhikode':['calicut','kozhikode'],'mumbai':['mumbai','bombay'],'kochi':['kochi','cochin','ernakulam'],'delhi':['delhi','ncr','gurgaon','gurugram','noida']}
    place=city.split(',')[0].strip().lower()
    names=aliases.get(place,[place])
    if not any(re.search(r'(?<!\w)'+re.escape(n)+r'(?!\w)',txt,re.I) for n in names): return None,'location_missing'
    buyer=re.compile(r'(?:looking for|seeking|need(?:ing)?|help (?:me|us)(?: with)? (?:find(?:ing)?|choos(?:e|ing))|recommend(?:ations)? (?:for|of)|suggest(?:ions)? (?:for|of))[^.!?\n]{0,100}(?:photograph|videograph)|(?:photograph|videograph)[^.!?\n]{0,65}(?:recommendations|needed|required)|(?:getting married|my wedding|our wedding)[^.!?\n]{0,140}(?:photograph|videograph)',re.I)
    first_person=bool(re.search(r'\b(?:i|my|we|our|me|us)\b',excerpt,re.I))
    if VENDOR.search(title) or (not social and VENDOR.search(excerpt) and not first_person): return None,'vendor_listing'
    if not buyer.search(txt) and not BUYER.search(txt): return None,'buyer_intent_missing'
    if PAST.search(title) or re.search(r'\b(?:already booked|already hired|found a photographer|no longer looking)\b',excerpt,re.I): return None,'closed_or_past'
    # Match dates in event-related clauses, not dates in page metadata.
    event_contexts=[p for p in re.split(r'[.!?\n]+',txt) if re.search(r'wedding|getting married|event|reception|ceremony|date|haldi|sangeet|marriage|nikah',p,re.I)]
    event_text=' '.join(event_contexts)
    all_dates=list(event_dates(event_text))
    for m in re.finditer(r'\b('+MONTH_RX+r')\s+(\d{1,2})(?:st|nd|rd|th)?[,]?\s+(20\d{2})\b',event_text,re.I):
        try:
            d=date(int(m[3]),next(i for i,x in enumerate(MONTHS,1) if x.lower().startswith(m[1].lower())),int(m[2])); all_dates.append((d,d,m[0]))
        except ValueError: pass
    for m in re.finditer(r'\b(20\d{2})-(\d{2})-(\d{2})\b|\b(\d{1,2})/(\d{1,2})/(20\d{2})\b',event_text):
        try:
            d=date(int(m[1]),int(m[2]),int(m[3])) if m[1] else date(int(m[6]),int(m[5]),int(m[4]))
            all_dates.append((d,d,m[0]))
        except ValueError: pass
    candidates=[v for v in all_dates if v[1]>=today and v[0]<=end_date(today,months)]
    if all_dates and not candidates: return None,'date_outside_window'
    candidates.sort(key=lambda v:(v[1]-v[0]).days)
    published=row.get('publishedDate') or None
    stale=False
    if published:
        try: stale=date.fromisoformat(str(published)[:10])<today-timedelta(days=90)
        except ValueError: published=None
    # Only an explicit invitation in the supplied excerpt; never collect private handles.
    prohibited=bool(re.search(r'no self.promotion|not allowed to self.promote|no vendor solicitation|no unsolicited|no vendors',txt,re.I))
    invited=bool(re.search(r'\b(?:photographers?|videographers?|vendors?)\b[^.!?\n]{0,90}\b(?:welcome to|please|can)\s+(?:dm|message|send|contact|reply|share|pitch)|\b(?:please|kindly)\s+(?:dm|message|send)\s+(?:me|us)\b[^.!?\n]{0,90}\b(?:portfolio|quote|quotation|package|rates|pricing)',txt,re.I))
    contact='No vendor solicitation indicated by source' if prohibited else 'Possible invitation — verify original enquiry and rules' if invited else 'Recommendation or enquiry only — contact permission not established'
    # Preserve essential post query parameters; strip tracking only for canonical post URLs.
    query=urlencode([(k,v) for k,v in parse_qsl(u.query,keep_blank_values=True) if not k.lower().startswith('utm_') and k.lower() not in ('tracking','ref','fbclid','gclid')])
    clean=urlunsplit((u.scheme,u.netloc,u.path.rstrip('/') or '/',query if not social else '',''))
    key=hashlib.sha256(clean.encode()).hexdigest()[:24]
    hint=candidates[0][2] if candidates else 'Date not established'
    evidence='Indexed source suggests a photography request. Verify the original post, event date and whether still open.'
    if stale: evidence+=' Publication appears older than 90 days.'
    return {'id':key,'contact_status':contact,'filter_version':4,'title':title[:300],'url':clean,'source':host,'city':city,'event_date_hint':hint,'published':published,'status':'Dated candidate' if candidates else 'Date verification required','requirement':'Photography / videography enquiry signal','checked_at':datetime.now(timezone.utc).isoformat(),'evidence':evidence,'stale':stale,'contact_invited':False},'accepted'

def classify(row,city,months,today=None):
    return assess(row,city,months,today)[0]

class SearchRequest(BaseModel):
    city:str=Field(min_length=2,max_length=100)
    months:int=Field(default=6,ge=1,le=12)
    sources:list[str]=Field(default_factory=lambda:list(SOURCES),max_length=7)
class Update(BaseModel):
    note:str=Field(default='',max_length=2000)
    status:str=Field(default='saved',pattern='^(new|saved|dismissed|reviewed)$')

async def search(req, persist=True):
    if not re.fullmatch(r"[\w\s,.'’()\-]+",req.city): raise HTTPException(400,'Invalid city')
    selected=list(dict.fromkeys(s for s in req.sources if s in SOURCES)); today=date.today(); end=end_date(today,req.months)
    place=req.city.split(',')[0].strip()
    alias={'bangalore':'Bangalore Bengaluru','bengaluru':'Bangalore Bengaluru','calicut':'Calicut Kozhikode','kozhikode':'Calicut Kozhikode','kochi':'Kochi Cochin','mumbai':'Mumbai Bombay'}.get(place.lower(),place)
    wording={'web':f'{alias} wedding photographer needed looking for recommendations {end.year}',
             'reddit':f'{alias} wedding photographer recommendations help finding photographer wedding {end.year}',
             'instagram':f'{alias} wedding photographer required looking for wedding videographer',
             'facebook':f'{alias} wedding photographer required looking for recommendations wedding',
             'forums':f'{alias} wedding planning forum looking for wedding photographer recommendations'}
    supported=[s for s in selected if s in wording]
    reports=[{'source':s,'status':'not integrated: authorised vendor access required','hits':0,'results_examined':0} for s in selected if s not in wording]
    found={}; sem=asyncio.Semaphore(2)
    domains={'reddit':['reddit.com'],'instagram':['instagram.com'],'facebook':['facebook.com']}
    async with httpx.AsyncClient(timeout=15,follow_redirects=False) as client:
        async def exa(s,q):
            payload={'query':q,'numResults':10,'type':'auto','contents':{'text':{'maxCharacters':7000},'highlights':True}}
            if s in domains: payload['includeDomains']=domains[s]
            # Missing publication metadata must not exclude otherwise relevant posts.
            r=await client.post('https://api.exa.ai/search',headers={'x-api-key':EXA_KEY},json=payload)
            r.raise_for_status()
            return [{'title':x.get('title') or '', 'content':(x.get('text') or ' '.join(x.get('highlights') or []))[:7000],'url':x.get('url') or '', 'publishedDate':x.get('publishedDate')} for x in r.json().get('results',[])]
        async def ddgs(s,q):
            from ddgs import DDGS
            raw=await asyncio.wait_for(asyncio.to_thread(lambda: DDGS(timeout=6).text(q,region='in-en',max_results=15,backend='auto')),timeout=12)
            return [{'title':x.get('title') or '','content':x.get('body') or '','url':x.get('href') or ''} for x in raw]
        async def one(s):
            q=wording[s]; rows=[]; reasons=Counter(); attempts=[]; errors=[]; accepted={}
            async def attempt(provider,fn):
                attempts.append(provider)
                try:
                    batch=await fn()
                    rows.extend(batch)
                    for row in batch:
                        lead,reason=assess(row,req.city,req.months,today)
                        reasons[reason]+=1
                        if lead: accepted[lead['id']]=lead
                except Exception as exc:
                    errors.append(provider+': '+type(exc).__name__+((' HTTP '+str(exc.response.status_code)) if isinstance(exc,httpx.HTTPStatusError) else ''))
            async with sem:
                if PROVIDER=='exa':
                    await attempt('Exa',lambda:exa(s,q))
                    # One bounded alternative only for the two strongest discovery channels.
                    if not accepted and s in ('web','reddit'):
                        await attempt('DDGS fallback',lambda:ddgs(s,f'{q} {SOURCES[s]}'))
                elif PROVIDER=='ddgs':
                    await attempt('DDGS',lambda:ddgs(s,f'{q} {SOURCES[s]}'))
                else:
                    async def local():
                        r=await client.get(SEARCH+'/search',params={'q':f'{q} {SOURCES[s]}','format':'json','language':'all'});r.raise_for_status()
                        return r.json().get('results',[])
                    await attempt('SearXNG',local)
            for key,lead in accepted.items():
                if key not in found or (found[key]['status']!='Dated candidate' and lead['status']=='Dated candidate'): found[key]=lead
            report={'source':s,'status':'partial' if errors and rows else 'unavailable' if errors and not rows else 'searched' if rows else 'no indexed results','hits':len(accepted),'results_examined':len(rows),'detail':'; '.join(attempts+errors+[f'{k}: {v}' for k,v in reasons.items()])}
            reports.append(report)
            print('Radar diagnostic:',json.dumps(report),flush=True)
        await asyncio.gather(*(one(s) for s in supported))
    if persist:
        with conn() as c:
            for item in found.values(): c.execute('INSERT INTO leads(id,payload) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',(item['id'],json.dumps(item)))
    return {'leads':sorted(found.values(),key=lambda x:x['status']!='Dated candidate'),'sources':reports,'window':{'from':str(today),'to':str(end)},'notice':'Search-index coverage only. No direct social or matrimonial database access. Results are candidates, not confirmed bookings.'}

async def notify(msg):
    if not NTFY: return False
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r=await c.post(NTFY,content=msg.encode(),headers={'Title':'Wedding Radar'}); r.raise_for_status(); return True
    except Exception: return False

async def scan_loop():
    while True:
        try:
            with conn() as c: watches=c.execute('SELECT * FROM watches').fetchall()
            for w in watches:
                result=await search(SearchRequest(city=w['city'],months=w['months'],sources=json.loads(w['sources'])))
                with conn() as c: seen={r[0] for r in c.execute('SELECT lead_id FROM seen WHERE watch_id=?',(w['id'],))}
                new=[x for x in result['leads'] if x['id'] not in seen]
                new=[x for x in new if x.get('contact_invited') is True]
                if new and await notify(f"{w['city']}: {len(new)} new enquiry candidates. Open Wedding Radar to review."):
                    with conn() as c: c.executemany('INSERT OR IGNORE INTO seen VALUES(?,?)',[(w['id'],x['id']) for x in new])
        except Exception as e: print('scan failed:',type(e).__name__,flush=True)
        await asyncio.sleep(INTERVAL)

async def deployment_probe():
    # Owner-requested, bounded live smoke test; expires and never persists search results.
    expiry=os.getenv('RADAR_PROBE_UNTIL','')
    if not expiry or PROVIDER!='exa': return
    try:
        if datetime.now(timezone.utc)>=datetime.fromisoformat(expiry.replace('Z','+00:00')): return
        marker=Path('/tmp/radar-v05-probe-'+re.sub(r'[^0-9]','',expiry))
        try:
            with marker.open('x'): pass
        except FileExistsError: return
        result=await search(SearchRequest(city='Bangalore',months=6,sources=['web','reddit']),persist=False)
        print('Radar live smoke:',json.dumps({'candidate_count':len(result['leads']),'dated_count':sum(x['status']=='Dated candidate' for x in result['leads']),'sources':result['sources']}),flush=True)
    except Exception as e:
        print('Radar live smoke failed:',type(e).__name__,flush=True)

@asynccontextmanager
async def lifespan(app):
    init(); task=asyncio.create_task(scan_loop()); probe=asyncio.create_task(deployment_probe())
    try: yield
    finally: task.cancel(); probe.cancel()
app=FastAPI(title='Wedding Radar',lifespan=lifespan)
@app.middleware('http')
async def protect_hosted(request: Request, call_next):
    if os.getenv('RENDER') or os.getenv('RADAR_REQUIRE_AUTH'):
        if request.url.path == '/api/health': return JSONResponse({'ok':True,'configured':bool(os.getenv('RADAR_PASSWORD')),'search_provider':PROVIDER,'version':'0.5','notifications_configured':bool(NTFY)})
        password=os.getenv('RADAR_PASSWORD','')
        if not password: return JSONResponse({'detail':'Owner must configure RADAR_PASSWORD in Render environment settings.'},status_code=503)
        expected='Basic '+base64.b64encode(('radar:'+password).encode()).decode()
        if not secrets.compare_digest(request.headers.get('authorization',''),expected): return JSONResponse({'detail':'Sign in required'},status_code=401,headers={'WWW-Authenticate':'Basic realm="Wedding Radar"'})
    return await call_next(request)
@app.post('/api/search')
async def api_search(req:SearchRequest): return await search(req)
@app.get('/api/leads')
def leads():
    with conn() as c: return [dict(json.loads(r['payload']),note=r['note'],review_status=r['status']) for r in c.execute('SELECT * FROM leads ORDER BY rowid DESC') if json.loads(r['payload']).get('filter_version')==4]
@app.patch('/api/leads/{key}')
def update(key:str,req:Update):
    with conn() as c:
        if not c.execute('UPDATE leads SET note=?,status=? WHERE id=?',(req.note,req.status,key)).rowcount: raise HTTPException(404,'Not found')
    return {'ok':True}
@app.post('/api/watches')
def watch(req:SearchRequest):
    with conn() as c: c.execute('INSERT INTO watches(city,months,sources) VALUES(?,?,?) ON CONFLICT(city,months) DO UPDATE SET sources=excluded.sources',(req.city,req.months,json.dumps(req.sources)))
    return {'saved':True,'notifications_configured':bool(NTFY),'interval_seconds':INTERVAL}
@app.get('/api/watches')
def watches():
    with conn() as c:return [dict(r) for r in c.execute('SELECT * FROM watches')]
@app.delete('/api/watches/{key}')
def delete_watch(key:int):
    with conn() as c: c.execute('DELETE FROM watches WHERE id=?',(key,));c.execute('DELETE FROM seen WHERE watch_id=?',(key,))
    return {'ok':True}
@app.get('/api/health')
def health(): return {'ok':True,'notifications_configured':bool(NTFY)}
app.mount('/',StaticFiles(directory=BASE/'static',html=True),name='ui')
