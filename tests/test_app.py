from datetime import date
import app
from fastapi.testclient import TestClient

def test_dates_and_intent():
    row={'title':'Looking for photographer for wedding in Bangalore March 2027','content':'Recommendations welcome','url':'https://example.org/post?tracking=1'}
    r=app.classify(row,'Bengaluru',6,date(2026,12,5)); assert r and r['event_date_hint']=='March 2027' and r['url']=='https://example.org/post'
    assert not app.classify(row,'Mumbai',6,date(2026,12,5))
    assert not app.classify(row,'Bangalore',6,date(2027,4,1))
    assert not app.classify(dict(row,title='Wedding congratulations Bangalore March 2027'),'Bangalore',6,date(2026,12,5))

def test_routes(tmp_path,monkeypatch):
    monkeypatch.setattr(app,'DB',str(tmp_path/'test.sqlite3'))
    async def fake(req): return {'leads':[],'sources':[],'notice':'test'}
    monkeypatch.setattr(app,'search',fake)
    with TestClient(app.app) as c:
        assert c.get('/').status_code==200
        assert c.get('/api/health').json()['ok']
        assert c.post('/api/search',json={'city':'Bangalore'}).status_code==200
        assert c.post('/api/watches',json={'city':'Bangalore'}).json()['saved']
        assert len(c.get('/api/watches').json())==1
        assert c.get('/api/leads').json()==[]

def test_provider_pipeline(tmp_path,monkeypatch):
    import asyncio,httpx
    monkeypatch.setattr(app,'DB',str(tmp_path/'test.sqlite3')); app.init()
    today=date.today(); future=app.end_date(today,1); hint=f'{app.MONTHS[future.month-1]} {future.year}'
    def handler(request):
        return httpx.Response(200,json={'results':[{'title':f'Looking for photographer for wedding in Bangalore {hint}','content':'Photography recommendations','url':'https://example.org/request'},{'title':f'Looking for photographer for wedding in Bangalore {hint}','content':'Photography recommendations','url':'https://example.org/request?ref=2'}]})
    original=httpx.AsyncClient
    monkeypatch.setattr(app.httpx,'AsyncClient',lambda **kw:original(transport=httpx.MockTransport(handler),**kw))
    result=asyncio.run(app.search(app.SearchRequest(city='Bangalore',sources=['web','reddit'])))
    assert len(result['leads'])==1 and len(result['sources'])==2
    assert all(r['status']=='searched' for r in result['sources'])
