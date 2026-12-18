import subprocess,os,pathlib,httpx,sys
root=pathlib.Path('.cache/frozen-test').resolve()
root.mkdir(exist_ok=True)
with subprocess.Popen([sys.argv[1]],env=dict(os.environ,COLD_PILOT_ROOT=str(root),COLD_PILOT_NO_BACKGROUND='1',COLD_PILOT_DISABLE_AUDIT_BASELINE='1',COLDPILOT_SESSION='testtoken'),stdin=subprocess.PIPE,stdout=subprocess.PIPE) as p:
 try:
    for line in p.stdout:
        if b'COLDPILOT_READY' in line:break
    else:raise RuntimeError('failed startup')
    with httpx.Client(base_url='http://127.0.0.1:17850/api/',timeout=60) as c:
        assert c.get('settings').status_code==403
        c.headers['X-ColdPilot']='testtoken'
        for path in 'health dashboard settings voice/status accounts models/status leads arena/status cloud/status inbox/threads alerts logs discovery/status widget/state stats/ab deliverability/history'.split():
            r=c.get(path)
            print(path,r.status_code,r.text[:350] if r.status_code!=200 or path=='voice/status' else '',flush=True)
            r.raise_for_status()
        r=c.post('assistant/message',json={'text':'Did I get any replies?','use_llm':False})
        print(r.status_code,r.text[:160])
        r.raise_for_status()
 finally:
    p.communicate(b'quit\n',timeout=30)
