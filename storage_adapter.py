"""Bounded private release snapshots. Runner-side adapter; no editorial data here."""
import base64,hashlib,io,json,os,re,sqlite3,time,zipfile
from pathlib import Path
from datetime import datetime,timezone,timedelta
import requests

TAG='europa-runtime-state-v1'
LIMIT=150_000_000

def pack(files):
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,'w',zipfile.ZIP_DEFLATED) as z:
        for name,data in sorted(files.items()):z.writestr(name,data)
    return stream.getvalue()

def unpack(raw):
    files={};total=0
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for item in z.infolist():
            p=Path(item.filename);total+=item.file_size
            if p.is_absolute() or '..' in p.parts or item.filename in files or total>LIMIT or item.flag_bits&1 or item.is_dir():raise ValueError('Invalid private snapshot archive')
            files[item.filename]=z.read(item)
    return files

class Store:
    def __init__(self,client,tag=TAG):self.client=client;self.tag=tag;self.release=None
    def request(self,method,path,body=None,binary=False):
        host='https://uploads.github.com' if method=='UPLOAD' else 'https://api.github.com'
        method='POST' if method=='UPLOAD' else method
        url=host+'/repos/'+self.client.repo+path
        headers={'Authorization':'Bearer '+self.client.token,'Accept':'application/octet-stream' if binary else 'application/vnd.github+json','X-GitHub-Api-Version':'2022-11-28'}
        if isinstance(body,bytes):headers['Content-Type']='application/zip'
        for attempt in range(3):
            with requests.Session() as s:
                s.trust_env=False
                r=s.request(method,url,headers=headers,json=body if isinstance(body,dict) else None,data=body if isinstance(body,bytes) else None,timeout=60,allow_redirects=False)
                if binary and r.status_code==302:
                    from urllib.parse import urlparse
                    target=r.headers.get('Location','');u=urlparse(target)
                    if u.scheme!='https' or not (u.hostname or '').endswith('.githubusercontent.com'):raise ValueError('Unexpected snapshot download host')
                    r=s.get(target,timeout=60,allow_redirects=False) # Never forward credentials.
            if r.status_code==404:return None
            if r.status_code in (429,500,502,503,504) or (r.status_code==403 and (r.headers.get('Retry-After') or r.headers.get('X-RateLimit-Remaining')=='0')):
                if attempt<2:
                    time.sleep(min(45,max(2,int(r.headers.get('Retry-After','5')))));continue
            if not 200<=r.status_code<300:
                try:msg=str(r.json().get('message','')).lower()
                except ValueError:msg=''
                kind='storage-quota' if 'quota' in msg else 'rate-limit' if 'rate limit' in msg else 'permission' if 'accessible' in msg or 'permission' in msg else 'unknown'
                print(json.dumps({'storage_http':r.status_code,'kind':kind,'request_id':r.headers.get('X-GitHub-Request-Id')}),flush=True)
                raise ValueError('Private snapshot service rejected operation')
            return r.content if binary else (r.json() if r.content else {})
        raise ValueError('Private snapshot service unavailable')
    def get(self,create=False):
        if self.release:return self.release
        self.release=self.request('GET','/releases/tags/'+self.tag)
        if self.release is None and create:
            info=self.client.api('GET','')
            if not info.get('private'):raise ValueError('Snapshot repository must remain private')
            self.release=self.request('POST','/releases',{'tag_name':self.tag,'target_commitish':'main','name':self.tag,'body':'Private automation state. Contains editorial records. Do not publish or delete.','prerelease':True,'make_latest':'false'})
        return self.release
    def assets(self):
        rel=self.get()
        if not rel:return []
        out=[]
        for page in range(1,12):
            rows=self.request('GET',f"/releases/{rel['id']}/assets?per_page=100&page={page}")
            out.extend(rows)
            if len(rows)<100:return out
        raise ValueError('Too many snapshot assets')
    def download(self,asset):
        raw=self.request('GET',f"/releases/assets/{asset['id']}",binary=True)
        expected=asset['name'].rsplit('-',1)[-1].removesuffix('.zip')
        if raw is None or len(raw)!=asset['size'] or hashlib.sha256(raw).hexdigest()!=expected:raise ValueError('Snapshot digest mismatch; refusing stale fallback')
        return raw
    def upload(self,prefix,raw):
        sha=hashlib.sha256(raw).hexdigest();name=prefix+'-'+sha+'.zip'
        old=next((a for a in self.assets() if a['name']==name and a['state']=='uploaded'),None)
        if old:
            self.download(old);return old
        rel=self.get(True)
        asset=self.request('UPLOAD',f"/releases/{rel['id']}/assets?name={name}",raw)
        if not asset or asset['state']!='uploaded':raise ValueError('Snapshot upload incomplete')
        self.download(asset) # Verify server read-back before allowing any delivery.
        return asset

class MemoryGit:
    def __init__(self,real,files):self.real=real;self.files=dict(files);self.blobs={};self.repo=real.repo;self.token=real.token;self.pending=None
    def api(self,method,path,data=None,missing=False):
        from europa.cloud import git_hash
        if method=='GET' and path=='':return self.real.api(method,path)
        if method=='GET' and path.startswith('/git/ref/'):return {'object':{'sha':'snapshot'}}
        if method=='GET' and path.startswith('/git/commits/'):return {'tree':{'sha':'snapshot'}}
        if method=='GET' and path.startswith('/git/trees/'):
            return {'tree':[{'path':n,'mode':'100644','type':'blob','sha':git_hash(b),'size':len(b)} for n,b in self.files.items()]}
        if method=='GET' and path.startswith('/git/blobs/'):
            sha=path.rsplit('/',1)[1];raw=next(b for b in self.files.values() if git_hash(b)==sha)
            return {'content':base64.b64encode(raw).decode()}
        if method=='POST' and path=='/git/blobs':
            raw=base64.b64decode(data['content']);sha=git_hash(raw);self.blobs[sha]=raw;return {'sha':sha}
        if method=='POST' and path=='/git/trees':
            for entry in data['tree']:
                if entry['sha'] is None:self.files.pop(entry['path'],None)
                else:self.files[entry['path']]=self.blobs[entry['sha']]
            return {'sha':'snapshot'}
        if method=='POST' and path=='/git/commits':return {'sha':'snapshot'}
        if method in ('POST','PATCH') and path.startswith('/git/ref'):return {}
        raise ValueError('Unexpected in-memory state operation')

def install():
    import europa.cloud as cloud
    Original=cloud.GitHubState
    class ReleaseState(Original):
        def __init__(self,client,root,branch='europa-state'):
            super().__init__(client,root,branch);self.real=client;self.store=Store(client);self.snapshot_files=None
        def load(self,initialize=False):
            if not self.real.api('GET','').get('private'):raise ValueError('State must remain private')
            assets=[a for a in self.store.assets() if re.fullmatch(r'state-[0-9]+-[0-9a-f]{64}\.zip',a['name']) and a['state']=='uploaded']
            if assets:
                asset=max(assets,key=lambda a:a['id']);self.snapshot_files=unpack(self.store.download(asset))
                self.client=MemoryGit(self.real,self.snapshot_files)
                try:super().load(False)
                finally:self.client=self.real
                print('Private release snapshot restored and verified',flush=True)
            else:
                if self.store.get() is not None:raise ValueError('Snapshot release exists but no valid state; manual recovery required')
                legacy=os.environ.get('LEGACY_STATE_REPOSITORY')
                if legacy and legacy!=self.real.repo:
                    self.client=cloud.GitHub(legacy,self.real.token)
                    try:super().load(False)
                    finally:self.client=self.real
                    db=sqlite3.connect(self.root/'queue.sqlite')
                    try:
                        for key,value in db.execute("SELECT key,value FROM meta WHERE key LIKE 'archived-bundle:%'").fetchall():
                            record=json.loads(value)
                            if 'commit' in record:
                                record.setdefault('repository',legacy)
                                db.execute('UPDATE meta SET value=? WHERE key=?',(json.dumps(record),key))
                        db.commit()
                    finally:db.close()
                else:super().load(initialize)
                print('Legacy private state restored for migration',flush=True)
        def checkpoint(self,queue):
            memory=MemoryGit(self.real,self.snapshot_files or {})
            previous=(dict(self.known),self.head,self.tree)
            if self.snapshot_files is None:self.known={}
            self.client=memory
            try:
                super().checkpoint(queue)
                raw=pack(memory.files)
                asset=self.store.upload('state-'+str(time.time_ns()),raw)
                self.snapshot_files=dict(memory.files)
                try:
                    status=json.loads(memory.files.get('bundles/run-status.json',b'{}'))
                    diagnostic=json.loads(memory.files.get('bundles/refill-diagnostics.json',b'{}'))
                    status['snapshot_asset_id']=asset['id']
                    status['recent_failures']=diagnostic.get('recent_failures',[])[:8]
                    status['budgets']=diagnostic.get('budgets',{})
                    body=json.dumps(status,ensure_ascii=False)
                    if len(body.encode())<110000:self.store.request('PATCH',f"/releases/{self.store.get()['id']}",{'body':body})
                except (ValueError,requests.RequestException):print('Private status summary update deferred',flush=True)
                print(json.dumps({'checkpoint':'verified','asset_id':asset['id'],'bytes':len(raw)}),flush=True)
            except BaseException:
                self.known,self.head,self.tree=previous;raise
            finally:self.client=self.real
            # Only prune replaceable operational backups, never archived evidence.
            assets=sorted([a for a in self.store.assets() if re.fullmatch(r'state-[0-9]+-[0-9a-f]{64}\.zip',a['name']) and a['state']=='uploaded'],key=lambda a:a['id'],reverse=True)
            for old in assets[3:]:
                try:self.store.request('DELETE',f"/releases/assets/{old['id']}")
                except (ValueError,requests.RequestException):print('Snapshot retention cleanup will retry next checkpoint',flush=True);break
        def archive_inactive(self,queue):
            from europa.core import bundle_snapshot,now
            cutoff=datetime.now(timezone.utc)-timedelta(hours=24);done=[]
            for record in queue.db.execute("SELECT id FROM stories WHERE bundle IS NOT NULL AND fixture=0 AND state IN ('rejected','filtered','published')").fetchall():
                row=queue.get(record['id'])
                if queue.db.execute("SELECT 1 FROM platform_publications WHERE story=? AND state IN ('publishing','submitted','uncertain')",(row['id'],)).fetchone():continue
                manifest,contents=bundle_snapshot(row,allow_legacy=True)
                if datetime.fromisoformat(manifest['created_at'])>cutoff:continue
                archive=Store(self.real,'europa-evidence-'+now()[:7]);asset=archive.upload('bundle-'+row['id']+'-'+row['revision'],pack(contents))
                audit={'release':archive.tag,'asset_id':asset['id'],'name':asset['name'],'revision':row['revision'],'archived_at':now()}
                with queue.db:
                    queue.db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',('archived-bundle:'+row['id']+':'+row['revision'],json.dumps(audit)))
                    queue.db.execute('UPDATE stories SET bundle=NULL WHERE id=?',(row['id'],));queue.event(row['id'],'archived:'+row['revision'],'private-release-archive')
                done.append(row['id'])
            return done
    cloud.GitHubState=ReleaseState

if __name__=='__main__':
    import runpy,sys
    sys.path.insert(0,str(Path.cwd()));install()
    try:runpy.run_path('tools/run_cloud.py',run_name='__main__')
    finally:
        report=Path('data/automation-report.json')
        if report.exists():
            result=json.loads(report.read_text());delivery=result.get('telegram_delivery',{})
            print(json.dumps({'result_ok':result.get('ok'),'delivered_count':len(delivery.get('delivered',[])),'remaining_ready':delivery.get('remaining_ready')}),flush=True)
