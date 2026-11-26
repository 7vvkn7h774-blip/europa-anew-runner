"""Copy current application source to fresh private storage without old Git history."""
import os,subprocess,tempfile,io,zipfile,base64
from pathlib import Path
import requests
TARGET='7vvkn7h774-blip/europa-anew-runtime'
token=os.environ['STATE_GITHUB_TOKEN']
with requests.Session() as session:
    session.trust_env=False
    r=session.get('https://api.github.com/repos/'+TARGET,headers={'Authorization':'Bearer '+token},timeout=30)
    if r.status_code!=200 or r.json().get('private') is not True:raise SystemExit('Migration requires verified private repository access')
env=dict(os.environ)
env.update(GIT_CONFIG_COUNT='1',GIT_CONFIG_KEY_0='http.https://github.com/.extraheader',GIT_CONFIG_VALUE_0='AUTHORIZATION: basic '+base64.b64encode(('x-access-token:'+token).encode()).decode())
def git(args,cwd):
    p=subprocess.run(['git',*args],cwd=cwd,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode:raise SystemExit('Private source migration Git operation failed; no credentials printed')
    return p.stdout
with tempfile.TemporaryDirectory() as tmp:
    git(['clone','--depth=1','https://github.com/'+TARGET+'.git',tmp],Path.cwd())
    root=Path(tmp)
    marker=root/'SOURCE-MIGRATION.txt'
    if marker.exists():
        print('Application source migration already present');raise SystemExit(0)
    archive=subprocess.check_output(['git','archive','--format=zip','HEAD'])
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        for entry in z.infolist():
            p=Path(entry.filename)
            if p.is_absolute() or '..' in p.parts or '.git' in p.parts:raise SystemExit('Invalid source archive')
            if entry.is_dir():continue
            # Schedules stay exclusively in the existing public runner.
            if p.parts[:2]==('.github','workflows'):p=Path('workflow-templates')/p.name
            out=root/p;out.parent.mkdir(parents=True,exist_ok=True);out.write_bytes(z.read(entry))
    marker.write_text('Copied current application source without database Git history. Historical evidence remains in 7vvkn7h774-blip/europa-anew. Operational queue uses bounded private release snapshots. Schedules remain in europa-anew-runner.\n')
    git(['config','user.name','Europa Anew automation'],root);git(['config','user.email','europa-automation@users.noreply.github.com'],root)
    git(['add','.'],root);git(['commit','-m','Migrate current source without unbounded state history'],root);git(['push','origin','HEAD:main'],root)
    print('Private application source migrated successfully')
