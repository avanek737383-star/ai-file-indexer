import os, sys, tempfile, json, urllib.request, threading, time
tmp=tempfile.mkdtemp(); onetb=os.path.join(tmp,'onetb'); os.makedirs(os.path.join(onetb,'08 Software','02. OS & VM Images'))
os.makedirs(os.path.join(onetb,'05. Backups'))
with open(os.path.join(onetb,'05. Backups','angels on high.mp3'),'wb') as f: f.write(b'x'*100)
os.environ.update(INDEX_ROOTS=onetb, INDEX_FILE_ROOT=onetb, INDEX_DB=os.path.join(tmp,'i.db'),
 INDEX_STAGING=os.path.join(tmp,'staging'), INDEX_FAH_GATE='0', PORT='18517')
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')); import app
from http.server import ThreadingHTTPServer
app.init_db(); app.scan()
# insert fake onefive row to prove search excludes it
c=app.init_db(); c.execute("INSERT INTO files(root,rel,name,ext,size,mtime,folder,sensitive) VALUES('/mnt/onefive','05. Backups/angels on high.mp3','angels on high.mp3','.mp3',100,0,'05. Backups',0)")
c.execute("INSERT INTO files_fts(files_fts) VALUES('rebuild')"); c.commit()
res=app.search('angels on high'); assert res and all('onetb' in r['root'] for r in res), res
assert app.classify('Windows 98 Second Edition.iso')[0]=='08 Software/02. OS & VM Images'
srv=ThreadingHTTPServer(('127.0.0.1',18517),app.H); threading.Thread(target=srv.serve_forever,daemon=True).start()
B='http://127.0.0.1:18517'
j=json.load(urllib.request.urlopen(B+'/api/classify?name=Windows%2098%20Second%20Edition.iso&size=625'))
assert j['proposed']=='08 Software/02. OS & VM Images', j
st=json.load(urllib.request.urlopen(B+'/api/stats')); assert st['roots']==['ONETB'] and st['count']==1, st
# upload small
req=urllib.request.Request(B+'/api/upload?name=test-win98.iso&folder=08%20Software%2F02.%20OS%20%26%20VM%20Images',data=b'hello'*1000,method='POST')
j=json.load(urllib.request.urlopen(req)); assert j['ok'] and os.path.isfile(j['filed_to']), j
uid=j['id']
req=urllib.request.Request(B+'/api/undo',data=json.dumps({'id':uid}).encode(),headers={'Content-Type':'application/json'},method='POST')
j=json.load(urllib.request.urlopen(req)); assert j['ok'] and not os.path.exists(j['removed']), j
# gate hold
app.FAH_GATE=True; app._gate['paused_by_us']=True; app._gate['deadline']=time.time()-1
app.gate_upload_start(); assert app.gate_status()['active_uploads']==1 and app.gate_status()['resumes_in']==0
app.gate_upload_end(); assert app.gate_status()['active_uploads']==0
html=urllib.request.urlopen(B+'/').read().decode()
for needle in ['upload.onprogress','Cancel upload','wrong file','Undo','upbar','Classify &amp; upload']:
    assert needle in html, needle
print('ALL PASS')
