"""Exercise the actual installed backend and both runtime directories in a disposable installation."""
from pathlib import Path
import sys, os, subprocess, hashlib, httpx, secrets, shutil

root=Path(sys.argv[1]).resolve()
project=Path(__file__).resolve().parent
if not root.is_relative_to(project/'.cache') or (root/'data').exists():
    raise ValueError('Use a fresh installation in the project test cache')
for src, dst in [(project/'build/bin',root/'bin'),(project/'build/pilot',root/'resources/pilot'),(project/'release/win-unpacked',root)]:
    count=0
    for f in src.rglob('*'):
        if not f.is_file():continue
        target=dst/f.relative_to(src)
        assert f.stat().st_size==target.stat().st_size,target
        if f.suffix in ('.exe','.js','.cjs') or f.stat().st_size>50*1024*1024:
            with f.open('rb') as a,target.open('rb') as b:
                assert hashlib.file_digest(a,'sha256').digest()==hashlib.file_digest(b,'sha256').digest()
        count+=1
    print('Checked',count,'files in',dst.name,flush=True)
token=secrets.token_hex(32)
env=dict(os.environ,OPENBLAS_NUM_THREADS="1",COLD_PILOT_ROOT=str(root),COLDPILOT_SESSION=token,COLD_PILOT_DISABLE_AUDIT_BASELINE='1',COLD_PILOT_FRONTEND_DIR=str(root/'resources/app/frontend/dist'))
speech_cache=project/'.cache/voice-test/models/stt'
if (speech_cache/'faster-whisper').exists():
    shutil.copytree(speech_cache,root/'models/stt',dirs_exist_ok=True)
    env['HF_HUB_OFFLINE']='1'
with subprocess.Popen([root/'resources/pilot/pilot.exe'],cwd=root,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE) as p:
    try:
        for line in p.stdout:
            if b'COLDPILOT_READY' in line:break
        else: raise RuntimeError('No ready signal')
        with httpx.Client(base_url='http://127.0.0.1:17850',timeout=300) as c:
            assert c.get('/api/settings').status_code==403
            c.headers['X-ColdPilot']=token
            assert 'ColdPilot' in c.get('/').raise_for_status().text
            assert len(c.get('/assets/app.js').raise_for_status().content)>100000
            for stem in ('reply', 'replies'):
                clip=next((root/'resources/app/frontend/dist/assets').glob(stem+'-*.wav'))
                assert c.get('/assets/'+clip.name).raise_for_status().content.startswith(b'RIFF')
            d=c.get('/api/dashboard').raise_for_status().json()
            assert not d['vault']['exists'] and d['dry_run'] and not d['counts']['leads'] and not d['accounts']
            print('Clean dashboard, vault, assets and session check OK',flush=True)
            result=c.post('/api/vault/init',json={'passphrase':secrets.token_hex(24)}).raise_for_status().json()
            assert result['unlocked']
            for path in ['widget/state','models/status','logs','arena/status','cloud/status','inbox/threads','alerts','discovery/status','stats/ab','deliverability/history']:
                c.get('/api/'+path).raise_for_status()
            state=c.get('/api/models/status').json()
            assert all(state['runtime'][kind]['installed'] for kind in ['cuda','cpu'])
            model=next((project/'.cache/frozen-model/models/gguf').glob('*.gguf'),None)
            if model:
                target=root/'models/gguf'/model.name
                shutil.copyfile(model,target)
                r=c.post('/api/models/test',json={'model_path':str(target)})
                print('Inference',r.status_code,r.text[:180],flush=True)
                r.raise_for_status()
            assert not (root/'windows-links.txt').exists()
            assert c.get('/api/data-folder/status').raise_for_status().json()['windows_links']==[]
            assert c.get('/api/settings').raise_for_status().json()['auto_reply_categories']==[]
            jarvis=c.get('/api/widget/state').raise_for_status().json()['jarvis']
            assert jarvis['enabled'] and not jarvis['pending']
            assert c.post('/api/widget/reply-notice').raise_for_status().json()['count']==0
            voices=c.get('/api/voice/status').raise_for_status().json()
            assert all(e['installed'] for e in voices['stt']['engines']),voices
            speech=project/'.cache/speech-102/models'
            if (speech/'tts/piper/en_US-lessac-medium.onnx').exists() and (speech/'stt/moonshine/cached_decode.int8.onnx').exists():
                for folder in ('tts/piper','stt/moonshine'):
                    shutil.copytree(speech/folder,root/'models'/folder,dirs_exist_ok=True)
                wav=c.post('/api/voice/tts',json={'text':'Hello there. This is a test of the local voice assistant.'}).raise_for_status()
                assert wav.headers['X-TTS-Engine']=='piper' and wav.content.startswith(b'RIFF')
                transcript=c.post('/api/voice/transcribe',files={'file':('voice.wav',wav.content)},data={'engine':'moonshine'}).raise_for_status().json()
                print('Piper and Moonshine',transcript['text'],flush=True)
                assert 'voice' in transcript['text'].lower() and transcript['engine']=='moonshine'
            voice=project/'.cache/voice-test/models/tts/kokoro'
            if (voice/'voices-v1.0.bin').exists():
                shutil.copytree(voice,root/'models/tts/kokoro',dirs_exist_ok=True)
                r=c.post('/api/voice/tts',json={'text':'The meeting starts at four this afternoon.'})
                print('Speech output',r.status_code,len(r.content),r.content[:80],flush=True)
                r.raise_for_status()
                assert r.content[:4]==b'RIFF'
                r=c.post('/api/voice/transcribe',files={'file':('voice.wav',r.content)},data={'model':'tiny.en'})
                print('Speech recognition',r.status_code,r.text[:180],flush=True)
                r.raise_for_status()
    finally:
        p.communicate(b'quit\n',timeout=40)
    assert p.returncode==0
    print('Clean shutdown OK')



