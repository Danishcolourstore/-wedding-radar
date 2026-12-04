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
    monkeypatch.setattr(app,'DB',str(tmp_path/'test.sqlite3')); monkeypatch.setattr(app,'PROVIDER','searxng'); app.init()
    today=date.today(); future=app.end_date(today,1); hint=f'{app.MONTHS[future.month-1]} {future.year}'
    def handler(request):
        return httpx.Response(200,json={'results':[{'title':f'Looking for photographer for wedding in Bangalore {hint}','content':'Photography recommendations','url':'https://example.org/request'},{'title':f'Looking for photographer for wedding in Bangalore {hint}','content':'Photography recommendations','url':'https://example.org/request?ref=2'}]})
    original=httpx.AsyncClient
    monkeypatch.setattr(app.httpx,'AsyncClient',lambda **kw:original(transport=httpx.MockTransport(handler),**kw))
    result=asyncio.run(app.search(app.SearchRequest(city='Bangalore',sources=['web','reddit'])))
    assert len(result['leads'])==1 and len(result['sources'])==2
    assert all(r['status']=='searched' for r in result['sources'])


def test_realistic_request_patterns():
    today=date(2026,12,5)
    row={'title':'Help me find a wedding photographer in Bengaluru','content':'My wedding is in March 2027. We need photos and video.','url':'https://www.reddit.com/r/Example/comments/fixture/','publishedDate':'2026-11-29'}
    lead,reason=app.assess(row,'Bangalore',6,today)
    assert reason=='accepted' and lead['event_date_hint']=='March 2027'
    assert lead['contact_invited'] is False
    assert app.assess(dict(row,title='Best wedding photographers in Bangalore'), 'Bangalore',6,today)[1]=='vendor_listing'
    assert app.assess(dict(row,url='https://www.facebook.com/somephotographer'),'Bangalore',6,today)[1]=='not_original_post'
    assert app.assess(dict(row,content='My wedding is in March 2026. We need photos and video.'),'Bangalore',6,today)[1]=='date_outside_window'
    assert app.assess(dict(row,content=row['content']+' No self-promotion.'),'Bangalore',6,today)[0]['contact_status'].startswith('No vendor')

def test_exa_payload_and_zero_results(tmp_path,monkeypatch):
    import asyncio,httpx
    monkeypatch.setattr(app,'DB',str(tmp_path/'test.sqlite3'))
    monkeypatch.setattr(app,'PROVIDER','exa')
    monkeypatch.setattr(app,'EXA_KEY','fixture-not-a-real-key')
    app.init()
    requests=[]
    def handler(request):
        import json
        payload=json.loads(request.content)
        requests.append(payload)
        return httpx.Response(200,json={'results':[{'title':'Wedding photographer needed in Bangalore','text':'My wedding is being planned and I need a photographer.','url':'https://www.reddit.com/r/Example/comments/fixture/'}]})
    original=httpx.AsyncClient
    monkeypatch.setattr(app.httpx,'AsyncClient',lambda **kw:original(transport=httpx.MockTransport(handler),**kw))
    result=asyncio.run(app.search(app.SearchRequest(city='Bangalore',sources=['web','reddit'])))
    assert len(result['leads'])==1 and len(requests)==2
    assert requests[0]['query']!=requests[1]['query']
    assert any(p.get('includeDomains')==['reddit.com'] for p in requests)
    assert all('startPublishedDate' not in p for p in requests)
    assert all('text' in p['contents'] for p in requests)
    assert all(r['hits']==1 for r in result['sources'])
