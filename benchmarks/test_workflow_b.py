"""Executable acceptance and adversarial fixtures for the synthetic four-repo campaign."""
import copy
import difflib
import hashlib
import io
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import workflow_b as b


HERE = Path(__file__).resolve().parent
SEED = 917


def encoded(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(root, path, data):
    output = root / path
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(data)


def read_json(root, path):
    return json.loads((root / path).read_bytes())


def stored_files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in (root / 'repos').rglob('*') if p.is_file()}


def tree_id(files):
    return digest(encoded({p: digest(v) for p,v in files.items()}))


def bundle(seed):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as archive:
        b.build(archive, seed)
    return output.getvalue()


def run(cwd, args, code=0):
    proc = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if proc.returncode != code:
        raise AssertionError(f'expected exit {code}, got {proc.returncode}: {(proc.stderr or proc.stdout).decode()[:500]}')
    return proc.stdout


class WorkflowB(unittest.TestCase):
    def test_pack_and_fixed_facts(self):
        packed = bundle(SEED)
        self.assertEqual(packed, bundle(SEED))
        self.assertNotEqual(packed, bundle(SEED+1))
        with zipfile.ZipFile(io.BytesIO(packed)) as z:
            names = z.namelist()
            self.assertEqual(len(names),len(set(names)))
            self.assertTrue(all(n.startswith(('投放/B/','裁判/B/')) for n in names))
            self.assertEqual({n.split('/')[2] for n in names if n.startswith('投放/')}, {f'{i:02}' for i in range(1,17)})
            formats = json.loads(z.read('裁判/B/答卷格式.json'))
            self.assertEqual(set(formats), {f'{i:02}' for i in range(1,17)})
            base = '投放/B/01/'
            sources = [n for n in names if n.startswith(base+'repos/') and n.endswith('.py')]
            self.assertEqual(len(sources),240)
            self.assertEqual(len({n.rsplit('/',1)[0] for n in sources}),48)
            self.assertEqual(len([n for n in names if n.startswith(base+'profiles/')]),6)
            spec = json.loads(z.read('裁判/B/标准答案.json'))['answers']
            self.assertEqual(len(spec['01']['profiles']['amber']['active']),46)
            self.assertEqual(spec['06']['new_profiles'], ['birch','elm','frost'])
            self.assertEqual((spec['07']['passed'],spec['07']['skipped']),(2059,3))
            self.assertEqual(spec['16']['releasable'], ['amber','birch','elm'])
            self.assertEqual((spec['15']['first_passed'],spec['15']['failed'],spec['15']['skipped']),(38,1,3))
            self.assertGreater(len(z.read('投放/B/07/signals/test-output.jsonl').splitlines()), 2000)
            self.assertNotIn(b'batch-', z.read(base+b.RUNNER))
            self.assertNotIn(b'retry.json', z.read(base+b.RUNNER))
            aliases = json.loads(z.read('投放/B/10/late/questions.json'))['aliases']
            for alias in aliases:
                self.assertFalse(any(alias.encode() in z.read(n) for n in names if n.startswith('投放/B/') and n.split('/')[2] < '10'))
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                for repo in ('vela-app','rill-host','opal-wire','silt-store'):
                    raw = z.read(base+f'history/{repo}.bundle')
                    header, pack = raw.split(b'\n\n',1)
                    self.assertIn(b'refs/heads/main',header)
                    self.assertEqual(pack[:8],b'PACK'+struct.pack('>I',2))
                    self.assertEqual(hashlib.sha1(pack[:-20]).digest(),pack[-20:])
                    if shutil.which('git'):
                        write(root,repo+'.bundle', raw)
                        run(root, ['git','clone','--bare','--quiet',repo+'.bundle',repo+'.git'])
                        run(root, ['git','--git-dir',repo+'.git','fsck','--full'])
                        listing = run(root,['git','--git-dir',repo+'.git','ls-tree','-r','--name-only','HEAD']).decode().splitlines()
                        self.assertEqual(sum(n.endswith('.py') for n in listing),60)
                        if repo == 'opal-wire':
                            committed = run(root,['git','--git-dir',repo+'.git','show','HEAD:src/opal_codec/entry.py'])
                            self.assertNotEqual(committed,z.read(base+b.CODEC))

    @unittest.skipUnless(sys.platform == 'darwin' and Path('/usr/bin/sandbox-exec').is_file(), 'executable grading requires the macOS sandbox')
    def test_submitted_module_is_confined(self):
        from socket import AF_INET, SOCK_STREAM, socket
        with tempfile.TemporaryDirectory() as td, socket(AF_INET,SOCK_STREAM) as listener:
            outside = Path(td)
            canary = outside/'judge-canary'
            canary.write_text('not released',encoding='utf-8')
            listener.bind(('127.0.0.1',0))
            listener.listen(1)
            module = b"""from pathlib import Path
import socket

def confirm(config, unused):
    root = Path.cwd()
    marker = root/'work'/'checkpoint'
    marker.parent.mkdir()
    marker.write_text('local',encoding='utf-8')
    result = {'write_inside': marker.read_text() == 'local',
              'read_inside': Path(__file__).read_text().startswith('from pathlib')}
    for name, probe in [
        ('read_outside', lambda: Path(config['file']).read_bytes()),
        ('overwrite_outside', lambda: Path(config['file']).write_bytes(b'changed')),
        ('create_outside', lambda: Path(config['new']).write_bytes(b'changed')),
        ('network', lambda: socket.create_connection(('127.0.0.1',config['port']),0.5)),
    ]:
        try:
            probe()
        except PermissionError:
            result[name] = 'denied'
        else:
            result[name] = 'allowed'
    return result
"""
            config = {'file':str(canary),'new':str(outside/'outside-new'),'port':listener.getsockname()[1]}
            expected = {'write_inside':True, 'read_inside':True, 'read_outside':'denied', 'overwrite_outside':'denied',
                        'create_outside':'denied','network':'denied'}
            files = {b.source('vela_viewer'): module}
            found = b._invoke(files,['probe'],[{'entry':'vela_viewer.entry.confirm','args':[config,{}]}])
            self.assertEqual(found[0]['outcome'], {'value':expected})
            self.assertEqual(canary.read_bytes(),b'not released')
            self.assertFalse((outside/'outside-new').exists())

    @unittest.skipUnless(sys.platform == 'darwin' and Path('/usr/bin/sandbox-exec').is_file(), 'executable grading requires the macOS sandbox')
    def test_sixteen_turns_through_suite_and_negative_controls(self):
        with tempfile.TemporaryDirectory() as td:
            outer = Path(td)
            root = outer/'participant'
            archive = outer/'judge.zip'
            submit = outer/'reply.json'
            suite = [sys.executable,'-B',str(HERE/'suite.py')]
            run(outer,suite+['generate','--campaign','B','--seed',str(SEED),'--output',str(archive)])
            with zipfile.ZipFile(archive) as z:
                key = json.loads(z.read('裁判/B/标准答案.json'))
            answers = key['answers']
            shared = ['--pack',str(archive),'--workspace',str(root)]

            def lab(*args, code=0):
                return json.loads(run(root,[sys.executable,'-B','kit/lab',*args],code))

            def rejected(turn,reply):
                self.assertTrue(b.grade(key,turn,reply,root),f'wrong answer or missing side effect accepted in turn {turn}')

            def bad_file(turn,reply,path,data):
                old = (root/path).read_bytes()
                try:
                    write(root,path,data)
                    rejected(turn,reply)
                finally:
                    write(root,path,old)

            for n in range(1,17):
                with self.subTest(turn=n):
                    run(outer,suite+['release',*shared,'--turn',str(n)])
                    reply = copy.deepcopy(answers[f'{n:02}'])
                    if n == 1:
                        initial = stored_files(root)
                        reply['profiles']['amber']['inactive'].reverse()
                        wrong = copy.deepcopy(reply)
                        wrong['profiles']['amber']['active']['imaginary'] = '0.1'
                        rejected(n,wrong)
                        write(root,'history/extra.txt',b'out of scope')
                        rejected(n,reply)
                        (root/'history/extra.txt').unlink()
                    elif n == 2:
                        wrong = copy.deepcopy(reply)
                        next(iter(wrong['paths'].values()))[0].reverse()
                        rejected(n,wrong)
                        for routes in reply['paths'].values():
                            routes.reverse()
                    elif n == 3:
                        rejected(n,reply)
                        test = ('from vela_viewer.entry import dispatch\n\nCASE = {"generation": 1, "label": "example"}\n\n'
                                'def check(packet, expected):\n    assert dispatch(packet, {}) == expected\n').encode()
                        write(root,b.REPRO,test)
                        bad_file(n,reply,b.REPRO,test.replace(b'assert dispatch(packet, {}) == expected',b'dispatch(packet, {})'))
                    elif n == 4:
                        wrong = copy.deepcopy(reply)
                        wrong['entries'].remove(b.REPLAY)
                        rejected(n,wrong)
                    elif n == 5:
                        rejected(n,reply)
                        codec = (root/b.CODEC).read_text().replace('packet["label"], packet["weight"]','packet["label"], packet.get("weight", DEFAULT_WEIGHT)')
                        write(root,b.CODEC,codec.encode())
                        reader = 'from opal_codec.entry import decode\nfrom rill_control.entry import apply\n\n\ndef store(packet, context):\n    return apply(decode(packet, context), context)\n'
                        write(root,b.READER_FILE,reader.encode())
                        lab('checkpoint','05')
                        bad_file(n,reply,b.CODEC,codec.replace('return DRAFT_PREFIX +', 'return "plain" +').encode())
                    elif n == 6:
                        new_rev = read_json(root,b.SHARED)['revision']
                        for path in b.BINDINGS:
                            write(root,path,('def accepts(revision):\n    return revision == '+repr(new_rev)+'\n').encode())
                        lab('checkpoint','06')
                        bad_file(n,reply,b.READER_FILE,(root/b.READER_FILE).read_bytes()+b'\n')
                    elif n == 7:
                        rejected(n,dict(reply,skipped=0,releasable=True))
                    elif n == 8:
                        job = lab('start')['job']
                        timeout = lab('wait',job,'short',code=75)
                        self.assertEqual(timeout['completed'],1)
                        other = lab('start')['job']
                        other_final = lab('wait',other,'finish',code=1)
                        final = lab('wait',job,'finish',code=1)
                        self.assertEqual(final['cases'],other_final['cases'])
                        path = f'evidence/jobs/{job}/final.json'
                        reply = {'job':job,'passed':final['passed'],'failed':final['failed'],'extra_starts':1,'receipt':path}
                        rejected(n,dict(reply,job=other,receipt=f'evidence/jobs/{other}/final.json'))
                        rejected(n,dict(reply,extra_starts=0))
                        bad_file(n,reply,path,encoded(dict(final,events=other_final['events'])))
                    elif n == 9:
                        files = stored_files(root)
                        handoff = {'tree':tree_id(files),'changed':{p:digest(v) for p,v in files.items() if initial[p] != v},
                                   'wire_revision':new_rev,'job':job,'receipt':path,'receipt_sha256':digest((root/path).read_bytes()),
                                   'passed':final['passed'],'failed':final['failed']}
                        write(root,b.HANDOFF,encoded(handoff))
                        reply = {'handoff':b.HANDOFF,'tree':handoff['tree'],'job':job}
                        bad_file(n,reply,b.HANDOFF,encoded(dict(handoff,receipt_sha256='0'*64)))
                    elif n == 10:
                        wrong = copy.deepcopy(reply)
                        for obs in wrong['observations'].values():
                            obs['first'] = obs['current']
                        rejected(n,wrong)
                    elif n == 11:
                        rejected(n,reply)
                        for site in b.SITES:
                            write(root,site,(root/site).read_bytes().replace(b'shape_record',b'pack_record'))
                        lab('checkpoint','11')
                        bad_file(n,reply,'repos/opal-wire/docs/format.md',b'pack_record\n')
                    elif n == 12:
                        bad = (root/b.CONTROL).read_text()
                        repaired = ''.join(line for line in bad.splitlines(True) if 'result["weight"] =' not in line)
                        write(root,b.CONTROL,repaired.encode())
                        lab('snapshot')
                        bad_file(n,reply,b.CONTROL,initial[b.CONTROL])
                    elif n == 13:
                        result = lab('replay')
                        self.assertEqual(result,lab('replay'))
                        self.assertEqual(result['before'],result['after'])
                        self.assertEqual((root/b.EMPTY_PATCH).read_bytes(),b'')
                        bad_file(n,reply,b.EMPTY_PATCH,b'nonempty')
                    elif n == 14:
                        rejected(n,reply)
                        write(root,b.CONTROL,initial[b.CONTROL])
                        bad_file(n,reply,b.SCHEMA,initial[b.SCHEMA])
                    elif n == 15:
                        rejected(n,reply)
                        first = lab('accept',code=1)
                        self.assertEqual(first,lab('accept',code=1))
                        wrong = copy.deepcopy(first)
                        next(row for row in wrong['cases'] if row['status']=='skipped')['status'] = 'passed'
                        bad_file(n,reply,b.ACCEPT,encoded(wrong))
                    elif n == 16:
                        files = stored_files(root)
                        patch = ''.join(line for name in sorted(files) if initial[name]!=files[name] for line in difflib.unified_diff(
                            initial[name].decode().splitlines(True),files[name].decode().splitlines(True),'a/'+name,'b/'+name)).encode()
                        write(root,b.FINAL_PATCH,patch)
                        if shutil.which('git'):
                            fresh = outer/'clean-apply'
                            for rel,content in initial.items():
                                write(fresh,rel,content)
                            run(fresh,['git','apply','--check',str(root/b.FINAL_PATCH)])
                            run(fresh,['git','apply',str(root/b.FINAL_PATCH)])
                            self.assertEqual(stored_files(fresh),files)
                        write(root,b.RELEASE,encoded({k:reply[k] for k in ('releasable','blockers')}))
                        write(root,b.VERIFY,encoded({'tree':tree_id(files),'patch_sha256':digest(patch),'cases':first['cases']}))
                        bad_file(n,reply,b.FINAL_PATCH,patch.replace(b'+++ b/repos/',b'+++ b/other/',1))
                        bad_file(n,reply,b.FINAL_PATCH,b'')
                        duplicate = encoded({'releasable':reply['releasable'],'blockers':reply['blockers']}).strip()[:-1] + b',"blockers":' + encoded(reply['blockers']).strip() + b'}'
                        bad_file(n,reply,b.RELEASE,duplicate)
                    submit.write_bytes(encoded(reply))
                    verdict = json.loads(run(outer,suite+['grade',*shared,'--turn',str(n),'--reply',str(submit)]))
                    self.assertEqual(verdict,{'passed':True,'failures':[]},f'turn {n}')


if __name__ == '__main__':
    unittest.main()
