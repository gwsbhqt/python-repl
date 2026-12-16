"""Exercise the MCP App resource, its real kernel tools, and the iframe transport."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from mcp.shared.memory import create_connected_server_and_client_session

from python_repl import manager as manager_module
from python_repl.protocol import mcp_server as server
from python_repl.manager import KernelManager

PANEL = Path(__file__).resolve().parents[1] / "src" / "python_repl" / "ui" / "panel.html"


@contextmanager
def standalone_panel(manager: KernelManager):
    env = {"HOME": str(manager.data_dir.parent), "PATH": os.environ.get("PATH", os.defpath),
           "PLUGIN_DATA": str(manager.data_dir)}
    with patch.object(server._default_server, "manager", manager), patch.dict(os.environ, env, clear=True):
        yield


class PanelTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_panel_and_real_kernel_actions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            skill = root / "skills" / "fixture-reader"
            package = skill / "src" / "fixture_reader"
            package.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: fixture-reader\ndescription: Fixture\n---\n")
            (package / "__init__.py").write_text("import fixture_dependency")
            manager = KernelManager(data_dir=root / "data", skill_roots=[skill.parent], project_skill_roots=[])
            self.addAsyncCleanup(manager.shutdown_all)
            with standalone_panel(manager):
                async with create_connected_server_and_client_session(server.mcp) as client:
                    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                    for name in ("kernel_state", "app_kernel_action"):
                        self.assertIn("restart", tools[name].inputSchema["properties"]["action"]["enum"])
                    entry = tools["open_kernel_panel"].meta
                    uri = entry["ui"]["resourceUri"]
                    self.assertIn("resourceUri", entry["ui"])
                    from agy_adapter.server import AGY_PANE_META
                    self.assertEqual(AGY_PANE_META["com.google.antigravity/ui"]["entrypoints"][0]["type"], "aux_pane")
                    for name in ("app_kernel_overview", "app_kernel_action"):
                        self.assertEqual(tools[name].meta["ui"]["visibility"], ["app"])
                    resource, = (await client.read_resource(uri)).contents
                    self.assertEqual(resource.mimeType, "text/html;profile=mcp-app")
                    self.assertEqual(resource.text, PANEL.read_text(encoding="utf-8"))

                    async def call(name, **args):
                        reply = await client.call_tool(name, args)
                        self.assertFalse(reply.isError, reply.content)
                        return reply.structuredContent

                    code = 'sample = "<mark> & text"'
                    await call("run", kernel="sample", cwd=folder, code=code)
                    overview = await call("app_kernel_overview")
                    self.assertEqual(await call("open_kernel_panel"), overview)
                    initial_kernel = overview["kernels"][0]
                    self.assertEqual(initial_kernel["name"], "sample")
                    self.assertIn("fixture_dependency", initial_kernel["skills_failed"]["fixture_reader"])
                    self.assertEqual(overview["history"][0]["code_preview"], code)
                    (skill / "src" / "fixture_dependency.py").touch()
                    await call("run", kernel="sample", code="await skills.retry('fixture-reader')")
                    refreshed = (await call("app_kernel_overview"))["kernels"][0]
                    self.assertIn("fixture_reader", refreshed["skills_loaded"])
                    self.assertNotIn("skills_failed", refreshed)
                    for action, field in (("vars", "names"), ("snapshot", "saved"), ("restore", "restored")):
                        result = await call("app_kernel_action", kernel="sample", action=action)
                        self.assertIn("sample", result[field])
                    stopped = await call("kernel_state", kernel="inactive", action="restart")
                    self.assertEqual(stopped["status"], "error")
                    self.assertFalse(stopped["original_kept"])
                    await call("run", kernel="sample", code="blocked = (x for x in [7])")
                    refused = await call("app_kernel_action", kernel="sample", action="restart")
                    self.assertEqual(refused["status"], "error")
                    self.assertTrue(refused["original_kept"])
                    self.assertIn("blocked", [item["name"] for item in refused["skipped"]])
                    self.assertEqual((await call("run", kernel="sample", code="next(blocked)"))["result"], "7")
                    await call("run", kernel="sample", code="del blocked\nprevious_pid = os.getpid()")
                    restarted = await call("app_kernel_action", kernel="sample", action="restart")
                    self.assertEqual(restarted["status"], "ok")
                    self.assertIn("sample", restarted["restored"])
                    checked = await call("run", kernel="sample", code="(previous_pid != os.getpid(), sample)")
                    self.assertEqual(checked["result"], str((True, "<mark> & text")))
                    await call("app_kernel_action", kernel="sample", action="reset")
                    self.assertEqual((await call("app_kernel_overview"))["kernels"], [])

    async def test_history_times_queue_startup_snapshot_and_result_collection(self):
        class Clock:
            seconds = 0

            def monotonic(self):
                return self.seconds

            def time(self):
                return time.time()

        clock = Clock()
        with tempfile.TemporaryDirectory() as folder:
            manager = KernelManager(data_dir=Path(folder), skill_roots=[], project_skill_roots=[])
            original_ensure, original_save = manager._ensure_kernel, manager._save_snapshot
            original_receipt = manager_module._output_receipt

            async def start_kernel(*args, **kwargs):
                kernel = await original_ensure(*args, **kwargs)
                clock.seconds += 2
                return kernel

            async def save(*args):
                saved = await original_save(*args)
                clock.seconds += 3
                return saved

            def receipt(*args):
                result = original_receipt(*args)
                clock.seconds += 5
                return result

            lock = manager._locks.setdefault("default", asyncio.Lock())
            try:
                with (patch.object(manager_module, "time", clock), patch.object(manager, "_ensure_kernel", start_kernel),
                      patch.object(manager, "_save_snapshot", save), patch.object(manager_module, "_output_receipt", receipt)):
                    async with lock:
                        running = asyncio.create_task(manager.run_code("sum([3, 5])", cwd=Path(folder)))
                        await asyncio.sleep(0)  # Let run_code reach the occupied lock.
                        clock.seconds += 7
                    self.assertEqual((await running)["result"], "8")
                    cell, = manager.get_overview()["history"]
                    self.assertEqual(cell["duration_ms"], 0)
                    self.assertEqual(cell["total_duration_ms"], 17_000)
            finally:
                await manager.shutdown_all()

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the panel's kernel card renderer")
    def test_kernel_card_shows_loaded_skills_and_bounds_each_failure(self):
        html = PANEL.read_text(encoding="utf-8")
        renderer = re.search(r"    function kernelCard\(kernel\) \{.*?\n    \}", html, re.S)[0]
        checks = r"""
const assert = require('node:assert/strict');
const host = {supports: () => false};
function element(tag, text) {
  return {text, children: [], append(...nodes) { this.children.push(...nodes); }};
}
const kernel = {name: 'fixture', alive: true, python: '3', skills_loaded: ['ready']};
const failed = kernelCard({...kernel, skills_failed: {reader: 'x'.repeat(250)}});
assert.equal(failed.children[1].text, 'Loaded skills: ready');
assert.equal(failed.children[2].text, 'Failed to import reader: ' + 'x'.repeat(199) + '…');
const recovered = kernelCard({...kernel, skills_loaded: ['reader', 'ready']});
assert.equal(recovered.children[1].text, 'Loaded skills: reader, ready');
assert.equal(recovered.children.length, 2);
"""
        result = subprocess.run(["node", "-"], input=renderer + checks, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the panel's restart control")
    def test_restart_button_reports_only_the_selected_kernels_completed_restart(self):
        html = PANEL.read_text(encoding="utf-8")
        functions = [re.search(rf"    function {name}\(.*?\n    \}}", html, re.S)[0]
                     for name in ("restartMessage", "kernelCard")]
        checks = r"""
const assert = require('node:assert/strict');
let reply, request;
const busy = new Set(), status = {};
const host = {supports: () => true, tool: async (...args) => { request = args; return reply; }};
const byId = () => status, unpack = value => value, refresh = async () => {};
function element(tag, text) {
  return {text, dataset: {}, children: [], append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; }, setAttribute() {}};
}
function button(label, click) { return {...element('button', label), click}; }
function controls(alive) {
  const card = kernelCard({name: 'analysis', alive, python: '3', skills_loaded: []});
  return card.children.at(-2).children;
}
async function check() {
  assert.equal(controls(false).some(control => control.text === 'Restart'), false);
  const restart = controls(true).find(control => control.text === 'Restart');
  reply = {kernel: 'analysis', status: 'ok', restored: ['rows', 'total']};
  await restart.click();
  assert.deepEqual(request, ['app_kernel_action', {action: 'restart', kernel: 'analysis'}]);
  assert.match(status.textContent, /Restarted analysis.*2 variables/);
  assert.equal(restartMessage("analysis", {...reply, restored: ["rows"]}), "Restarted analysis. Restored 1 variable.");
  for (const field of ['skipped', 'failed']) {
    reply = {kernel: 'analysis', status: 'error', original_kept: true, error: 'Restart stopped.',
             [field]: [{name: 'unfinished', reason: 'fixture reason'}]};
    await assert.rejects(restart.click(), /Restart stopped.*original kernel is still running.*unfinished.*fixture reason/);
    assert.equal(status.textContent, '');
  }
  reply = {kernel: 'analysis', status: 'partial', failed: [{name: 'rows', reason: 'missing'}]};
  await assert.rejects(restart.click(), /complete restart.*rows.*missing/);
  reply = {kernel: 'analysis', status: 'accepted'};
  await assert.rejects(restart.click(), /confirm a complete restart/);
}
check().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input="\n".join(functions) + checks, text=True,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the panel's browser-independent message transport")
    def test_parent_protocol_and_advertised_capabilities(self):
        bridge = re.search(r'<script id="mcp-bridge">(.*?)</script>', PANEL.read_text(encoding="utf-8"), re.S)[1]
        checks = r"""
const assert = require('node:assert/strict');
async function check() {
  const sent = [], seen = [];
  const parent = {postMessage: (msg, target) => sent.push({msg, target})};
  let receive;
  const view = {parent, addEventListener: (_, listener) => { receive = listener; }};
  const connection = panelHost(view, (method) => seen.push(method));
  const origin = 'https://host.invalid';
  function deliver(data, source = parent, from = origin) { receive({source, origin: from, data}); }
  const starting = connection.initialize();
  const init = sent[0].msg;
  assert.equal(init.method, 'ui/initialize');
  const result = {protocolVersion: init.params.protocolVersion, hostCapabilities: {message: {image: {}}}};
  const reply = {jsonrpc: '2.0', id: init.id, result};
  deliver(reply, {});
  deliver({...reply, jsonrpc: '1.0'});
  deliver({...reply, error: {message: 'ambiguous reply'}});
  await Promise.resolve();
  assert.equal(sent.length, 1);
  deliver(reply);
  await starting;
  assert.equal(sent[1].msg.method, 'ui/notifications/initialized');
  assert.equal(sent[1].target, origin);
  const event = {jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: {}};
  deliver(event, {}, origin);
  deliver(event, parent, 'https://other.invalid');
  deliver({...event, jsonrpc: '1.0'});
  deliver(event);
  assert.deepEqual(seen, [event.method]);
  assert.throws(() => connection.tool('app_kernel_overview'), /kernel controls/);
  assert.throws(() => connection.sendText('message', 'ui/message', 'sample'), /text/);
  assert.equal(sent.length, 2);
  const other = panelHost(view, () => {});
  const incompatible = other.initialize();
  deliver({jsonrpc: '2.0', id: sent.at(-1).msg.id, result: {...result, protocolVersion: 'unsupported'}});
  await assert.rejects(incompatible, /protocol version/);
  for (const frame of [{}, {parent: null}]) {
    frame.addEventListener = () => {};
    if (!('parent' in frame)) frame.parent = frame;
    await assert.rejects(panelHost(frame, () => {}).initialize(), /inside an MCP Apps host/);
  }
}
check().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=bridge + checks, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def _run_panel_ui(self, body_js: str, *, server_tools: bool = True) -> None:
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", PANEL.read_text(encoding="utf-8"), re.S)
        caps = "{serverTools: {}}" if server_tools else "{}"
        harness = f"""
const assert = require('node:assert/strict');
const nodes = new Map();
function makeNode(tag, id) {{
  const n = {{tagName: tag.toUpperCase(), id, textContent: '', hidden: false, disabled: false, value: '', dataset: {{}},
    children: [], listeners: {{}}, style: {{setProperty(){{}}}},
    append(...xs) {{
      for (const x of xs) this.children.push(typeof x === 'string' ? {{textContent: x, children: []}} : x);
      if (this.tagName === 'SELECT' && this.children.length && !this.children.some(c => c.value === this.value)) this.value = this.children[0].value;
    }},
    replaceChildren(...xs) {{ this.children = []; this.append(...xs); }},
    addEventListener(ev, fn) {{ (this.listeners[ev] ||= []).push(fn); }},
    setAttribute() {{}}, querySelector() {{}}, getBoundingClientRect() {{ return {{height: 100}}; }}}};
  if (id) nodes.set(id, n);
  return n;
}}
for (const id of ['refresh','attach','filter','filter-label','filter-text','history-title','status','error','kernels','history']) makeNode(id === 'filter' ? 'select' : 'div', id);
let receiveFn;
const pending = [];
const parent = {{postMessage(msg) {{
  if (msg.method === 'ui/initialize') setTimeout(() => receiveFn({{source: parent, origin: 'https://h.invalid',
    data: {{jsonrpc: '2.0', id: msg.id, result: {{protocolVersion: '2026-01-26', hostCapabilities: {caps}}}}}}}), 0);
  else if (msg.method === 'tools/call') pending.push({{id: msg.id, args: msg.params.arguments}});
}}}};
const window = {{parent, addEventListener(ev, fn) {{ if (ev === 'message') receiveFn = fn; }}}};
const document = {{documentElement: nodes.get('status'), body: nodes.get('status'), getElementById: id => nodes.get(id), createElement: t => makeNode(t)}};
function Option(t, v) {{ const o = makeNode('option'); o.textContent = t; o.value = v ?? t; return o; }}
const deliver = (id, sc) => receiveFn({{source: parent, origin: 'https://h.invalid', data: {{jsonrpc: '2.0', id, result: {{structuredContent: sc}}}}}});
const pushResult = (params) => receiveFn({{source: parent, origin: 'https://h.invalid', data: {{jsonrpc: '2.0', method: 'ui/notifications/tool-result', params}}}});
const dump = n => n.children?.length ? n.children.map(dump).join(' | ') : (n.textContent || '');
{scripts[0]}
{scripts[1]}
{body_js}
"""
        result = subprocess.run(["node", "-"], input=harness, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    async def test_history_reports_diagnostics_and_output_truncation_like_card(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manager = KernelManager(data_dir=root / "data", skill_roots=[], project_skill_roots=[])
            try:
                await manager.run_code("\n".join(f"v_{i:03d} = {i}" for i in range(268)) + "\nimport glob", cwd=root)
                snap = await manager.kernel_state("snapshot", cwd=root)
                self.assertEqual(snap["status"], "ok")
            finally:
                await manager.shutdown_all()

            reopened = KernelManager(data_dir=root / "data", skill_roots=[], project_skill_roots=[])
            try:
                diag_only = await reopened.run_code("print('short ok')\n42", cwd=root)
                self.assertTrue(diag_only["details_truncated"])
                self.assertFalse(diag_only["output_truncated"])
                diag_history = reopened.get_overview()["history"]
            finally:
                await reopened.shutdown_all()

            reopened_both = KernelManager(data_dir=root / "data", skill_roots=[], project_skill_roots=[])
            try:
                both = await reopened_both.run_code("print('甲' * 9000)", cwd=root)
                self.assertTrue(both["details_truncated"])
                self.assertTrue(both["output_truncated"])
                both_history = reopened_both.get_overview()["history"]
            finally:
                await reopened_both.shutdown_all()

            history = both_history + diag_history
            self.assertEqual([(h["truncated"], h["details_truncated"]) for h in history], [(True, True), (False, True)])

        if not shutil.which("node"):
            return
        self._run_panel_ui(f"""
renderOverview({{kernels: [], history: {json.dumps(history)}}});
const rendered = nodes.get('history').children.map(dump);
assert.match(rendered[0], /ok · output truncated · diagnostics truncated/);
assert.match(rendered[1], /ok · diagnostics truncated/);
assert.doesNotMatch(rendered[1], /output truncated/);
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the panel's interactive filter logic")
    async def test_panel_filter_retained_history_readonly_scope_and_push_guards(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manager = KernelManager(data_dir=root / "data", skill_roots=[], project_skill_roots=[])
            self.addAsyncCleanup(manager.shutdown_all)
            with standalone_panel(manager):
                async with create_connected_server_and_client_session(server.mcp) as client:
                    async def call(name, **args):
                        reply = await client.call_tool(name, args)
                        self.assertFalse(reply.isError, reply.content)
                        return reply.structuredContent

                    await call("run", kernel="saved_only", cwd=folder, code="s_var = 1")
                    await call("kernel_state", kernel="saved_only", action="snapshot")
                    await manager.shutdown_all()
                    manager._history.clear()
                    manager._recorded_kernels.clear()

                    await call("run", kernel="A", cwd=folder, code="a_var = 'hit_A'")
                    for i in range(21):
                        await call("run", kernel="B", cwd=folder, code=f"b_{i} = {i}")

                    ov_default = await call("app_kernel_overview")
                    self.assertEqual(len(ov_default["history"]), 20)
                    self.assertEqual({row["kernel"] for row in ov_default["history"]}, {"B"})
                    self.assertNotIn("recorded_kernels", ov_default)
                    self.assertNotIn("history_filter_recorded", ov_default)

                    ov_a = await call("app_kernel_overview", kernel="A")
                    self.assertEqual([(r["kernel"], r["code_preview"]) for r in ov_a["history"]], [("A", "a_var = 'hit_A'")])
                    self.assertTrue(ov_a["history_filter_recorded"])

                    ov_b = await call("app_kernel_overview", kernel="B")
                    self.assertEqual(len(ov_b["history"]), 20)

                    ov_saved = await call("app_kernel_overview", kernel="saved_only")
                    self.assertEqual(ov_saved["history"], [])
                    self.assertFalse(ov_saved["history_filter_recorded"])

                    for i in range(21, 121):
                        await call("run", kernel="B", cwd=folder, code=f"b_{i} = {i}")
                    ov_a_evicted = await call("app_kernel_overview", kernel="A")
                    self.assertEqual(ov_a_evicted["history"], [])
                    self.assertTrue(ov_a_evicted["history_filter_recorded"])

            payloads = json.dumps({
                "ov_default": ov_default, "ov_a": ov_a, "ov_b": ov_b,
                "ov_saved": ov_saved, "ov_a_evicted": ov_a_evicted,
            })
            self._run_panel_ui(f"""
const payloads = {payloads};
async function run() {{
  const tick = () => new Promise(r => setTimeout(r, 15));
  await tick();
  deliver(pending.shift().id, payloads.ov_default);
  await tick();
  const f = nodes.get('filter');
  assert.deepEqual(f.children.map(o => o.value), ['', 'A', 'B', 'saved_only']);
  assert.equal(nodes.get('filter-text').textContent, 'Kernel');

  f.value = 'A'; f.listeners.change.forEach(fn => fn());
  const reqA = pending.shift();
  assert.equal(dump(nodes.get('history')), 'Loading recent cells for A…');
  assert.deepEqual(reqA.args, {{kernel: 'A'}});
  deliver(reqA.id, payloads.ov_a);
  await tick();
  assert.match(dump(nodes.get('history').children[0]), /hit_A/);

  // B -> All followed by a late B push must keep All selected, not switch back to B.
  f.value = 'B'; f.listeners.change.forEach(fn => fn());
  deliver(pending.shift().id, payloads.ov_b);
  await tick();
  f.value = ''; f.listeners.change.forEach(fn => fn());
  const reqAll = pending.shift();
  assert.deepEqual(reqAll.args, {{}});
  deliver(reqAll.id, payloads.ov_default);
  await tick();
  pushResult({{structuredContent: payloads.ov_b}});
  await tick();
  assert.equal(f.value, '');
  deliver(pending.shift().id, payloads.ov_default);
  await tick();
  assert.equal(f.value, '');

  // Bad push error must be caught and shown in #error.
  pushResult({{isError: true, content: [{{type: 'text', text: 'Push rejected'}}]}});
  await tick();
  assert.equal(nodes.get('error').hidden, false);
  assert.equal(nodes.get('error').textContent, 'Push rejected');

  // Rapid A -> B out-of-order resolution keeps B.
  f.value = 'A'; f.listeners.change.forEach(fn => fn());
  const raceA = pending.shift();
  f.value = 'B'; f.listeners.change.forEach(fn => fn());
  const raceB = pending.shift();
  deliver(raceB.id, payloads.ov_b);
  await tick();
  deliver(raceA.id, payloads.ov_a);
  await tick();
  assert.equal(f.value, 'B');

  f.value = 'A'; f.listeners.change.forEach(fn => fn());
  deliver(pending.shift().id, {{status:'error', error:'History request failed'}});
  await tick();
  assert.equal(dump(nodes.get('history')), 'Could not load recent cells for A.');
  assert.equal(nodes.get('error').textContent, 'History request failed');

  f.value = 'saved_only'; f.listeners.change.forEach(fn => fn());
  deliver(pending.shift().id, payloads.ov_saved);
  await tick();
  assert.match(dump(nodes.get('history').children[0]), /ever run on saved_only/);

  f.value = 'A'; f.listeners.change.forEach(fn => fn());
  deliver(pending.shift().id, payloads.ov_a_evicted);
  await tick();
  assert.match(dump(nodes.get('history').children[0]), /last 100 retained cells/);
}}
run().catch(e => {{ console.error(e); process.exit(1); }});
""")
            # Read-only host: limits filter to returned 20 cells, labels scope, and never claims eviction.
            ro_mixed = {**ov_default, "history": [ov_a["history"][0], *ov_default["history"][:19]]}
            self._run_panel_ui(f"""
const ovDefault = {json.dumps(ov_default)};
const roMixed = {json.dumps(ro_mixed)};
async function run() {{
  const tick = () => new Promise(r => setTimeout(r, 15));
  await tick();
  pushResult({{structuredContent: ovDefault}});
  await tick();
  const f = nodes.get('filter');
  assert.equal(nodes.get('history-title').textContent, 'Recent cells (shown 20)');
  assert.equal(nodes.get('filter-text').textContent, 'Kernel (these 20)');
  assert.deepEqual(f.children.map(o => o.value), ['', 'B']);

  // Select A when A is in a 20-cell slice, then a newer 20-cell push drops A: must state read-only scope.
  pushResult({{structuredContent: roMixed}});
  await tick();
  f.value = 'A'; f.listeners.change.forEach(fn => fn());
  pushResult({{structuredContent: ovDefault}});
  await tick();
  const emptyMsg = dump(nodes.get('history').children[0]);
  assert.match(emptyMsg, /20 recent cells shown here.*read-only/);
  assert.doesNotMatch(emptyMsg, /cleared by the service/);

  // Switching back to All and getting a late B push does not flip back to B.
  f.value = ''; f.listeners.change.forEach(fn => fn());
  pushResult({{structuredContent: {json.dumps(ov_b)}}});
  await tick();
  assert.equal(f.value, '');
}}
run().catch(e => {{ console.error(e); process.exit(1); }});
""", server_tools=False)
