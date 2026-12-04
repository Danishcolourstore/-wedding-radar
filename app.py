import os, re, sqlite3, asyncio, calendar, hashlib, json
from datetime import date, datetime, timezone
from urllib.parse import urlsplit, urlunsplit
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

def classify(row,city,months,today=None):
    today=today or date.today(); title=str(row.get('title','')); excerpt=str(row.get('content','')); txt=title+' '+excerpt
    url=str(row.get('url','')); u=urlsplit(url)
    if u.scheme not in ('http','https') or not u.hostname or u.username or u.password: return None
    if not re.search(r'\bwedding\b|\bmarriage\b|\bnikah\b',txt,re.I) or not re.search(r'photograph|videograph',txt,re.I) or not BUYER.search(txt) or VENDOR.search(txt) or PAST.search(txt): return None
    aliases={'bangalore':['bangalore','bengaluru'],'bengaluru':['bangalore','bengaluru'],'calicut':['calicut','kozhikode'],'kozhikode':['calicut','kozhikode'],'mumbai':['mumbai','bombay']}
    place=city.split(',')[0].strip().lower(); names=aliases.get(place,[place]);
    if not any(re.search(r'(?<!\w)'+re.escape(n)+r'(?!\w)',txt,re.I) for n in names): return None
    all_dates=list(event_dates(txt))
    candidates=[v for v in all_dates if v[1]>=today and v[0]<=end_date(today,months)]
    if all_dates and not candidates: return None
    candidates.sort(key=lambda v:(v[1]-v[0]).days)
    host=u.hostname.lower()
    if host.endswith('reddit.com') and '/comments/' not in u.path: return None
    if host.endswith('facebook.com') and not re.search(r'/posts/|/permalink/|/groups/[^/]+/posts/',u.path): return None
    if host.endswith('instagram.com') and not re.search(r'^/(p|reel)/',u.path): return None
    clean=urlunsplit((u.scheme,u.netloc,u.path,'','')); key=hashlib.sha256(clean.encode()).hexdigest()[:24]
    contact='Reply through original enquiry' if re.search(r'\b(?:please|kindly|feel free to)\s+(?:dm|message|contact|reply)|\b(?:dm|message|contact)\s+(?:me|us)\b',txt,re.I) else 'No contact invitation verified'
    return {'id':key,'contact_status':contact,'filter_version':3,'title':title[:300],'url':clean,'source':u.hostname,'city':city,'event_date_hint':candidates[0][2] if candidates else 'Date not established','published':row.get('publishedDate') or None,'status':'Dated candidate' if candidates else 'Date verification required','requirement':'Photography / videography enquiry signal','checked_at':datetime.now(timezone.utc).isoformat(),'evidence':('Date hint, city and service-intent terms found in search excerpt.' if candidates else 'City and service-intent terms found; wedding date not established.')+' Open source to verify context, date and availability.'}

class SearchRequest(BaseModel):
    city:str=Field(min_length=2,max_length=100)
    months:int=Field(default=6,ge=1,le=12)
    sources:list[str]=Field(default_factory=lambda:list(SOURCES),max_length=7)
class Update(BaseModel):
    note:str=Field(default='',max_length=2000)
    status:str=Field(default='saved',pattern='^(new|saved|dismissed|reviewed)$')

async def search(req):
    if not re.fullmatch(r"[\w\s,.'’()\-]+",req.city): raise HTTPException(400,'Invalid city')
    selected=list(dict.fromkeys(s for s in req.sources if s in SOURCES)); today=date.today(); end=end_date(today,req.months)
    place=req.city.split(',')[0].strip()
    queries=[(s,f'{place} wedding looking for photographer {SOURCES[s]}') for s in selected if s!='matrimony']
    if PROVIDER != 'exa' and 'reddit' in selected: queries.append(('reddit',f'site:reddit.com {place} wedding photography looking for photographer {end.year}'))
    if PROVIDER != 'exa' and 'web' in selected: queries.append(('web',f'{place} wedding photographer required {end.year}'))
    reports=[{'source':'matrimony','status':'not integrated: authorised vendor access required','hits':0,'results_examined':0}] if 'matrimony' in selected else []; found={}; sem=asyncio.Semaphore(2 if PROVIDER=='exa' else 1)
    async with httpx.AsyncClient(timeout=25,follow_redirects=False) as client:
        async def one(s,q):
            async with sem:
                try:
                    if PROVIDER == 'exa':
                        from datetime import timedelta
                        domains={'reddit':['reddit.com'],'instagram':['instagram.com'],'facebook':['facebook.com'],'marketplaces':['wedmegood.com','weddingbazaar.com','weddingwire.in','venuelook.com']}
                        payload={'query':f'Recent public request seeking a wedding photographer or videographer in {place} for an upcoming wedding before {end}. Customer enquiry, not vendor advertisement.', 'numResults':10,'startPublishedDate':(today-timedelta(days=90)).isoformat()+'T00:00:00Z','contents':{'highlights':True}}
                        if s in domains: payload['includeDomains']=domains[s]
                        r=await client.post('https://api.exa.ai/search',headers={'x-api-key':EXA_KEY},json=payload)
                        r.raise_for_status(); data=r.json()
                        rows=[{'title':x.get('title') or '', 'content':' '.join(x.get('highlights') or []) or (x.get('text') or '')[:5000],'url':x.get('url') or '', 'publishedDate':x.get('publishedDate')} for x in data.get('results',[])]
                        print('Exa search:',s,len(rows),'results',flush=True)
                    elif PROVIDER == 'ddgs':
                        from ddgs import DDGS
                        raw=await asyncio.wait_for(asyncio.to_thread(lambda: DDGS(timeout=8).text(q,region='in-en',max_results=20,backend='auto')),timeout=18)
                        rows=[{'title':x.get('title',''),'content':x.get('body',''),'url':x.get('href','')} for x in raw]
                        data={}
                    else:
                        r=await client.get(SEARCH+'/search',params={'q':q,'format':'json','language':'all'}); r.raise_for_status(); data=r.json(); rows=data.get('results',[])
                    hits=0
                    for row in rows:
                        lead=classify(row,req.city,req.months,today)
                        if lead:
                            previous=found.get(lead['id'])
                            if not previous or lead['status']=='Dated candidate': found[lead['id']]=lead
                            hits+=1
                    reports.append({'source':s,'status':'partial' if data.get('unresponsive_engines') else 'searched','hits':hits,'results_examined':len(rows)})
                except Exception as exc:
                    reports.append({'source':s,'status':'unavailable','detail':type(exc).__name__,'results_examined':0,'hits':0})
                    print('Search provider failure:',s,type(exc).__name__,flush=True)
        await asyncio.gather(*(one(s,q) for s,q in queries))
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
                new=[x for x in new if x.get('status')=='Dated candidate' and x.get('contact_status')=='Reply through original enquiry']
                if new and await notify(f"{w['city']}: {len(new)} new enquiry candidates. Open Wedding Radar to review."):
                    with conn() as c: c.executemany('INSERT OR IGNORE INTO seen VALUES(?,?)',[(w['id'],x['id']) for x in new])
        except Exception as e: print('scan failed:',type(e).__name__,flush=True)
        await asyncio.sleep(INTERVAL)

@asynccontextmanager
async def lifespan(app):
    init(); task=asyncio.create_task(scan_loop()); yield; task.cancel()
app=FastAPI(title='Wedding Radar',lifespan=lifespan)
@app.middleware('http')
async def protect_hosted(request: Request, call_next):
    if os.getenv('RENDER') or os.getenv('RADAR_REQUIRE_AUTH'):
        if request.url.path == '/api/health': return JSONResponse({'ok':True,'configured':bool(os.getenv('RADAR_PASSWORD')),'search_provider':PROVIDER,'notifications_configured':bool(NTFY)})
        password=os.getenv('RADAR_PASSWORD','')
        if not password: return JSONResponse({'detail':'Owner must configure RADAR_PASSWORD in Render environment settings.'},status_code=503)
        expected='Basic '+base64.b64encode(('radar:'+password).encode()).decode()
        if not secrets.compare_digest(request.headers.get('authorization',''),expected): return JSONResponse({'detail':'Sign in required'},status_code=401,headers={'WWW-Authenticate':'Basic realm="Wedding Radar"'})
    return await call_next(request)
@app.post('/api/search')
async def api_search(req:SearchRequest): return await search(req)
@app.get('/api/leads')
def leads():
    with conn() as c: return [dict(json.loads(r['payload']),note=r['note'],review_status=r['status']) for r in c.execute('SELECT * FROM leads ORDER BY rowid DESC') if json.loads(r['payload']).get('filter_version')==3]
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
