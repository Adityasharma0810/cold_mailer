import json,httpx,hashlib,zipfile,pathlib,concurrent.futures
def fetch(a):
 name=a['name']
 dest=pathlib.Path('.cache')/name
 if not dest.exists() or dest.stat().st_size!=a['size']:
    with httpx.stream('GET',a['browser_download_url'],follow_redirects=True,timeout=120) as r:
        print(name,r.status_code,flush=True)
        r.raise_for_status()
        with dest.open('wb') as f:
            for block in r.iter_bytes(1024*512):f.write(block)
 with dest.open('rb') as f: assert 'sha256:'+hashlib.file_digest(f,'sha256').hexdigest()==a['digest']
 target=pathlib.Path('build/bin')/('llama-cpu' if 'cpu' in name else 'llama-cuda')
 target.mkdir(parents=True,exist_ok=True)
 with zipfile.ZipFile(dest) as z:
    for member in z.namelist():
        base=pathlib.Path(member).name
        if base.endswith('.dll') or base=='llama-server.exe' or base.startswith('LICENSE'):
            (target/base).write_bytes(z.read(member))
 print('verified',name,flush=True)
with concurrent.futures.ThreadPoolExecutor(3) as pool:
 list(pool.map(fetch,[a for a in json.load(open('runtime-lock.json')) if 'win-cpu-x64' in a['name'] or 'win-cuda-12.4-x64' in a['name']]))

