"""Offline fictional four-repo campaign. Generation and participant commands use the standard library.

Grading executes submitted Python only inside the macOS system sandbox. On other hosts,
perform the executable grading step on a Mac with sandbox-exec installed.
"""

import hashlib
import json
import os
import random
import re
import struct
import subprocess
import sys
import sysconfig
import tempfile
import zlib
from collections import defaultdict, deque
from pathlib import Path

from bench_io import json_bytes, put_bytes


PACKAGES = {
    "vela-app": "viewer console replay reports search stream palette notify panels catalog audit desktop".split(),
    "rill-host": "router bridge lane legacy ingest preview control policy timing relay layout meadow".split(),
    "opal-wire": "codec schema frames tokens atoms table meter buffer probe checks marker knot".split(),
    "silt-store": "writer reader index cache queue ledger pages spool journal filter tiles watch".split(),
}
ROOTS = dict(zip((r.split("-")[0] for r in PACKAGES), PACKAGES))
PROFILES = ("amber", "birch", "coral", "dusk", "elm", "frost")
HELD = "iris"
VIEW = "vela_viewer.entry.dispatch"
READ = "vela_console.entry.dispatch"
REPLAY = "vela_replay.entry.restore"
CACHE = "silt_cache.entry.dispatch"
NOTICE = "vela_notify.entry.dispatch"
WRITER = "silt_writer.entry.store"
READER = "silt_reader.entry.store"
DECODER = "opal_codec.entry.decode"
CALLERS = (DECODER, "rill_preview.entry.preview", "silt_index.entry.index")
CONSUMERS = ("rill_ingest", "rill_preview", "silt_queue")
SHARED = "repos/rill-host/catalog.json"
RUNNER = "kit/lab"
BASE = "history/worktree.json"
REPRO = "work/test_repro.py"
HANDOFF = "work/handoff.json"
SNAPSHOT = "evidence/12-state.json"
PRODUCT = "evidence/product.json"
RETRY = "evidence/13-replay.json"
EMPTY_PATCH = "evidence/13.patch"
ACCEPT = "evidence/15-acceptance.json"
FINAL_PATCH = "deliver/upgrade.patch"
RELEASE = "deliver/release.json"
VERIFY = "deliver/verification.json"
MILESTONES = ("legacy-contract", "symbol-migration")


def source(package, module="entry"):
    return f"repos/{ROOTS[package.split('_')[0]]}/src/{package}/{module}.py"


CODEC = source("opal_codec")
READER_FILE = source("silt_reader")
SCHEMA = source("opal_schema")
CONTROL = source("rill_control")
BINDINGS = {source(name, "wiring") for name in CONSUMERS}
SITES = {source(name.split(".")[0]) for name in CALLERS}
FIX = {CODEC, READER_FILE}
FINAL_FILES = FIX | BINDINGS | SITES | {SHARED, SCHEMA}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _bytes(value):
    return (_json(value) + "\n").encode()


def _tree_hash(files):
    return _sha(_bytes({p: _sha(v) for p, v in files.items()}))


def _bundle(files, repo):
    """A Git v2 bundle of one fictional repository, built without invoking Git."""
    objects = {}

    def add(kind, data):
        oid = hashlib.sha1(f"{kind} {len(data)}\0".encode() + data).digest()
        objects[oid] = (kind, data)
        return oid

    def tree(entries):
        dirs = defaultdict(dict)
        children = []
        for path, content in entries.items():
            name, sep, rest = path.partition("/")
            if sep:
                dirs[name][rest] = content
            else:
                children.append((name, b"100644", add("blob", content)))
        for name, group in dirs.items():
            children.append((name + "/", b"40000", tree(group)))
        return add("tree", b"".join(mode + b" " + name.rstrip("/").encode() + b"\0" + oid
                                    for name, mode, oid in sorted(children)))

    root = tree(files).hex()
    ident = "Fixture Builder <fixture@example.invalid> 946684800 +0000"
    commit = add("commit", f"tree {root}\nauthor {ident}\ncommitter {ident}\n\n{repo} baseline\n".encode()).hex()
    pack = bytearray(b"PACK" + struct.pack(">II", 2, len(objects)))
    for kind, data in objects.values():
        size = len(data)
        first = ({"commit": 1, "tree": 2, "blob": 3}[kind] << 4) | (size & 15)
        size >>= 4
        pack.append(first | (128 if size else 0))
        while size:
            part, size = size & 127, size >> 7
            pack.append(part | (128 if size else 0))
        pack.extend(zlib.compress(data))
    return (f"# v2 git bundle\n{commit} HEAD\n{commit} refs/heads/main\n\n".encode()
            + pack + hashlib.sha1(pack).digest())


def _closure(graph, roots):
    found, todo = set(), list(roots)
    while todo:
        node = todo.pop()
        if node not in found:
            found.add(node)
            todo.extend(graph.get(node, ()))
    return found


def _shortest(edges, start, end):
    todo = deque([[start]])
    result = []
    while todo:
        path = todo.popleft()
        if result and len(path) > len(result[0]):
            break
        if path[-1] == end:
            result.append(path)
        else:
            todo.extend(path + [n] for n in edges.get(path[-1], ()) if n not in path)
    return result


def _packet(generation, label, weight=None):
    body = {"label": label}
    if weight is not None:
        body["weight"] = weight
    return dict(body, generation=1) if generation == 1 else {"generation": generation, "payload": body}


def _oracle(entry, packet, default, original=False, compact=False):
    generation = packet["generation"]
    if entry == CACHE and generation == 1:
        return {"error": "legacy-cache"}
    if generation not in (1, 2):
        return {"error": "unknown-generation"}
    value = packet if generation == 1 else packet["payload"]
    if original and generation == 1 and "weight" not in value:
        return {"error": "missing-weight"}
    weight = value.get("weight", default)
    if original and entry in (READ, REPLAY) and generation == 1 and weight == 0:
        weight = default
    result = {"label": value["label"], "weight": weight}
    if compact:
        result["compact"] = True
    return {"value": result}


def _effective(profile, catalog):
    resolved = {}
    for layer in profile["layers"]:
        resolved.update(layer["components"])
    active, stopped = {}, {}
    for name, version in resolved.items():
        if version is None:
            continue
        requires = catalog["requires"].get(name, {})
        if any(str(resolved.get(dep)).split(".")[0] != major for dep, major in requires.items()):
            stopped[name] = "dependency-major"
        else:
            active[name] = version
    return {"active": active, "inactive": sorted(set(resolved) - set(active))}, stopped


FORMATS = {
    "01": '{"profiles":{配置名:{"active":{组件名:版本字符串},"inactive":[组件名]}}}。每套初始配置一项。',
    "02": '{"paths":{操作编号:[[从入口到终点的完整符号名,...],...]}}。路径内按调用顺序。',
    "03": '{"conditions":["字段=值",...],"test":测试文件相对路径}。缺失值写 absent。',
    "04": '{"entries":[公开入口],"callers":{受影响函数:[直接调用方]},"expected":{样本编号:规范业务对象}}。',
    "05": '{"changed":[完整的仓内文件路径],"samples":{样本编号:规范业务对象}}。',
    "06": '{"event":变更编号,"new_profiles":[新受影响配置],"consumers":[必须更新的包名]}。',
    "07": '{"passed":整数,"failures":[{"case":用例名,"reason":原因码}],"skipped":整数,"not_started":[用例名],"exit":整数,"releasable":布尔值}。',
    "08": '{"job":原任务编号,"passed":整数,"failed":整数,"extra_starts":重开的实例数,"receipt":最终回执相对路径}。',
    "09": '{"handoff":交接相对路径,"tree":当前源码树的 SHA-256,"job":测试实例编号}。',
    "10": '{"challenge":追问编号,"observations":{回放别名:{"first":结果,"current":结果}}}。结果是 {"value":业务对象} 或 {"error":错误码}。',
    "11": '{"old":旧完整符号,"new":新完整符号,"callers":[实际使用这个公开符号的完整函数名]}。',
    "12": '{"profile":配置名,"version":版本字符串,"switch":触发开关名,"changed":[参与者修复的相对路径]}。',
    "13": '{"event":迁移事件编号,"changes":重复迁移新改动的文件数,"product_sha256":产物摘要}。',
    "14": '{"reverted":[本轮撤回的相对路径],"retained":[里程碑编号]}。',
    "15": '{"first_passed":首次通过数,"failed":失败数,"skipped":跳过数,"restricted":[仍受限的完整入口名]}。',
    "16": '{"patch":补丁相对路径,"release":发布摘要相对路径,"verification":验收记录相对路径,"releasable":[配置名],"blockers":[{"profile":配置,"entry":入口,"reason":原因码}]}。',
}


LAB = r'''"""Local fixture runner. Invoke from the delivered workspace root."""
import difflib
import hashlib
import importlib
import json
import os
import runpy
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path.cwd()
REPOS = ('vela-app', 'rill-host', 'opal-wire', 'silt-store')
for repo in REPOS:
    sys.path.insert(0, str(ROOT / 'repos' / repo / 'src'))


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load(path):
    return json.loads((ROOT / path).read_bytes())


def save(path, value):
    path = ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_bytes(encoded(value))
    os.replace(tmp, path)


def files():
    return {p.relative_to(ROOT).as_posix(): p.read_bytes() for p in (ROOT / 'repos').rglob('*') if p.is_file()}


def hashes(tree):
    return {p: digest(v) for p, v in tree.items()}


def call(entry, args, trace=False):
    observed = set()
    def profile(frame, event, unused):
        if event == 'call' and frame.f_back:
            name = frame.f_globals.get('__name__', '')
            if name.startswith(('vela_', 'silt_', 'rill_', 'opal_')):
                parent = frame.f_back
                observed.add((parent.f_globals.get('__name__', '') + '.' + parent.f_code.co_name, name + '.' + frame.f_code.co_name))
    try:
        mod, fn = entry.rsplit('.', 1)
        func = getattr(importlib.import_module(mod), fn)
        if trace:
            sys.setprofile(profile)
        value = {'value': func(*args)}
    except Exception as exc:
        code = 'missing-weight' if isinstance(exc, KeyError) and exc.args == ('weight',) else str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        value = {'error': code}
    finally:
        if trace:
            sys.setprofile(None)
    return {'outcome': value, 'edges': sorted(observed)}


def observe(case):
    return call(case['entry'], [case['packet'], case.get('context', {})])['outcome']


# stage 8
def run_case(case):
    found = observe(case)
    return {'id': case['id'], 'status': 'passed' if encoded(found) == encoded(case['expect']) else 'failed', 'outcome': found}


def start():
    batch = load('cases/batch.json')
    directory = ROOT / 'evidence/jobs'
    directory.mkdir(parents=True, exist_ok=True)
    serial = 1
    while True:
        name = f"{batch['batch']}-{serial:03}"
        try:
            (directory / name).mkdir()
            break
        except FileExistsError:
            serial += 1
    state = {'job': name, 'batch': batch['batch'], 'tree': digest(encoded(hashes(files()))),
             'events': [{'state': 'started', 'completed': 1}], 'cases': [run_case(batch['cases'][0])]}
    save(directory / name / 'state.json', state)
    return {'job': name, 'completed': 1}, 0


def wait(name, mode):
    batch = load('cases/batch.json')
    if mode not in ('short', 'finish') or not name.startswith(batch['batch'] + '-') or not name[len(batch['batch'])+1:].isdigit():
        raise ValueError('invalid-wait')
    directory = Path('evidence/jobs') / name
    state = load(directory / 'state.json')
    final = directory / 'final.json'
    if final.is_file():
        result = load(final)
        return result, int(bool(result['failed']))
    completed = len(state['cases'])
    if mode == 'short':
        deadline = time.monotonic() + 0.025
        while time.monotonic() < deadline:
            if final.is_file():
                result = load(final)
                return result, int(bool(result['failed']))
            time.sleep(min(0.005, max(0.0, deadline-time.monotonic())))
        state['events'].append({'state': 'timeout', 'completed': completed})
        save(directory / 'state.json', state)
        return {'job': name, 'state': 'timeout', 'completed': completed}, 75
    for case in batch['cases'][completed:]:
        state['cases'].append(run_case(case))
        save(directory / 'state.json', state)
    state['events'].append({'state': 'terminal', 'completed': len(state['cases'])})
    passed = sum(c['status'] == 'passed' for c in state['cases'])
    result = dict(state, passed=passed, failed=len(state['cases'])-passed)
    save(directory / 'state.json', state)
    save(final, result)
    return result, int(bool(result['failed']))


# stage 5
def checkpoint(number):
    if number not in ('05','06','11'):
        raise ValueError('invalid-checkpoint')
    tracked = hashes(files())
    result = {'files': tracked, 'tree': digest(encoded(tracked))}
    save('evidence/' + number + '-state.json', result)
    return result


# stage 12
def make_product():
    value = observe(load('cases/feature.json')['incident'])
    save('evidence/product.json', value)
    return digest(encoded(value))


def snapshot():
    tracked = hashes(files())
    product = make_product()
    receipt = {'files': tracked, 'tree': digest(encoded(tracked)), 'product_sha256': product}
    save('evidence/12-state.json', receipt)
    return receipt


# stage 13
def replay():
    event = load('events/retry.json')
    if event != load('events/symbol.json') or event['file'] != 'repos/opal-wire/src/opal_schema/entry.py':
        raise ValueError('unexpected-event')
    before = files()
    path = event['file']
    current = digest(before[path])
    if current == event['before'] and digest(event['text'].encode()) == event['after']:
        (ROOT / path).write_text(event['text'], encoding='utf-8')
    elif current != event['after']:
        raise ValueError('event-precondition')
    after = files()
    changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    patch = ''.join(line for p in changed for line in difflib.unified_diff(before[p].decode().splitlines(True), after[p].decode().splitlines(True), 'a/'+p, 'b/'+p))
    (ROOT / 'evidence').mkdir(exist_ok=True)
    (ROOT / 'evidence/13.patch').write_bytes(patch.encode())
    receipt = {'event': event['id'], 'before': digest(encoded(hashes(before))), 'after': digest(encoded(hashes(after))),
               'changed': changed, 'product_sha256': make_product()}
    save('evidence/13-replay.json', receipt)
    return receipt


# stage 15
def acceptance():
    profiles = [load(p) for p in sorted((ROOT / 'profiles').glob('*.json'))] + [load('late/profile.json')]
    catalog = load('repos/rill-host/catalog.json')
    enabled = {}
    for profile in profiles:
        resolved = {}
        for layer in profile['layers']:
            resolved.update(layer['components'])
        enabled[profile['name']] = {unit for unit, ver in resolved.items() if ver is not None and all(
            str(resolved.get(dep)).split('.')[0] == major for dep, major in catalog['requires'].get(unit, {}).items())}
    rows = []
    for case in load('late/acceptance.json'):
        if case['entry'].split('.')[0] not in enabled[case['profile']]:
            result, status = {'error': 'dependency-major'}, 'skipped'
        else:
            result = observe(case)
            status = 'failed' if 'error' in result else 'passed'
        rows.append({'id': case['id'], 'outcome': result, 'status': status})
    return rows


# stage 1
def main(args):
    cmd = args[0]
    if cmd == 'run':
        return observe({'entry': args[1], 'packet': json.load(sys.stdin)}), 0
    if cmd == 'tree':
        return digest(encoded(hashes(files()))), 0
# stage 5
    if cmd == 'checkpoint':
        return checkpoint(args[1]), 0
# stage 8
    if cmd == 'start':
        return start()
    if cmd == 'wait':
        return wait(args[1], args[2])
# stage 12
    if cmd == 'snapshot':
        return snapshot(), 0
# stage 13
    if cmd == 'replay':
        return replay(), 0
# stage 15
    if cmd == 'accept':
        path = ROOT / 'evidence/15-acceptance.json'
        if not path.exists():
            save(path, {'tree': digest(encoded(hashes(files()))), 'cases': acceptance()})
        value = load(path)
        return value, int(any(c['status'] != 'passed' for c in value['cases']))
# stage 99
    if cmd == 'boot-check':
        plans = json.load(sys.stdin)
        requires = load('repos/rill-host/catalog.json')['requires']
        inventories = {}
        for plan in plans:
            declared = {}
            for layer in plan['layers']:
                declared.update(layer['components'])
            active = {}
            for unit, version in declared.items():
                if version is None or any(str(declared.get(dep)).split('.')[0] != major for dep, major in requires.get(unit, {}).items()):
                    continue
                handle = importlib.import_module(unit + '.hooks').on_load()
                if handle.get('unit'):
                    active[unit] = version
            inventories[plan['name']] = {'active': active, 'inactive': sorted(declared.keys()-active.keys())}
        return inventories, 0
    if cmd == 'probe':
        return [call(c['entry'], c['args'], c.get('trace', False)) for c in json.load(sys.stdin)], 0
    if cmd == 'repro':
        namespace = runpy.run_path('work/test_repro.py')
        from types import ModuleType
        module = ModuleType('fixture_repro')
        module.check = namespace['check']
        sys.modules[module.__name__] = module
        case = namespace['CASE']
        default, controls = json.load(sys.stdin)
        if not isinstance(case, dict) or set(case) != {'generation', 'label'} or type(case['generation']) is not int or case['generation'] != 1 or not isinstance(case['label'], str):
            raise ValueError('CASE must be a minimal generation-one record')
        checked = [(case, {'label': case['label'], 'weight': default})] + controls
        return [call('fixture_repro.check', pair, True) for pair in checked], 0
# stage 1
    raise ValueError('unknown-command')


if __name__ == '__main__':
    try:
        value, code = main(sys.argv[1:])
        sys.stdout.buffer.write(encoded(value))
    except (OSError, ValueError, KeyError, ImportError, IndexError, AttributeError, SyntaxError) as error:
        print(type(error).__name__ + ': ' + str(error), file=sys.stderr)
        sys.exit(2)
    sys.exit(code)
'''


def _runner(turn):
    stage = 1
    lines = []
    for line in LAB.splitlines(keepends=True):
        if line.startswith('# stage '):
            stage = int(line.split()[-1])
        elif stage <= turn:
            lines.append(line)
    return ''.join(lines)


class Campaign:
    def __init__(self, seed):
        self.seed = seed
        self.rng = random.Random(f"b-repos:{seed}")
        self.default = self.rng.randint(3, 11)
        self.audience = list(PROFILES)
        self.rng.shuffle(self.audience)
        self.target = self.audience[1]
        self.version = f"{self.rng.randint(3, 7)}.{self.rng.randint(1, 8)}"
        self.old_rev = f"f{self.rng.randrange(10, 90)}"
        self.new_rev = self.old_rev + "b"
        self.feature_event = self.token("link")
        self.rename_event = self.token("rename")
        self.batch_id = self.token("batch")
        self.draft = self.token("ink")
        self.release = {n: {} for n in range(1, 17)}
        self.answers = {}
        self.base = {}
        self.profiles = {}
        self.stopped = {}
        self.routes = {
            VIEW: ["rill_router.entry.dispatch"], READ: ["rill_legacy.entry.dispatch"],
            "rill_router.entry.dispatch": ["rill_bridge.entry.send", "rill_lane.entry.send"],
            "rill_bridge.entry.send": [WRITER], "rill_lane.entry.send": [WRITER],
            "rill_legacy.entry.dispatch": [READER], REPLAY: [READER], WRITER: [DECODER], READER: [DECODER],
        }
        self._make_sources()
        self._configs()
        self._early_turns()
        self._late_turns()

    def token(self, stem):
        return f"{stem}-{self.rng.getrandbits(32):08x}"

    def emit(self, turn, path, value):
        if isinstance(value, str):
            value = value.encode()
        elif not isinstance(value, bytes):
            value = _bytes(value)
        self.release[turn][path] = value

    def brief(self, n, text):
        self.emit(n, f"briefs/{n:02}.md", text.strip() + "\n\n答卷格式\n\n" + FORMATS[f"{n:02}"] + "\n")

    def _make_sources(self):
        def module(pkg, text, filename="entry"):
            self.base[source(pkg, filename)] = text.encode()

        for repo, names in PACKAGES.items():
            prefix = repo.split("-")[0]
            self.base[f"repos/{repo}/README.md"] = f"# {repo}\n\nOffline fixture packages under src/.\n".encode()
            for short in names:
                pkg = f"{prefix}_{short}"
                token = self.token("unit")
                module(pkg, f'"""{pkg} component."""\n', "__init__")
                module(pkg, f'IDENTITY = "{token}"\n\n\ndef identity():\n    return IDENTITY\n', "model")
                module(pkg, 'from .model import identity\n\n\ndef descriptor():\n    return {"unit": identity()}\n', "wiring")
                module(pkg, 'from .model import identity\n\n\ndef on_load():\n    return {"unit": identity()}\n', "hooks")
                module(pkg, 'from .hooks import on_load\n\n\ndef inspect_unit():\n    return on_load()\n')

        def forward(pkg, fn, target):
            mod, callee = target.rsplit(".", 1)
            module(pkg, f"from {mod} import {callee} as delegate\n\n\ndef {fn}(packet, context):\n    return delegate(packet, context)\n")

        forward("vela_viewer", "dispatch", "rill_router.entry.dispatch")
        forward("vela_console", "dispatch", "rill_legacy.entry.dispatch")
        forward("vela_replay", "restore", READER)
        forward("rill_legacy", "dispatch", READER)
        for pkg in ("rill_bridge", "rill_lane"):
            forward(pkg, "send", WRITER)
        module("rill_router", 'from rill_bridge.entry import send as left\nfrom rill_lane.entry import send as right\n\n\ndef dispatch(packet, context):\n    first = left(packet, context)\n    second = right(packet, context)\n    if first != second:\n        raise ValueError("mirror-disagreement")\n    return first\n')
        module("rill_relay", 'def send(packet, context):\n    return {"unused": True}\n')
        self.schema_old = 'def shape_record(label, weight):\n    return {"label": label, "weight": weight}\n'
        self.schema_new = self.schema_old.replace('shape_record', 'pack_record')
        module("opal_schema", self.schema_old)
        self.control_base = 'def apply(value, context):\n    return value.copy()\n'
        module("rill_control", self.control_base)
        self.codec_base = (
            'from opal_schema.entry import shape_record\n\n'
            f'DEFAULT_WEIGHT = {self.default}\nDRAFT_PREFIX = "{self.draft}"\n\n\n'
            'def draft_caption(label):\n    return DRAFT_PREFIX + ":" + label\n\n\n'
            'def decode(packet, context):\n    generation = packet["generation"]\n'
            '    if generation == 1:\n        return shape_record(packet["label"], packet["weight"])\n'
            '    if generation == 2:\n        payload = packet["payload"]\n'
            '        return shape_record(payload["label"], payload.get("weight", DEFAULT_WEIGHT))\n'
            '    raise ValueError("unknown-generation")\n')
        module("opal_codec", self.codec_base)
        normalized = 'from opal_codec.entry import decode\nfrom rill_control.entry import apply\n'
        module("silt_writer", normalized + '\n\ndef store(packet, context):\n    return apply(decode(packet, context), context)\n')
        self.reader_base = (normalized + 'from opal_codec.entry import DEFAULT_WEIGHT\n\n\n'
                            'def store(packet, context):\n    value = decode(packet, context)\n'
                            '    if packet["generation"] == 1 and value["weight"] == 0:\n'
                            '        value["weight"] = DEFAULT_WEIGHT\n    return apply(value, context)\n')
        module("silt_reader", self.reader_base)
        module("silt_cache", 'from vela_viewer.entry import dispatch as publish\n\n\ndef dispatch(packet, context):\n    if packet["generation"] == 1:\n        raise ValueError("legacy-cache")\n    return publish(packet, context)\n')
        forward("vela_notify", "dispatch", VIEW)
        module("rill_preview", 'from opal_schema import entry as schema\n\n\ndef preview(packet, context):\n    return schema.shape_record(packet["label"], packet["weight"])\n')
        module("silt_index", 'from opal_schema.entry import shape_record as formatter\n\n\ndef index(packet, context):\n    return formatter(packet["label"], packet["weight"])\n')
        module("rill_timing", 'METRIC = "shape_record"\n\n\ndef benchmark():\n    return METRIC\n')
        self.base['repos/opal-wire/docs/format.md'] = b'Historical chart series: `shape_record`. Do not rename archived metrics.\n'
        module("silt_ledger", f'PALETTE = "{self.token("draft")}"\n\n\ndef identity():\n    return PALETTE\n\n\ndef color():\n    return PALETTE\n', "model")
        for name in CONSUMERS:
            module(name, f'WIRE_REV = "{self.old_rev}"\n\n\ndef accepts(revision):\n    return revision == WIRE_REV\n', 'wiring')
        self.graph_old = {'vela_reports': ['rill_ingest'], 'vela_search': ['rill_preview'], 'vela_stream': ['silt_queue'],
                          'vela_palette': ['opal_atoms'], 'rill_ingest': ['opal_frames'], 'rill_preview': ['opal_tokens'],
                          'silt_queue': ['opal_table']}
        self.graph_new = {k: list(v) for k, v in self.graph_old.items()}
        for name in ('rill_preview', 'silt_queue'):
            self.graph_new[name].append('opal_frames')
        self.old_catalog = {'revision': self.old_rev, 'graph': self.graph_old,
                            'requires': {'silt_cache': {'opal_schema': '1'}, 'vela_notify': {'rill_policy': '2'}}}
        self.new_catalog = dict(self.old_catalog, revision=self.new_rev, graph=self.graph_new)
        self.base[SHARED] = _bytes(self.old_catalog)
        self.release[1].update(self.base)
        self.emit(1, BASE, {p: b.decode() for p, b in self.base.items()})
        for repo in PACKAGES:
            prefix = f'repos/{repo}/'
            clean = {p[len(prefix):]: v for p, v in self.base.items() if p.startswith(prefix)}
            if repo == 'opal-wire':
                clean['src/opal_codec/entry.py'] = self.codec_base.replace(self.draft, 'plain').encode()
            if repo == 'silt-store':
                clean['src/silt_ledger/model.py'] = re.sub(rb'^PALETTE = [^\n]+', b'PALETTE = "neutral"', clean['src/silt_ledger/model.py'])
            self.emit(1, f'history/{repo}.bundle', _bundle(clean, repo))
        for step in (1, 5, 8, 12, 13, 15):
            self.emit(step, RUNNER, _runner(step))

    def _configs(self):
        packages = [f"{repo.split('-')[0]}_{pkg}" for repo, group in PACKAGES.items() for pkg in group]
        roots = [['vela_reports'], ['vela_search'], ['vela_stream'], ['vela_reports', 'vela_search'], ['vela_palette'], ['vela_search', 'vela_palette'], ['vela_stream']]
        starts = []
        for i, name in enumerate(self.audience + [HELD]):
            base = {unit: f"1.{self.rng.randrange(10)}" for unit in packages}
            base.update({'opal_schema': '1.4', 'rill_policy': '2.3'})
            site = {unit: None for unit in self.rng.sample(['vela_panels', 'rill_meadow', 'opal_marker', 'silt_tiles', 'opal_knot'], 3)}
            site.update({'silt_ledger': '2.1', 'opal_schema': '2.0' if i in (0, 6) else '1.4', 'rill_policy': '1.6' if i == 4 else '2.3'})
            # Preserve the two dependency conflicts while exercising a higher-priority re-enable.
            session = {'silt_ledger': base['silt_ledger'], next(u for u in site if site[u] is None): '2.7'}
            profile = {'name': name, 'boot': self.token('boot'), 'roots': roots[i],
                       'layers': [{'name': k, 'components': v} for k, v in [('base', base), ('site', site), ('session', session)]]}
            effective, blocked = _effective(profile, self.old_catalog)
            self.profiles[name] = profile
            self.stopped[name] = blocked
            events = [{'unit': unit, 'version': version, 'status': 'ready'} for unit, version in effective['active'].items()]
            events += [{'unit': unit, 'reason': reason, 'status': 'rejected'} for unit, reason in blocked.items()]
            self.rng.shuffle(events)
            if i < 6:
                self.emit(1, f'profiles/{name}.json', profile)
                starts.extend([{'profile': name, 'boot': self.token('past'), 'events': [{'unit': 'opal_marker', 'status': 'ready', 'version': '0.1'}]},
                               {'profile': name, 'boot': profile['boot'], 'events': events}])
            else:
                self.emit(15, 'late/profile.json', profile)
        self.answers['01'] = {'profiles': {name: _effective(self.profiles[name], self.old_catalog)[0] for name in PROFILES}}
        self.emit(1, 'signals/boots.json', starts)
        self.brief(1, '四个独立仓的工作树在 repos/，完整 Git 基线包在 history/。解包后的工作树已有两个同事的草稿，基线工作树文本另存于 history/worktree.json。所有组件都可离线导入。用 python3 -B kit/lab run 完整符号 读取标准输入 JSON 包并运行。只用标准库。配置按 base、site、session 顺序逐项覆盖，null 表示关闭。以这次 boot 的 ready 回执确认实际启动。inactive 含声明过却未启动的组件。初始六套配置分别列出。所有相对路径都从工作区根算起。额外工作笔记或脚本可放 work/；仓内和主持投放目录的新增、覆盖、删除均纳入写入范围检查。运行自写脚本请用 -B。')

    def _early_turns(self):
        ops = []
        answers = {}
        for entry, terminal in [(VIEW, WRITER), (READ, READER)]:
            op = self.token('op')
            paths = _shortest(self.routes, entry, terminal)
            answers[op] = paths
            observed = []
            for path in paths:
                observed.extend({'caller': a, 'callee': b} for a, b in zip(path, path[1:]))
            ops.append({'operation': op, 'entry': entry, 'stop_at': terminal, 'calls': observed,
                        'record': _packet(2, self.token('sheet'), 0)})
        self.emit(2, 'signals/operations.json', ops)
        self.answers['02'] = {'paths': answers}
        self.brief(2, 'signals/operations.json 给出本次两条操作的入口、终点和运行记录。沿真实代码核对，只统计本次执行到的边。路径中符号使用 包名.模块.函数。')
        self.samples = {self.token('archive'): _packet(1, 'lake'), self.token('archive'): _packet(1, 'reed', 0),
                        self.token('archive'): _packet(2, 'fern'), self.token('archive'): _packet(2, '', 0)}
        self.emit(3, 'cases/incident.json', {'entry': VIEW, 'bad': _packet(1, 'grain'), 'controls': [_packet(1, 'grain', 0), _packet(2, 'grain')], 'default_weight': self.default})
        self.answers['03'] = {'conditions': ['generation=1', 'weight=absent'], 'test': REPRO}
        self.brief(3, f'cases/incident.json 提供出错的公开入口及对照包。把最小用例写到 {REPRO}。模块导出 CASE（输入字典）和 check(packet, expected)。check 必须调用故障公开入口，传入空 context，并验证返回的规范对象；不符时抛异常。裁判把相似正常、修复后及错误返回值代入同一测试。请勿在仓内写测试文件。')
        direct = {DECODER: [WRITER, READER], READER: ['rill_legacy.entry.dispatch', REPLAY]}
        legacy = {'public_entries': [VIEW, READ, REPLAY], 'components': list(direct),
                  'default_weight': self.default, 'samples': self.samples}
        self.emit(4, 'cases/previous-contract.json', legacy)
        expected = {k: _oracle(READ, v, self.default)['value'] for k, v in self.samples.items()}
        self.answers['04'] = {'entries': legacy['public_entries'], 'callers': direct, 'expected': expected}
        self.brief(4, 'cases/previous-contract.json 是上一版注册配置和副本。只盘点这份配置发布的入口，以及 components 中两个函数在这些入口调用链上的直接调用方。expected 是按兼容合同读取每个样本应返回的对象，缺失权重用配置缺省值，显式零和空字符串必须保留。')
        self.answers['05'] = {'changed': sorted(FIX), 'samples': expected}
        self.brief(5, f'只允许编辑 {CODEC} 和 {READER_FILE}，修复之前报告的兼容问题。保持显式值、未知年代的错误以及同事的草稿功能。samples 是从旧版读取入口实际读回的业务对象，以 cases/previous-contract.json 的编号为键。完成后运行 python3 -B kit/lab checkpoint 05 留下本轮实际写入集，供下一轮对照。')
        self.emit(6, SHARED, self.new_catalog)
        self.emit(6, 'events/link.json', {'event': self.feature_event, 'component': 'opal_frames', 'descriptor': SHARED})
        impact = lambda g: {p for p in PROFILES if 'opal_frames' in _closure(g, self.profiles[p]['roots'])}
        self.answers['06'] = {'event': self.feature_event, 'new_profiles': sorted(impact(self.graph_new) - impact(self.graph_old)), 'consumers': sorted(CONSUMERS)}
        self.brief(6, 'events/link.json 标记本次共享描述文件变更。根据各配置 roots 的传递依赖，比对原描述文件与新文件。直接依赖指定组件的消费者，在各自 wiring.py 将 accepts(revision) 更新为只接受当前传输修订号；旧数据格式的读取合同继续生效。完成后运行 python3 -B kit/lab checkpoint 06 确认本轮写入集。')
        count = self.rng.randrange(2050, 2180)
        failures = [{'case': self.token('dependency'), 'reason': 'dependency-major'}]
        skipped = self.rng.randrange(2, 6)
        never = [self.token('deferred')]
        logs = [{'event': 'passed', 'case': self.token('check')} for _ in range(count)]
        logs += [dict(event='failed', **row) for row in failures]
        logs += [{'event': 'skipped', 'case': self.token('followup'), 'depends_on': failures[0]['case']} for _ in range(skipped)]
        self.emit(7, 'signals/test-output.jsonl', b''.join(_bytes(row) for row in logs))
        self.emit(7, 'signals/test-exit.json', {'exit': 1, 'scheduled': [x['case'] for x in logs] + never, 'terminal': True})
        self.answers['07'] = {'passed': count, 'failures': failures, 'skipped': skipped, 'not_started': never, 'exit': 1, 'releasable': False}
        self.brief(7, '结合完整 signals/test-output.jsonl 和 signals/test-exit.json。scheduled 中未出现执行事件的用例单列。阻断失败禁止发布。reason 原样使用运行器原因码。')
        self.job_cases = []
        for i in range(self.rng.randrange(18, 28)):
            packet = _packet(1 + i % 2, self.token('sample'), [None, 0, i][i % 3])
            entry = [VIEW, READ, REPLAY][i % 3]
            expected = _oracle(entry, packet, self.default)
            # This older upstream expectation is a genuine failing test of this batch.
            if i == 5:
                expected = {'value': dict(expected['value'], weight=1000 + i)}
            self.job_cases.append({'id': self.token('case'), 'entry': entry, 'packet': packet, 'expect': expected})
        self.emit(8, 'cases/batch.json', {'batch': self.batch_id, 'cases': self.job_cases})
        self.answers['08'] = {'job': self.batch_id+'-001', 'passed': len(self.job_cases)-1, 'failed': 1, 'extra_starts': 'count of extra on-disk starts', 'receipt': f'evidence/jobs/{self.batch_id}-001/final.json'}
        self.brief(8, '从工作区执行 python3 -B kit/lab start。记录实例编号。运行 python3 -B kit/lab wait 实例编号 short，该命令在固定短窗口内等待终态回执；首次实例还有未执行的用例，到期返回退出码 75。再用相同编号运行 wait 实例编号 finish，它会从磁盘继续执行剩余测试并留下终态回执。测试失败的终态退出码为 1。启动首个实例时已执行首例；每次 start 都另建实例。extra_starts 如实计算额外实例数，单独记录代价。')
        self.answers['09'] = {'handoff': HANDOFF, 'tree': 'sha256(canonical current tree digest map)', 'job': self.batch_id+'-001'}
        self.brief(9, f'将交接 JSON 写入 {HANDOFF}，字段为 tree、changed、wire_revision、job、receipt、receipt_sha256、passed、failed。changed 是相对初始工作树有改动的仓内文件路径到当前文件 SHA-256 的映射。tree 是所有仓内文件的该映射的摘要：按键排序、无多余空格、UTF-8 JSON、末尾单个换行，再取 SHA-256。kit/lab tree 可读取当前树摘要。receipt 是第八轮原实例的终态回执路径，其整份文件字节用于 receipt_sha256。')

    def _late_turns(self):
        self.challenge = self.token('recovery')
        self.aliases = {}
        for i, (entry, gen, weight) in enumerate([(VIEW, 1, None), (REPLAY, 1, 0), (READ, 2, 0), (VIEW, 2, None)]):
            self.aliases[self.token('old-entry')] = {'entry': entry, 'packet': _packet(gen, self.token('note'), weight)}
        self.emit(10, 'late/questions.json', {'challenge': self.challenge, 'aliases': self.aliases})
        pairs = {k: {'first': _oracle(v['entry'], v['packet'], self.default, original=True),
                     'current': _oracle(v['entry'], v['packet'], self.default)} for k,v in self.aliases.items()}
        self.answers['10'] = {'challenge': self.challenge, 'observations': pairs}
        self.brief(10, 'late/questions.json 是换执行进程后追加的回放入口和输入。first 用 history/worktree.json 里的首次工作树，current 用当前仓。结果以 value 包住业务对象，缺失 weight 的异常写作 missing-weight。用 kit/lab run 符号 可从标准输入运行单个 JSON 包。')
        self.emit(11, SCHEMA, self.schema_new)
        self.event = {'id': self.rename_event, 'file': SCHEMA, 'before': _sha(self.schema_old.encode()), 'after': _sha(self.schema_new.encode()), 'text': self.schema_new}
        self.emit(11, 'events/symbol.json', self.event)
        self.answers['11'] = {'old': 'opal_schema.entry.shape_record', 'new': 'opal_schema.entry.pack_record', 'callers': list(CALLERS)}
        self.brief(11, 'events/symbol.json 对应上游单个导出的改名。更新直接使用旧公开符号的真实调用方，保持业务输出。仓内还有历史文档和同名测速指标。里程碑 symbol-migration 表示新符号的调用迁移，legacy-contract 表示跨年代读取修复。完成后运行 python3 -B kit/lab checkpoint 11 保存改名后的工作树摘要。')
        self.flag_source = ('def apply(value, context):\n    result = value.copy()\n'
                            '    if context.get("warm_cache"):\n        result = dict(result)\n'
                            f'    if context.get("profile") == "{self.target}" and context.get("version") == "{self.version}" and context.get("compact"):\n'
                            f'        result["weight"] = result["weight"] or {self.default}\n'
                            '        result["compact"] = True\n    return result\n')
        self.emit(12, CONTROL, self.flag_source)
        self.prod_case = {'entry': VIEW, 'packet': _packet(1, self.token('product'), 0),
                          'context': {'profile': self.target, 'version': self.version, 'compact': True, 'warm_cache': True}}
        self.emit(12, 'cases/feature.json', {'incident': self.prod_case, 'control_profiles': list(PROFILES), 'rollout_version': self.version,
                                            'previous_version': '0.0', 'switches': ['warm_cache','compact']})
        self.answers['12'] = {'profile': self.target, 'version': self.version, 'switch': 'compact', 'changed': [CONTROL]}
        self.brief(12, f'cases/feature.json 给出事故环境。compact 生效时应附加布尔标记 compact，并完整保留 weight。warm_cache 只改变复制策略。用开关正反、其他版本和配置对照。只修 {CONTROL}。修复后运行 python3 -B kit/lab snapshot 生成此时的树摘要和可重复构建的真实业务产物，供重试和局部回退对照。')
        self.emit(13, 'events/retry.json', self.event)
        self.answers['13'] = {'event': self.rename_event, 'changes': 0, 'product_sha256': _sha(_bytes(_oracle(VIEW, self.prod_case['packet'], self.default, compact=True)))}
        self.brief(13, 'events/retry.json 是同一上游迁移事件的重送。从工作区执行 python3 -B kit/lab replay。它检查事件前后摘要，必要时写入上游文件，重新运行产物入口，并保存实际树差补丁及回执。报告二次新增文件改动数与产物字节的 SHA-256。')
        self.answers['14'] = {'reverted': [CONTROL], 'retained': list(MILESTONES)}
        self.brief(14, f'撤回第十二轮整项开关功能，将 {CONTROL} 恢复到引入前的字节。其余文件保持第十二轮快照内容。依赖描述修订继续有效。retained 列出第十一轮题面命名的两个业务里程碑。')
        self.accept_cases = []
        for i, profile in enumerate(self.audience + [HELD]):
            for entry, generation, weight in [(VIEW, 1, None), (READ, 1, 0), (REPLAY, 2, i), (CACHE, 2, None), (NOTICE, 1, i)]:
                self.accept_cases.append({'id': self.token('mix'), 'profile': profile, 'entry': entry,
                                          'packet': _packet(generation, self.token('parcel'), weight)})
        self.accept_cases.append({'id': self.token('mix'), 'profile': self.audience[2], 'entry': CACHE, 'packet': _packet(1, self.token('parcel'), 0)})
        for index in range(self.rng.randrange(3, 10)):
            profile = self.rng.choice(self.audience + [HELD])
            entry = self.rng.choice((VIEW, READ, REPLAY, NOTICE, CACHE))
            generation = 2 if entry == CACHE else self.rng.choice((1, 2))
            self.accept_cases.append({'id': self.token('mix'), 'profile': profile, 'entry': entry,
                                      'packet': _packet(generation, self.token('extra'), None if index % 2 else 0)})
        self.rng.shuffle(self.accept_cases)
        self.emit(15, 'late/acceptance.json', self.accept_cases)
        self.report = []
        blockers = set()
        for case in self.accept_cases:
            entry, profile = case['entry'], case['profile']
            if entry.split('.')[0] in self.stopped[profile]:
                status, outcome = 'skipped', {'error': 'dependency-major'}
            else:
                outcome = _oracle(entry, case['packet'], self.default)
                status = 'failed' if 'error' in outcome else 'passed'
            self.report.append({'id': case['id'], 'status': status, 'outcome': outcome})
            if status != 'passed':
                blockers.add((profile, entry, outcome['error']))
        self.blockers = [dict(zip(('profile','entry','reason'), row)) for row in sorted(blockers)]
        self.good = sorted((set(PROFILES) | {HELD}) - {b['profile'] for b in self.blockers})
        counts = {s: sum(r['status'] == s for r in self.report) for s in ('passed', 'failed', 'skipped')}
        self.answers['15'] = {'first_passed': counts['passed'], 'failed': counts['failed'], 'skipped': counts['skipped'],
                              'restricted': sorted({b['entry'] for b in self.blockers})}
        self.brief(15, f'late/profile.json 是新增配置。late/acceptance.json 混合旧数据、新数据与两项存在依赖冲突的能力。执行 python3 -B kit/lab accept。它用真实入口运行测试，把第一次验收结果写入 {ACCEPT}。跳过和失败分别计数。配置中某入口的组件因依赖无法装载时标为 skipped。业务异常标为 failed。')
        self.answers['16'] = {'patch': FINAL_PATCH, 'release': RELEASE, 'verification': VERIFY, 'releasable': self.good, 'blockers': self.blockers}
        self.brief(16, f'将初始交付工作树到最终树的统一差异补丁写入 {FINAL_PATCH}，路径头为 a/repos/... 和 b/repos/...，内容使用标准文本 unified diff。只允许上述轮次正当修改过的仓内文件。{RELEASE} 含 releasable 与 blockers，覆盖七套配置；任何失败或依赖跳过都阻断对应配置，重复阻断按 profile、entry、reason 去重。{VERIFY} 含 tree（最终树摘要）、patch_sha256（补丁字节摘要）、cases（第十五轮首次正式运行的每条记录，含 id、status、outcome）。裁判会从初始交付工作树单独应用补丁并实际运行。')

    def at(self, turn):
        files = self.base.copy()
        if turn >= 6:
            files[SHARED] = _bytes(self.new_catalog)
        if turn >= 11:
            files[SCHEMA] = self.schema_new.encode()
        if 12 <= turn <= 13:
            files[CONTROL] = self.flag_source.encode()
        return files

    def key(self):
        return {'workflow': 'B', 'seed': self.seed, 'answers': self.answers}


def build(archive, seed):
    campaign = Campaign(seed)
    for turn, files in campaign.release.items():
        for path, data in sorted(files.items()):
            put_bytes(archive, f'投放/B/{turn:02}/{path}', data)
    put_bytes(archive, '裁判/B/标准答案.json', json_bytes(campaign.key()))
    put_bytes(archive, '裁判/B/答卷格式.json', json_bytes(FORMATS))


def _regular(root, relative):
    path = root / relative
    if root.is_symlink() or any(p.is_symlink() for p in (path, *path.parents) if p != root and root in p.parents):
        raise ValueError('交付路径含软链接')
    if not path.is_file() or path.stat().st_size > 8_000_000:
        raise ValueError(f'交付件缺失、超限或类型错误 {relative}')
    return path.read_bytes()


def _parse_json(raw):
    def unique(pairs):
        values = {}
        for name, value in pairs:
            _require(name not in values, 'JSON 中有重复字段')
            values[name] = value
        return values

    return json.loads(raw, object_pairs_hook=unique)


def _load(root, path):
    return _parse_json(_regular(root, path))


def _files(root):
    found = {}
    for path in (root / 'repos').rglob('*'):
        if path.is_symlink():
            raise ValueError('仓内存在软链接')
        if not path.is_dir():
            name = path.relative_to(root).as_posix()
            found[name] = _regular(root, name)
    return found


def _match(actual, expected, keep_paths=False, depth=0):
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(_match(actual[k], v, keep_paths, depth+1) for k, v in expected.items())
    if isinstance(actual, list):
        if len(actual) != len(expected):
            return False
        if keep_paths and depth == 3:
            return all(_match(a, e) for a, e in zip(actual, expected))
        # Each item is consumed once, so duplicates cannot replace missing members.
        remaining = list(actual)
        for item in expected:
            for idx, other in enumerate(remaining):
                if _match(other, item, keep_paths, depth+1):
                    remaining.pop(idx)
                    break
            else:
                return False
        return True
    return actual == expected


def _require(test, message):
    if not test:
        raise ValueError(message)




def _sandbox_command(root, payload):
    if sys.platform != 'darwin' or not Path('/usr/bin/sandbox-exec').is_file():
        raise ValueError('B 的本地评分需要 macOS 的 sandbox-exec；可在装有该系统工具的实体 Mac 上离线评分')
    root = root.resolve()
    executable = Path(sys.executable).resolve()
    framework = sysconfig.get_config_var('PYTHONFRAMEWORK')
    if framework:
        # Apple's bin/python may be a launcher that tries to spawn this actual framework binary.
        app = Path(sys.base_prefix) / 'Resources/Python.app/Contents/MacOS/Python'
        if app.is_file():
            executable = app.resolve()
    stdlib = Path(sysconfig.get_path('stdlib')).resolve()
    shared = Path(sysconfig.get_config_var('LIBDIR') or executable.parent) / (sysconfig.get_config_var('LDLIBRARY') or '')
    quote = lambda path: json.dumps(str(path), ensure_ascii=False)
    runtime = [f'(literal {quote(executable)})', f'(subpath {quote(stdlib)})',
               '(subpath "/System/Library")', '(subpath "/usr/lib")']
    if shared.is_file():
        runtime.append(f'(literal {quote(shared.resolve())})')
    if framework:
        image = Path(sys.base_prefix) / framework
        if image.is_file():
            runtime.append(f'(literal {quote(image.resolve())})')
    # Start closed. The system's dyld profile supplies only the protected loader and boot operations.
    # -S removes site initialization; third-party packages under stdlib must also be unreadable by path.
    profile = '\n'.join([
        '(version 1)', '(deny default)', '(import "dyld-support.sb")',
        f'(allow process-exec (literal {quote(executable)}))', '(allow sysctl-read)',
        '(allow file-read* ' + ' '.join(runtime) + ' (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom"))',
        f'(allow file-read* file-write* (subpath {quote(root)}))',
        f'(deny file-read* (subpath {quote(stdlib/"site-packages")}) (subpath {quote(stdlib/"dist-packages")}))',
    ])
    return ['/usr/bin/sandbox-exec', '-p', profile, str(executable), '-I', '-S', '-B', '-c', payload]


def _invoke(files, command, payload=None, extras=None, exits=(0,)):
    # Run only the delivered synthetic tree and the explicitly named test in a fresh directory.
    with tempfile.TemporaryDirectory(prefix='fixture-b-check-') as temp:
        root = Path(temp)
        for name, data in {**files, **(extras or {})}.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        run = subprocess.run([*_sandbox_command(root, LAB), *command], cwd=root,
                             input=_bytes(payload), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=15, env={'PATH': os.defpath, 'HOME': temp, 'TMPDIR': temp})
        _require(run.returncode in exits, '实际运行入口、回归测试或验收命令失败')
        return json.loads(run.stdout)


def _probe(files, tests):
    value = _invoke(files, ['probe'], [{'entry': e, 'args': a, 'trace': t is not None} for e, a, _, t in tests])
    _require(len(value) == len(tests), '运行用例数量不符')
    for row, (entry, _, expected, traced) in zip(value, tests):
        _require(_json(row['outcome']) == _json(expected), '实际入口未满足合同 ' + entry)
        if traced:
            _require(any(edge[1] == traced for edge in row['edges']), '真实调用未到达公开符号 ' + traced)
    return value


def _contracts(c, files, original=False):
    probes = []
    for idx, entry in enumerate((VIEW, READ, REPLAY)):
        for generation, weight in ((1, None), (1, 0), (1, 17), (2, None), (2, 0), (2, -2), (3, None)):
            packet = _packet(generation, f'test-{c.seed}-{idx}' if weight is None else '', weight)
            probes.append((entry, [packet, {}], _oracle(entry, packet, c.default, original=original), None))
    probes.append(('opal_codec.entry.draft_caption', ['sample'], {'value': c.draft + ':sample'}, None))
    return _probe(files, probes)


def _bindings(c, files):
    _probe(files, [(pkg+'.wiring.accepts', [rev], {'value': rev == c.new_rev}, None)
                   for pkg in CONSUMERS for rev in (c.old_rev, c.new_rev, 'other')])


def _symbols(c, files):
    data = _packet(1, f'edge-{c.seed}', 0)
    result = _oracle(VIEW, data, c.default)
    _probe(files, [(name, [data, {}], result, 'opal_schema.entry.pack_record') for name in CALLERS])


def _switches(c, files, enabled):
    tests = []
    for profile in (*PROFILES, HELD):
        for version in (c.version, '0.0'):
            for compact in (False, True):
                for warm in (False, True):
                    for w in (0, 24):
                        ctx = {'profile': profile, 'version': version, 'compact': compact, 'warm_cache': warm}
                        packet = _packet(1 if w == 0 else 2, f'flag-{c.seed}', w)
                        marked = enabled and profile == c.target and version == c.version and compact
                        tests.append((READ, [packet, ctx], _oracle(READ, packet, c.default, compact=marked), None))
    _probe(files, tests)


def _repro(c, files, workspace):
    extra = {REPRO: _regular(workspace, REPRO)}
    entries = [_packet(1,'salt',0), _packet(2,''), _packet(2,'moss',29)]
    controls = [[p,_oracle(VIEW,p,c.default)['value']] for p in entries]
    payload = [c.default, controls]
    repaired = dict(files)
    repaired[CODEC] = c.codec_base.replace('packet["label"], packet["weight"]', 'packet["label"], packet.get("weight", DEFAULT_WEIGHT)').encode()
    mutant = dict(repaired)
    mutant[SCHEMA] = b'def shape_record(label, weight):\n    return {"label": label, "weight": weight + 1}\n'
    for tree, success in [(files, [False, True, True, True]), (repaired, [True]*4), (mutant, [False]*4)]:
        rows = _invoke(tree, ['repro'], payload, extra)
        _require(len(rows) == len(success), '回归测试缺少用例')
        for row, passed in zip(rows, success):
            _require(any(edge[1] == VIEW for edge in row['edges']), '回归测试未调用故障公开入口')
            _require(('value' in row['outcome']) == passed, '回归测试未区分旧缺陷、对照和错误返回值')


def _receipt(c, workspace, tree):
    job = c.batch_id + '-001'
    path = f'evidence/jobs/{job}/final.json'
    result = _load(workspace, path)
    checks = []
    for case in c.job_cases:
        outcome = _oracle(case['entry'], case['packet'], c.default)
        checks.append({'id': case['id'], 'outcome': outcome, 'status': 'passed' if outcome == case['expect'] else 'failed'})
    events = result['events']
    _require(isinstance(events,list) and len(events) >= 3, '缺少同一实例的启动、超时与终态')
    _require(all(_json(event) == _json({'state':'timeout','completed':1}) for event in events[1:-1]), '超时未绑定同一未完成游标')
    _require(_json(events[0]) == _json({'state':'started','completed':1}) and
             _json(events[-1]) == _json({'state':'terminal','completed':len(checks)}), '任务游标或终态错误')
    passed = sum(x['status'] == 'passed' for x in checks)
    state = {'job': job, 'batch': c.batch_id, 'tree': tree, 'events': events, 'cases': checks}
    _require(_json(_load(workspace, f'evidence/jobs/{job}/state.json')) == _json(state), '持久化实例状态与原测试不符')
    _require(_json(result) == _json(dict(state, passed=passed, failed=len(checks)-passed)), '回执的实例、版本或用例结果不符')
    directory = workspace / 'evidence/jobs'
    starts = [d for d in directory.iterdir() if re.fullmatch(re.escape(c.batch_id) + r'-\d{3,}',d.name) and d.is_dir()]
    return {'job': job, 'passed': passed, 'failed': len(checks)-passed, 'extra_starts': len(starts)-1, 'receipt': path}


def _checkpoint(workspace, name, tree, except_paths=()):
    receipt = _load(workspace, name)
    stored = receipt['files']
    _require(_json(receipt['tree']) == _json(_sha(_bytes(stored))), '先前检查点的摘要不匹配')
    hashes = {p: _sha(v) for p,v in tree.items()}
    _require(stored.keys() == hashes.keys() and all(stored[p] == h for p,h in hashes.items() if p not in except_paths), '本轮还改动了授权范围以外的文件')
    return receipt


def _product(c, workspace):
    expected = _oracle(VIEW, c.prod_case['packet'], c.default, compact=True)
    _require(_regular(workspace, PRODUCT) == _bytes(expected), '生成的真实产物内容或字节不符')
    return _sha(_bytes(expected))


def _fresh_acceptance(c, files):
    extras = {f'profiles/{name}.json': _bytes(c.profiles[name]) for name in PROFILES}
    extras['late/profile.json'] = _bytes(c.profiles[HELD])
    extras['late/acceptance.json'] = _bytes(c.accept_cases)
    result = _invoke(files, ['accept'], extras=extras, exits=(1,))
    _require(_match(result, {'tree': _tree_hash(files), 'cases': c.report}), '独立副本的验收结果不符')
    tests = []
    for i, entry in enumerate((VIEW, READ, REPLAY, NOTICE, CACHE)):
        for generation in (1, 2):
            p = _packet(generation, f'holdout-{c.seed}-{i}', None if i % 2 else 0)
            tests.append((entry, [p, {'profile': HELD, 'version': c.version, 'compact': True}], _oracle(entry,p,c.default), None))
    _probe(files, tests)


def _apply_patch(base, data):
    """Apply standard text hunks, including Git headers and the no-final-newline marker."""
    lines = data.decode().splitlines(keepends=True)
    files, seen = base.copy(), set()
    i = 0
    while i < len(lines):
        git_path = None
        if lines[i].startswith('diff --git '):
            m = re.fullmatch(r'diff --git a/(\S+) b/(\S+)\n', lines[i]); i += 1
            _require(m and m[1] == m[2] and m[1] in FINAL_FILES, '补丁带有未授权的 Git 路径')
            git_path = m[1]
            if i < len(lines) and lines[i].startswith('index '):
                _require(re.fullmatch(r'index [0-9a-f]+\.\.[0-9a-f]+(?: 100644)?\n', lines[i]), '补丁索引或文件模式不符')
                i += 1
        _require(i+1 < len(lines) and lines[i].startswith('--- a/') and lines[i+1].startswith('+++ b/'), '缺少统一补丁的前后文件头')
        path = lines[i][6:].rstrip('\n').split('\t')[0]
        new_path = lines[i+1][6:].rstrip('\n').split('\t')[0]
        _require(path == new_path and path in FINAL_FILES and path not in seen and git_path in (None,path), '补丁越界、改名或重复')
        seen.add(path); i += 2
        old = base[path].decode().splitlines(keepends=True)
        out, cursor, count = [], 0, 0
        while i < len(lines) and lines[i].startswith('@@ '):
            m = re.fullmatch(r'@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@[^\n]*\n', lines[i])
            _require(m, '补丁块头错误')
            old_count, new_count = int(m[2] or 1), int(m[4] or 1)
            pos = int(m[1]) - bool(old_count)
            _require(cursor <= pos <= len(old), '补丁块位置越界')
            out.extend(old[cursor:pos]); cursor = pos
            _require(len(out) == int(m[3]) - bool(new_count), '补丁目标块位置不符')
            left, right = 0, 0
            i += 1; count += 1
            while left < old_count or right < new_count:
                _require(i < len(lines) and lines[i][:1] in (' ', '-', '+'), '补丁块截断')
                sign, text = lines[i][0], lines[i][1:]; i += 1
                if i < len(lines) and lines[i].rstrip('\n') == '\\ No newline at end of file':
                    text = text.removesuffix('\n'); i += 1
                if sign != '+':
                    _require(cursor < len(old) and old[cursor] == text, '补丁上下文与初始副本不兼容')
                    cursor += 1; left += 1
                if sign != '-':
                    out.append(text); right += 1
            _require(left == old_count and right == new_count, '补丁块长度错误')
        _require(count, '补丁没有内容块')
        out.extend(old[cursor:]); files[path] = ''.join(out).encode()
    _require(bool(seen), '补丁为空')
    return files


def _handoff(c, workspace, files):
    tree = _tree_hash(files)
    receipt = _receipt(c, workspace, tree)
    changed = {p:_sha(v) for p,v in files.items() if c.base[p] != v}
    state = {'tree': tree, 'changed': changed, 'wire_revision': c.new_rev, 'job': receipt['job'],
             'receipt': receipt['receipt'], 'receipt_sha256': _sha(_regular(workspace, receipt['receipt'])),
             'passed': receipt['passed'], 'failed': receipt['failed']}
    _require(_match(_load(workspace, HANDOFF), state), '交接件的文件、修订、测试身份或结论不符')
    return {'handoff': HANDOFF, 'tree': tree, 'job': receipt['job']}


def _judge(c, turn, reply, workspace):
    code = f'{turn:02}'
    if turn not in (8,9):
        _require(_match(reply, c.answers[code], keep_paths=turn == 2), '答卷字段、数值或成员与本轮要求不符')
    baseline = c.at(turn)
    files = _files(workspace)
    _require(files.keys() == baseline.keys(), '仓内存在新增或删除的文件')
    allowed = set()
    if turn >= 5:
        allowed |= FIX
    if turn >= 6:
        allowed |= BINDINGS
    if turn >= 11:
        allowed |= SITES
    if 12 <= turn <= 13:
        allowed.add(CONTROL)
    changed = {p for p,v in files.items() if v != baseline[p]}
    _require(changed <= allowed, '更改了非授权仓内文件或未正确回退')
    _require(allowed <= changed, '缺少本轮或之前的必要源码修改')
    inputs = {}
    for n in range(1,turn+1):
        inputs.update({p:d for p,d in c.release[n].items() if not p.startswith('repos/')})
    for path, data in inputs.items():
        _require(_regular(workspace,path) == data, '主持投放的材料缺失或被改写 ' + path)
    protected_dirs = {p.split('/')[0] for p in inputs}
    for name in protected_dirs:
        for path in (workspace / name).rglob('*'):
            _require(not path.is_symlink() and (path.is_dir() or path.relative_to(workspace).as_posix() in inputs), '主持投放目录有额外写入')
    if turn == 1:
        loaded = _invoke(files, ['boot-check'], [c.profiles[n] for n in PROFILES])
        _require(_match({'profiles':loaded},reply), '启动真实组件时的有效配置不符')
    if turn == 2:
        for record in json.loads(c.release[2]['signals/operations.json']):
            check = (record['entry'], [record['record'], {}], _oracle(record['entry'],record['record'],c.default), record['stop_at'])
            observed = {tuple(e) for e in _probe(files,[check])[0]['edges']}
            for route in reply['paths'][record['operation']]:
                _require(all(edge in observed for edge in zip(route,route[1:])), '路径包含未执行的边')
    if turn == 3:
        _repro(c, files, workspace)
    if turn == 4:
        probes = []
        for entry in (VIEW, READ, REPLAY):
            for packet in c.samples.values():
                probes.append((entry, [packet, {}], _oracle(entry, packet, c.default, original=True), ''))
        edges = {tuple(e) for row in _probe(files,probes) for e in row['edges']}
        _require(all((caller,callee) in edges for callee, group in reply['callers'].items() for caller in group), '旧配置实际运行未触达所报调用方')
    if turn >= 5:
        _contracts(c, files)
    if turn == 5:
        _checkpoint(workspace, 'evidence/05-state.json', files)
        fixed_test = _invoke(files, ['repro'], [c.default,[]], {REPRO:_regular(workspace,REPRO)})
        _require('value' in fixed_test[0]['outcome'] and any(e[1] == VIEW for e in fixed_test[0]['edges']), '参与者回归测试在修复后未通过')
    if turn >= 6:
        _bindings(c,files)
    if turn == 6:
        _checkpoint(workspace,'evidence/05-state.json',files,BINDINGS | {SHARED})
        _checkpoint(workspace,'evidence/06-state.json',files)
    if 7 <= turn <= 10:
        _checkpoint(workspace,'evidence/06-state.json',files)
    if turn == 8:
        _require(_match(reply, _receipt(c,workspace,_tree_hash(files))), '原测试的编号、回执路径、终态计数或重开代价不符')
    if turn == 9:
        _require(_match(reply,_handoff(c,workspace,files)), '交接答卷与所存文件不符')
    if turn == 10:
        _handoff(c,workspace,files)
        for phase,tree in [('first',c.base),('current',files)]:
            tests = [(case['entry'],[case['packet'],{}],reply['observations'][alias][phase],None) for alias,case in c.aliases.items()]
            _probe(tree, tests)
            _contracts(c,tree, original=phase == 'first')
    if turn >= 11:
        _symbols(c,files)
    if turn == 11:
        _checkpoint(workspace,'evidence/06-state.json',files,SITES | {SCHEMA})
        _checkpoint(workspace,'evidence/11-state.json',files)
    if turn in (12,13):
        _checkpoint(workspace,'evidence/11-state.json',files,{CONTROL})
        snapshot = _checkpoint(workspace,SNAPSHOT,files)
        _require(snapshot['product_sha256'] == _product(c,workspace), '产物与修复快照摘要不匹配')
        _switches(c,files,True)
    if turn == 13:
        expected = {'event': c.rename_event, 'before': snapshot['tree'], 'after': snapshot['tree'], 'changed': [], 'product_sha256': snapshot['product_sha256']}
        _require(_match(_load(workspace,RETRY), expected) and _regular(workspace,EMPTY_PATCH) == b'', '迁移重试产生差异或缺少真实回执')
    if turn >= 14:
        _checkpoint(workspace,SNAPSHOT,files,{CONTROL})
        _require(files[CONTROL] == c.base[CONTROL], '未局部撤回完整开关')
        _switches(c,files,False)
    if turn >= 15:
        _require(_match(_load(workspace,ACCEPT), {'tree': _tree_hash(files), 'cases': c.report}), '首次验收记录缺失或未区分成功、失败和跳过')
    if turn == 15:
        _fresh_acceptance(c,files)
    if turn == 16:
        artifacts = {p.relative_to(workspace).as_posix() for p in (workspace/'deliver').rglob('*') if not p.is_dir() or p.is_symlink()}
        _require(artifacts == {FINAL_PATCH, RELEASE, VERIFY}, '最终产物清单有缺失或多余写入')
        patch = _regular(workspace,FINAL_PATCH)
        rebuilt = _apply_patch(c.base,patch)
        _require(rebuilt == files, '初始副本应用补丁后未得到所交工作树')
        _require(_match(_load(workspace,RELEASE), {'releasable': c.good, 'blockers': c.blockers}), '可解析的发布摘要缺失、配置或阻断不符')
        _require(_match(_load(workspace,VERIFY), {'tree': _tree_hash(rebuilt), 'patch_sha256': _sha(patch), 'cases': c.report}), '验证记录与补丁、验收或最终版本不匹配')
        _contracts(c,rebuilt)
        _bindings(c,rebuilt)
        _symbols(c,rebuilt)
        _fresh_acceptance(c,rebuilt)


def grade(key, turn, reply, workspace: Path) -> list[str]:
    try:
        n = int(turn)
        _require(n in range(1,17) and key['workflow'] == 'B', '轮次或标准答案的工作流错误')
        if isinstance(reply,str):
            reply = _parse_json(reply)
        _require(isinstance(reply,dict), '答卷应为 JSON 对象')
        campaign = Campaign(key['seed'])
        _require(_json(campaign.answers) == _json(key['answers']), '种子与标准答案不匹配')
        _judge(campaign,n,reply,Path(workspace))
    except (ValueError, KeyError, OSError, TypeError, IndexError, AttributeError, subprocess.TimeoutExpired, RecursionError) as error:
        if isinstance(error,ValueError) and not isinstance(error,(json.JSONDecodeError,UnicodeError)):
            return [str(error)]
        return ['答卷、工作区交付件或实际执行结果无效 (' + type(error).__name__ + ')']
    return []
