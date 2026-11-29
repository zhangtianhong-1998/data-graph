"""Harness composition/accounting tests; no external model endpoint is contacted."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
import yaml

from lightgraph.construction.harness import HarnessOptions, profile_patch, prepare_runtime, run_goal


def options(**changes):
    return HarnessOptions(model="local-model", base_url="http://127.0.0.1:9/v1", **changes)


def test_profile_is_domain_only_and_uses_native_dsh_compaction_defaults(tmp_path):
    patch = profile_patch(tmp_path / "config.yaml", tmp_path, options(),
                          ("sdk-app-startup", "persistent-bash", "surprise-web-tool",
                           "tool-fs", "image-offload", "token-meter", "compaction-basic",
                           "tool-registry-native", "session-checkpoint-policy", "system-prompt"))
    assert {p["id"] for p in patch if p.get("disabled")} == {
        "persistent-bash", "surprise-web-tool", "tool-fs", "image-offload"}
    # Default 1M window preserves untouched DSH native compaction (80% threshold, 16% retain, auto: true)
    # and native retryPolicy (5 retries), without inserting duplicate token-meter/compaction-basic rows.
    assert not any(p.get("id") == "compaction-basic" for p in patch if "insert" not in p)
    plugins = {p["id"]: p for p in patch[-1]["insert"]}
    assert "graph-token-meter" not in plugins and "graph-compaction" not in plugins
    skill = plugins["graph-skill-filesystem"]["config"]
    assert skill["includeDefaultRoots"] is False
    assert Path(skill["customSkillDirs"][0]).parts[-2:] == ("construction", "skills")
    retention = plugins['graph-context-retention']['config']
    assert retention['maxPayloadTokens'] == 16384
    assert plugins['graph-tool-pruner']['config']['thresholdChars'] > 16384 * 4
    assert plugins['graph-context-contract']['config']['summaryMaxTokens'] == 65536
    provider = plugins["graph-provider"]["config"]["providers"]["graph-model"]
    assert provider["api"] == "openai-completions"
    assert provider["timeoutMs"] == 800000
    assert "retryPolicy" not in provider

    # Narrow windows clamp only headroomTokens/maxTokens so DSH 80%/16% ratios never fail config validation.
    narrow_patch = profile_patch(tmp_path / "config.yaml", tmp_path,
                                 options(max_input_tokens=122880, max_output_tokens=8192, retries=0))
    narrow_compaction = next(p["config"] for p in narrow_patch if p.get("id") == "compaction-basic")
    assert "thresholdRatio" not in narrow_compaction and "retainRatio" not in narrow_compaction
    assert narrow_compaction["headroomTokens"] == 8192
    narrow_provider = next(p for p in narrow_patch[-1]["insert"] if p["id"] == "graph-provider")
    assert narrow_provider["config"]["providers"]["graph-model"]["retryPolicy"] == {
        "mode": "normal", "maxRetries": 0}

    # Explicit working_context_tokens remains an internal/test seam for deterministic compaction tests.
    override_patch = profile_patch(tmp_path / "config.yaml", tmp_path, options(working_context_tokens=32768))
    override_compaction = next(p["config"] for p in override_patch if p.get("id") == "compaction-basic")
    assert override_compaction["auto"] is True
    assert override_compaction["thresholdRatio"] * (1048576 + 65536) == 32768
    assert override_compaction["retainTokens"] == 8192


def test_secrets_are_not_written_into_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DSN", "postgres://private_password")
    monkeypatch.setenv("OPENAI_API_KEY", "private_api_key")
    config = tmp_path / "config.yaml"
    config.write_text("goal: demo\n")
    patch = prepare_runtime(config, tmp_path, options(), inspect_base=False)
    text = patch.read_text()
    assert "private_password" not in text and "private_api_key" not in text
    assert "SOURCE_DSN" not in text and "OPENAI_API_KEY" in text


@pytest.mark.parametrize("windows,virtualenv", [(True, False), (True, True), (False, True)])
def test_launcher_resolves_current_python_script_directory(tmp_path, monkeypatch, windows, virtualenv):
    """setup-python Windows installs python.exe above its Scripts directory."""
    import lightgraph.construction.harness as harness
    import lightgraph.construction.launcher as launcher
    vendor = tmp_path / "vendor"
    for file in [vendor / "node_modules/tsx/dist/esm/index.mjs",
                 vendor / "python/sdk/src/deepseek_harness/__init__.py"]:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    prefix = tmp_path / "Python with spaces"
    scripts = prefix / ("Scripts" if windows else "bin")
    scripts.mkdir(parents=True)
    executable = (scripts if virtualenv else prefix) / ("python.exe" if windows else "python")
    binary = scripts / ("lightgraph-harness.exe" if windows else "lightgraph-harness")
    executable.touch(); binary.touch()
    monkeypatch.setattr(launcher, "vendor_root", lambda: vendor)
    monkeypatch.setattr(harness, "os", SimpleNamespace(name="nt" if windows else "posix"))
    monkeypatch.setattr(harness.sys, "executable", str(executable))
    monkeypatch.setattr(harness.sysconfig, "get_path", lambda key: str(scripts) if key == "scripts" else None)
    resolved = harness.resolved_options(options())
    assert resolved.dsh_bin == str(binary)
    assert resolved.sdk_source == str(vendor / "python/sdk/src")


def test_run_uses_sdk_sessions_without_legacy_loop(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("goal: demo\n")
    seen = {}
    @dataclass
    class Notification:
        method: str = "session.event"
    class SDK:
        def __init__(self, **kwargs): seen.update(kwargs)
        def __enter__(self): return self
        def __exit__(self, *args): seen["closed"] = True
        def run(self, prompt, session_id, on_notification):
            seen["prompt"] = prompt
            on_notification(Notification())
            return SimpleNamespace(session_id=session_id, final_response="candidate saved", finish_reason="completed")
    events = []
    result = run_goal("发现目标涉及的实体和关系", config, tmp_path, options(),
                      session_id="resume-1", sdk_factory=SDK, on_event=events.append)
    assert seen["profile"] == "sdk-minimal"
    assert seen["provider"] == "graph-model"
    assert seen["dsh_home"] == str(tmp_path / "harness")
    assert seen["prompt"] == "发现目标涉及的实体和关系"
    assert result["session_id"] == "resume-1"
    assert result["graph_acceptance"] == "read_published_artifact"
    assert seen["closed"] and events == [{"method": "session.event"}]


@pytest.mark.parametrize("cancel", [True, False])
def test_cancel_and_deadline_close_blocked_runtime_and_preserve_history(tmp_path, cancel):
    config = tmp_path / "config.yaml"
    config.write_text("goal: demo\n")
    history = tmp_path / "history.yaml"
    history.write_text("saved: true\n")
    closed = threading.Event()
    class SDK:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): self.close()
        def close(self): closed.set()
        def run(self, *args, **kwargs):
            assert closed.wait(3)
            raise RuntimeError("transport closed")
    started = time.monotonic()
    result = run_goal("test", config, tmp_path, options(max_run_seconds=0.15),
                      sdk_factory=SDK, cancel_requested=lambda: cancel and time.monotonic() - started > 0.05)
    assert result["finish_reason"] == ("cancelled" if cancel else "time_budget_exhausted")
    assert closed.is_set() and history.read_text() == "saved: true\n"


def test_http_mcp_keeps_authorization_out_of_yaml(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_AUTH", "private-bridge-token")
    config = tmp_path / "config.yaml"
    config.write_text("goal: demo\n")
    patch = prepare_runtime(config, tmp_path, options(), inspect_base=False,
                            mcp_url="http://127.0.0.1:8123/mcp", mcp_token_env="GRAPH_AUTH")
    assert "private-bridge-token" not in patch.read_text()
    profile = profile_patch(config, tmp_path, options(),
                            mcp_url="http://127.0.0.1:8123/mcp", mcp_token_env="GRAPH_AUTH")
    bridge = next(row for row in profile[-1]["insert"] if row["id"] == "graph-domain-tools")["config"]
    assert bridge["transport"] == "streamable-http" and "command" not in bridge
    assert bridge['toolCallTimeoutMs'] == (options().max_run_seconds + 30) * 1000
    assert bridge['toolCallTimeoutMs'] > options().timeout_seconds * 1000
    with pytest.raises(ValueError):
        profile_patch(config, tmp_path, options(), mcp_url="http://example.org/mcp", mcp_token_env="GRAPH_AUTH")


def test_budget_plugin_counts_all_dispatches_and_denies_foreign_tools(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to execute the Harness plugin")
    module = Path(__file__).parents[1] / "construction/runtime/run-budget.mjs"
    script = tmp_path / "test.mjs"
    script.write_text("""
import { apply } from MODULE
const hooks = new Map()
let guard
const ctx = { on: (name, fn) => hooks.set(name, fn), tokenMeter: {estimateMessage:()=>0}, tools: {
  guard: fn => { guard = fn }, getAll: () => [
    { name: 'mcp__graph__describe_sources' }, { name: 'bash' }, { name: 'skill' }]
} }
apply(ctx, { maxCalls: 2, maxRunSeconds: 60, output: OUTPUT })
let allowed
await hooks.get('agent/pre-step')({agent:{ctx:{tools:{restrict: x => {allowed=x.allow}}}}}, async()=>{})
let network = 0
async function* next() { network++; yield {type:'text', text:'ok'} }
for (const purpose of ['agent', 'summary']) {
  for await (const chunk of hooks.get('llm/stream')({purpose}, next)) {}
}
let code
try { for await (const chunk of hooks.get('llm/stream')({purpose:'retry'}, next)) {} }
catch (error) { code=error.code }
console.log(JSON.stringify({network, code, allowed, denied:guard({name:'bash'})}))
""".replace("MODULE", json.dumps(module.as_uri())).replace("OUTPUT", json.dumps(str(tmp_path / "budget.yaml"))))
    run = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=20, check=True)
    result = json.loads(run.stdout)
    assert result == {"network": 2, "code": "construction_call_budget_exhausted",
                      "allowed": ["mcp__graph__describe_sources", "skill"],
                      "denied": "construction_tool_not_allowed"}
    assert yaml.safe_load((tmp_path / "budget.yaml").read_text())["calls"] == 2


@pytest.mark.parametrize('detail', ['MCP error -32001: Request timed out',
    'Session not found', 'fetch failed: ECONNRESET'])
def test_graph_transport_failure_bounds_history_search_and_never_replays(tmp_path, detail):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node required')
    module = Path(__file__).parents[1] / 'construction/runtime/run-budget.mjs'
    script = tmp_path / 'test.mjs'
    script.write_text("""
import { apply } from MODULE
const hooks = new Map(); let guard
const ctx = {on:(name, fn)=>hooks.set(name,fn), tools:{guard:fn=>{guard=fn}},
  tokenMeter:{estimateMessage:()=>0}}
apply(ctx,{maxCalls:1000,maxRunSeconds:600,output:OUTPUT})
const exec = {name:'mcp__graph__validate_graph_draft'}
hooks.get('tools/result')(exec, {isError:false,content:[{text:'same_identity_conflicting_label'}]})
const businessGuard = guard(exec)
hooks.get('tools/result')(exec, {isError:true,content:[{type:'text',text:DETAIL}]})
let network = 0, code
async function* next(){network++;yield {type:'finish',reason:{kind:'stop'}}}
for(let i=0;i<20;i++){
  // Even if the Agent keeps searching historical records, its next model
  // request consumes the same two-dispatch closeout allowance.
  if(guard({name:'session_event_search'}))throw new Error('history tool lost')
  try {for await(const _ of hooks.get('llm/stream')({purpose:'agent'},next)){}}
  catch(error){code=error.code;break}
}
console.log(JSON.stringify({network,code,businessGuard:businessGuard??null,graphGuard:guard(exec)}))
""".replace('MODULE', json.dumps(module.as_uri())).replace('OUTPUT', json.dumps(str(tmp_path/'budget.yaml')))
        .replace('DETAIL', json.dumps(detail)))
    result = subprocess.run([node, str(script)], capture_output=True, text=True, check=True, timeout=20)
    assert json.loads(result.stdout) == {'network': 2, 'code': 'construction_tool_transport_failed',
        'businessGuard': None, 'graphGuard': 'construction_tool_transport_failed'}
    assert yaml.safe_load((tmp_path/'budget.yaml').read_text())['stop_reason'] == 'construction_tool_transport_failed'


def test_native_summary_truncations_expand_once_then_stop_boundedly(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node required')
    runtime = Path(__file__).parents[1] / 'construction/runtime'
    skill = tmp_path/'SKILL.md'
    skill.write_text('Build from authorized evidence.')
    script = tmp_path/'test.mjs'
    script.write_text("""
import {apply as contract} from CONTRACT
import {apply as budget} from BUDGET
const hooks = new Map()
const ctx = {on:(name,fn)=>{hooks.set(name,[...(hooks.get(name)??[]),fn])},
  systemPrompt:{section:()=>{}},tools:{guard:()=>{}},tokenMeter:{estimateMessage:()=>0}}
contract(ctx,{skillPath:SKILL,summaryMaxTokens:16384})
budget(ctx,{maxCalls:1000,maxRunSeconds:60,output:OUTPUT})
let network=0,code;const caps=[]
async function* dispatch(options) {
  const steps=hooks.get('llm/stream')
  const next=i=>i===steps.length?(async function*(){
    network++;caps.push(options.maxTokens)
    yield {type:'finish',reason:{kind:'max-tokens'}}
  })():steps[i](options,()=>next(i+1))
  yield* next(0)
}
for(let i=0;i<20;i++) {
  try {for await(const _ of dispatch({purpose:'compaction',maxTokens:8192,messages:[]})){}}
  catch(error){code=error.code;break}
}
const summaryCalls=network
// No fourth attempt at the same incomplete checkpoint. Ordinary Agent work
// still gets two dispatches to explain the gap using the retained history.
for(let i=0;i<3;i++) {
  try {for await(const _ of dispatch({purpose:'agent',maxTokens:65536,messages:[]})){}}
  catch(error){code=error.code;break}
}
console.log(JSON.stringify({network,summaryCalls,code,caps}))
""".replace('CONTRACT', json.dumps((runtime/'context-contract.mjs').as_uri()))
        .replace('BUDGET', json.dumps((runtime/'run-budget.mjs').as_uri()))
        .replace('SKILL', json.dumps(str(skill))).replace('OUTPUT',json.dumps(str(tmp_path/'budget.yaml'))))
    result = subprocess.run([node, str(script)], capture_output=True, text=True, check=True, timeout=20)
    assert json.loads(result.stdout) == {'network': 5, 'summaryCalls': 3,
        'code': 'construction_compaction_failed', 'caps': [8192, 16384, 16384, 65536, 65536]}


@pytest.mark.parametrize("change", [dict(max_calls=0), dict(max_calls=1.5), dict(retries=True),
                                    dict(base_url="http://user:password@localhost/v1"),
                                    dict(api_key_env="bad;command")])
def test_invalid_runtime_settings_rejected(change):
    with pytest.raises(ValueError):
        HarnessOptions(**{"model": "m", "base_url": "http://localhost/v1", **change})


def test_preparation_time_reduces_runtime_budget(tmp_path, monkeypatch):
    import lightgraph.construction.harness as harness
    from lightgraph.errors import LightGraphError
    config = tmp_path / "config.yaml"
    config.write_text("goal: demo\n")
    original = harness.prepare_runtime
    def prepare(*args, **kwargs):
        time.sleep(0.03)
        return original(*args, **kwargs)
    monkeypatch.setattr(harness, "prepare_runtime", prepare)
    with pytest.raises(LightGraphError, match="construction_time_budget_exhausted"):
        run_goal("test", config, tmp_path, options(max_run_seconds=0.01),
                 sdk_factory=lambda **kwargs: pytest.fail("expired preparation must not start runtime"))


def test_real_runtime_requires_parent_owned_mcp_instead_of_reopening_summary(tmp_path):
    from lightgraph.errors import LightGraphError
    config = tmp_path / "config.yaml"
    config.write_text("goal: sanitized launch summary\n")
    with pytest.raises(LightGraphError, match="construction_mcp_required"):
        run_goal("goal", config, tmp_path, options())


def test_windows_bootstrap_does_not_execute_batch_shim(tmp_path):
    from importlib.util import module_from_spec, spec_from_file_location
    path = Path(__file__).parents[3] / "scripts/bootstrap_harness.py"
    spec = spec_from_file_location("bootstrap_harness", path)
    bootstrap = module_from_spec(spec)
    spec.loader.exec_module(bootstrap)
    shim = tmp_path / "space in path/pnpm.cmd"
    script = shim.parent / "node_modules/corepack/dist/pnpm.js"
    script.parent.mkdir(parents=True)
    script.write_text("// test fixture")
    assert bootstrap.pnpm_command("node.exe", str(shim), windows=True) == ["node.exe", str(script)]


@pytest.mark.parametrize("libc", ["glibc", "musl"])
def test_native_addon_matches_linux_libc_manifest(tmp_path, libc):
    from lightgraph.construction.launcher import required_addon
    folder = tmp_path / "native/system/packages/linux-x64"
    folder.mkdir(parents=True)
    (folder / "prebuilds.json").write_text(json.dumps({"binaries": [
        {"tool": "flock", "libc": kind, "path": f"bin/{kind}/system.node"} for kind in ("glibc", "musl")]}))
    assert required_addon(tmp_path, "linux", "x64", libc) == folder / f"bin/{libc}/system.node"
    assert required_addon(tmp_path, "win32", "x64") is None


def test_input_guard_preserves_native_usage_calibration_and_prices_summary_separately(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to execute the Harness plugin")
    module = Path(__file__).parents[1] / "construction/runtime/run-budget.mjs"
    script = tmp_path / "guard.mjs"
    script.write_text("""
import { apply } from MODULE
const hooks = new Map()
const ctx = {on:(name,fn)=>hooks.set(name,fn),tools:{guard:()=>{}},agents:{get:()=>({session:{}})},
  tokenMeter:{estimateMessage:()=>10,measure:()=>({totalTokens:5000,baseline:{kind:'usage'}})}}
apply(ctx,{maxCalls:3,maxRunSeconds:60,maxInputTokens:1000,output:OUTPUT})
let count=0,code
async function* next(){count++; yield {type:'text',text:'ok'}}
const request={sessionId:'session',messages:[{role:'user',content:[{type:'text',text:'test'}]}]}
try { for await (const chunk of hooks.get('llm/stream')(request,next)){} }
catch(error){code=error.code}
for await (const chunk of hooks.get('llm/stream')({...request,purpose:'compaction'},next)){}
console.log(JSON.stringify({count,code}))
""".replace("MODULE", json.dumps(module.as_uri())).replace("OUTPUT", json.dumps(str(tmp_path / "budget.yaml"))))
    result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=20, check=True)
    assert json.loads(result.stdout) == {"count": 1, "code": "construction_input_limit_exceeded"}
    budget = yaml.safe_load((tmp_path / "budget.yaml").read_text())
    assert budget["calls"] == 1
    assert budget["input_diagnostic"]["measurement"] == "native_usage_calibrated_estimate"
    assert budget["input_diagnostic"]["estimated_input_tokens"] == 5000
