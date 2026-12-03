"""tests for akm/flow（/v1/flow 工作流引擎一期）。"""

import asyncio
from types import SimpleNamespace

import pytest

from akm.flow import db as flow_db
from akm.flow.engine import (
    WorkflowEngine,
    max_node_visits,
    parse_conclusion,
    render_template,
    structural_edges,
    topological_layers,
)
from akm.flow.templates import dual_model_workflow, hotfix_workflow, standard_dev_workflow


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """把 flow DB 隔离到临时目录，避免污染真实 ~/.akm/akm.db。"""
    import akm.db as core_db

    monkeypatch.setattr(core_db, "DB_DIR", str(tmp_path))
    conn = core_db.get_connection()
    core_db.init_db(conn)
    conn.close()
    flow_db.init_flow_db()
    yield


def _fake_app():
    """构造带 http_client/plugin_manager 的假 app（引擎测试用）。"""
    state = SimpleNamespace(http_client=object(), plugin_manager=None)
    app = SimpleNamespace(state=state)
    return app


class _FakeForward:
    """mock forward_request：记录调用，返回固定 Chat 文本。"""

    def __init__(self, text="你好，已完成处理。\n\n## 结论\npass"):
        self.text = text
        self.calls = []

    async def __call__(self, body, client, api_path="chat/completions", plugin_manager=None):
        self.calls.append(body)
        payload = {
            "choices": [{"message": {"role": "assistant", "content": self.text}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        }
        import json

        return {"status_code": 200, "body": json.dumps(payload), "key_alias": "t", "provider": "p", "model": "m"}


@pytest.fixture
def _monkey_forward(monkeypatch, tmp_path):
    # 隔离真实 ~/.akm/config.json：相对 projectPath 一律基于临时 git 仓库解析，
    # 避免读到用户真实 agent_workspace_root（~/Desktop），并保证 worktree 模式可用
    import subprocess

    import akm.config as cfg_mod

    git_dir = tmp_path / "workspace"
    git_dir.mkdir(exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=git_dir, check=False)
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@test", "commit", "-q", "--allow-empty", "-m", "init"],
        cwd=git_dir,
        check=False,
    )
    monkeypatch.setattr(
        cfg_mod,
        "load_config",
        lambda: {
            "agent_workspace_root": str(git_dir),
            "log_request_body": False,
            "log_response_body": False,
            "flow_human_auto_approve": True,
        },
    )
    fake = _FakeForward()
    import akm.flow.engine as fe

    monkeypatch.setattr(fe, "_forward_request", fake)
    # 让节点走真实 forward（而非 mock 生成），需注入非 mock 模型目录
    import akm.flow.models as fm

    monkeypatch.setattr(
        fm,
        "resolve_model_catalog",
        lambda: [{"id": "gpt-test", "name": "GPT Test", "provider": "custom", "model": "gpt-test", "strengths": ["code", "reason"], "costPer1k": None}],
    )
    # 编码节点（pi-agent）不真实调用本机 pi CLI（测试环境 Node 版本可能不支持），
    # 统一 mock 返回一段文本，仅验证引擎调度与产物链
    async def _fake_pi_agent(opts):
        (opts.get("on_log") or (lambda m, lvl="info": None))("pi-agent（mock）", "info")
        return {
            "text": "# Pi Agent（mock）\n\n已完成编码任务。\n\n## 结论\npass",
            "tokensIn": 50,
            "tokensOut": 30,
            "fileDiffs": None,
        }

    monkeypatch.setattr(fe.pi_runner, "run_pi_agent", _fake_pi_agent)
    return fake


# ── 纯函数 ─────────────────────────────────────────────────────

def test_resolve_pi_binary(monkeypatch):
    """pi CLI 定位：配置 agent_flow.pi_path 优先，其次 which + 常见目录，全未命中 None。"""
    import os
    import shutil as sh

    import akm.config as cfg_mod

    from akm.flow.pi_runner import _resolve_pi_binary

    # 0) 默认未配置 agent_flow.pi_path，走自动定位
    monkeypatch.setattr(cfg_mod, "load_config", lambda: {})

    # 1) which 命中时直接返回（打包 app 也能拿到绝对路径，不依赖 PATH）
    monkeypatch.setattr(sh, "which", lambda name: "/custom/pi")
    assert _resolve_pi_binary() == "/custom/pi"

    # 2) which 未命中时，兜底扫描常见安装目录（模拟 /usr/local/bin/pi 存在）
    monkeypatch.setattr(sh, "which", lambda name: None)
    monkeypatch.setattr(os.path, "isfile", lambda p: p == "/usr/local/bin/pi")
    monkeypatch.setattr(os, "access", lambda p, mode: True)
    assert _resolve_pi_binary() == "/usr/local/bin/pi"

    # 3) 全部未命中返回 None（由 _run_pi_cli 直接报错让节点 failed）
    monkeypatch.setattr(os.path, "isfile", lambda p: False)
    assert _resolve_pi_binary() is None

    # 4) 显式配置 agent_flow.pi_path 优先于 which（支持 ~ 展开）
    monkeypatch.setattr(sh, "which", lambda name: "/custom/pi")
    monkeypatch.setattr(cfg_mod, "load_config", lambda: {"agent_flow": {"pi_path": "/opt/pi-custom/pi"}})
    monkeypatch.setattr(os.path, "isfile", lambda p: p == "/opt/pi-custom/pi")
    monkeypatch.setattr(os, "access", lambda p, mode: True)
    assert _resolve_pi_binary() == "/opt/pi-custom/pi"


def test_pi_model_from_config(monkeypatch):
    """agent_flow.pi_model 可强制指定 pi 编码节点使用的模型（环境变量为空时）。"""
    import akm.config as cfg_mod

    from akm.flow.pi_runner import resolve_pi_model_ref

    monkeypatch.delenv("FLOW_PI_MODEL", raising=False)
    monkeypatch.setattr(cfg_mod, "load_config", lambda: {"agent_flow": {"pi_model": "deepseek-v4-pro"}})
    assert resolve_pi_model_ref(None)["ref"] == "deepseek-v4-pro"

    # 配置模型优先级低于环境变量 FLOW_PI_MODEL（迁移期兼容）
    monkeypatch.setenv("FLOW_PI_MODEL", "env-model")
    assert resolve_pi_model_ref(None)["ref"] == "env-model"


def test_resolve_model_catalog_splits_comma_models(monkeypatch):
    """catalog 构建：key 的 models 逗号串应切分为独立模型，'*' 取 provider_models。"""
    import akm.flow.models as fm

    keys = [
        {"alias": "gs-codex", "models": "gpt-5.6-terra,gpt-5.4-mini,gpt-5.4", "provider_models": []},
        {"alias": "opencode", "models": "*", "provider_models": ["deepseek-v4-pro", "deepseek-v4-flash", ""]},
        {"alias": "empty", "models": "", "provider_models": []},
    ]
    monkeypatch.setattr(fm, "list_keys", lambda: keys)

    catalog = fm.resolve_model_catalog()
    ids = {m["id"] for m in catalog}

    # 逗号串被拆分成独立模型条目，不再把整串当单个模型
    assert "gpt-5.6-terra,gpt-5.4-mini,gpt-5.4" not in ids
    for name in ("gpt-5.6-terra", "gpt-5.4-mini", "gpt-5.4", "deepseek-v4-pro", "deepseek-v4-flash"):
        assert name in ids
    # provider_models 中的空串被过滤；空 models 的 key 不贡献条目
    assert "" not in ids
    # find_model 能精确命中独立模型，而不是回退到列表第一个
    hit = fm.find_model(catalog, "deepseek-v4-pro")
    assert hit is not None and hit["id"] == "deepseek-v4-pro"


def test_node_version_ok(monkeypatch):
    """node 版本校验：解析 vX.Y.Z 并与 pi 的最低要求（>=22.19.0）比较。"""
    import subprocess

    from akm.flow.pi_runner import _node_version_ok

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="v22.19.0\n"))
    assert _node_version_ok("/x/node")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="v18.20.8\n"))
    assert not _node_version_ok("/x/node")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=""))
    assert not _node_version_ok("/x/node")


def test_resolve_node_binary(monkeypatch):
    """node 定位：PATH 版本满足优先 → nvm（>=22.19.0）→ 常见目录；全不满足 None。"""
    import os
    import shutil as sh

    from akm.flow import pi_runner as pr

    # 1) PATH 里的 node 版本满足 → 直接用（nvm 不再扫）
    monkeypatch.setattr(sh, "which", lambda name: "/usr/local/bin/node" if name == "node" else None)
    monkeypatch.setattr(pr, "_node_version_ok", lambda *a, **k: True)
    monkeypatch.setattr(pr, "_nvm_node_candidates", lambda: [])
    assert pr._resolve_node_binary() == "/usr/local/bin/node"

    # 2) PATH 版本不够 → 走 nvm 候选（版本满足）
    monkeypatch.setattr(pr, "_node_version_ok", lambda bin, *a, **k: bin != "/usr/local/bin/node")
    monkeypatch.setattr(pr, "_nvm_node_candidates", lambda: ["/Users/nk/.nvm/versions/node/v22.19.0/bin/node"])
    assert pr._resolve_node_binary() == "/Users/nk/.nvm/versions/node/v22.19.0/bin/node"

    # 3) 全部不满足 → None（_run_pi_cli 会据此明确报错而非 mock 假成功）
    monkeypatch.setattr(sh, "which", lambda name: None)
    monkeypatch.setattr(pr, "_nvm_node_candidates", lambda: [])
    monkeypatch.setattr(pr, "_node_version_ok", lambda *a, **k: False)
    monkeypatch.setattr(os.path, "isfile", lambda p: False)
    assert pr._resolve_node_binary() is None


def test_pi_exec_command(monkeypatch):
    """pi 执行命令构造：node 存在且 cli.js → [node, cli.js]；否则直接用 pi。"""
    import os

    from akm.flow.pi_runner import _pi_exec_command

    monkeypatch.setattr(
        os.path, "realpath",
        lambda p: "/usr/local/lib/node_modules/@earendil-works/pi-coding-agent/dist/cli.js",
    )
    monkeypatch.setattr(os.path, "isfile", lambda p: p.endswith("cli.js"))
    assert _pi_exec_command("/usr/local/bin/pi", "/Users/nk/.nvm/versions/node/v22.19.0/bin/node") == [
        "/Users/nk/.nvm/versions/node/v22.19.0/bin/node",
        "/usr/local/lib/node_modules/@earendil-works/pi-coding-agent/dist/cli.js",
    ]
    assert _pi_exec_command("/usr/local/bin/pi", None) == ["/usr/local/bin/pi"]


def test_structural_edges_excludes_loop():
    wf = standard_dev_workflow()
    edges = structural_edges(wf)
    assert all(not e.get("loop") for e in edges)
    assert len(edges) == 7  # 8 边中去掉 fix→review loop 边


def test_topological_layers_dag():
    for factory in (standard_dev_workflow, hotfix_workflow, dual_model_workflow):
        wf = factory()
        layers = topological_layers(wf)
        node_count = sum(len(l) for l in layers)
        assert node_count == len(wf["nodes"])


def test_topological_layers_detects_cycle():
    wf = standard_dev_workflow()
    nodes = wf["nodes"]
    # 给两条互相依赖的边制造环（非 loop 边）
    wf["edges"].append({"id": "e_cyc", "source": nodes[1]["id"], "target": nodes[0]["id"], "loop": False})
    with pytest.raises(ValueError):
        topological_layers(wf)


def test_max_node_visits_clamp():
    assert max_node_visits({"variables": {}}) == 3
    assert max_node_visits({"variables": {"maxNodeVisits": "5"}}) == 5
    assert max_node_visits({"variables": {"maxNodeVisits": "99"}}) == 20
    assert max_node_visits({"variables": {"maxNodeVisits": "0"}}) == 1
    assert max_node_visits({"variables": {"maxNodeVisits": "abc"}}) == 3


def test_render_template_vars_and_artifacts():
    ctx = {"vars": {"language": "Python"}, "artifacts": {"plan": "方案A"}, "input": {"prompt": "需求"}}
    out = render_template("语言: {{vars.language}}\n方案: {{artifacts.plan}}\n需求: {{input.prompt}}\n缺失: {{missing.key}}", ctx)
    assert "Python" in out
    assert "方案A" in out
    assert "需求" in out
    assert "缺失: " in out


def test_parse_conclusion():
    assert parse_conclusion("## 结论\npass") == "pass"
    assert parse_conclusion("## 结论\nfail") == "fail"
    assert parse_conclusion("没有结论") == "unknown"
    assert parse_conclusion("pass") == "pass"


# ── 引擎执行 ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_engine_runs_linear_workflow(_monkey_forward):
    """hotfix 无分支无 loop，应全部节点 succeeded，run succeeded。"""
    wf = hotfix_workflow()
    app = _fake_app()
    engine = WorkflowEngine(app)
    # 使 mock/无 key 环境下也走真实 forward（_monkey_forward 已替换 _forward_request）
    run = await engine.start(wf, "修复某个 bug")
    assert run["status"] in ("running", "succeeded")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "succeeded"
    nids = [n["id"] for n in wf["nodes"]]
    for nid in nids:
        nr = final["nodeRuns"][nid]
        assert nr["status"] == "succeeded", f"节点 {nid} 应为 succeeded，实为 {nr['status']}: {nr.get('error')}"
    # 产物链完整：intake → approval → code → test → output
    assert "output" in final["artifacts"]
    assert final["totals"]["tokensIn"] >= 0


@pytest.mark.asyncio
async def test_engine_start_variables_override(_monkey_forward):
    """启动时传入的 variables 应覆盖工作流默认值，且不修改工作流定义。"""
    wf = hotfix_workflow()
    wf["variables"]["projectPath"] = "."
    wf["variables"]["language"] = "HTML"
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(
        wf,
        "修复某个 bug",
        variables={"projectPath": "/tmp/proj-x", "language": "TS"},
    )
    # 本次运行的 input 与快照变量均为合并结果（运行参数优先）
    assert run["input"]["variables"]["projectPath"] == "/tmp/proj-x"
    assert run["input"]["variables"]["language"] == "TS"
    assert run["workflowSnapshot"]["variables"]["projectPath"] == "/tmp/proj-x"
    # 工作流定义本身不被修改
    assert wf["variables"]["projectPath"] == "."
    assert wf["variables"]["language"] == "HTML"
    # 后台任务跑完，避免游离任务
    await engine._tasks[run["id"]]
    assert engine.get_run(run["id"])["status"] == "succeeded"


@pytest.mark.asyncio
async def test_engine_condition_branch_pass(_monkey_forward):
    """review 结论 pass 时应走 test 分支，fix 保持 pending→skipped。"""
    wf = standard_dev_workflow()
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "实现登录功能")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "succeeded"
    # review 节点在传入文本中带 pass 结论（_monkey_forward 默认文本含 ## 结论 pass）
    fix_node = next(n for n in wf["nodes"] if n["type"] == "fix")
    fix_nr = final["nodeRuns"][fix_node["id"]]
    # fix 未被激活（pass 分支不触发 fix），因未激活应保持 pending 且最终 skipped
    assert fix_nr["status"] in ("pending", "skipped")


@pytest.mark.asyncio
async def test_engine_condition_branch_fail(_monkey_forward):
    """review 结论 fail 时应走 fix 分支。"""
    wf = standard_dev_workflow()
    # 让 review 输出 fail 结论
    wf["nodes"][4]["data"]["modelId"] = "mock-reviewer"
    _monkey_forward.text = "代码存在问题。\n\n## 结论\nfail"
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "实现登录功能")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    fix_node = next(n for n in wf["nodes"] if n["type"] == "fix")
    fix_nr = final["nodeRuns"][fix_node["id"]]
    assert fix_nr["status"] in ("succeeded", "failed")


@pytest.mark.asyncio
async def test_engine_parallel_fan_in(_monkey_forward):
    """dual_model 的 judge 应等待 codeA/codeB 都完成后执行（fan-in）。"""
    wf = dual_model_workflow()
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "生成工具函数")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "succeeded"
    judge_node = next(n for n in wf["nodes"] if n["type"] == "review")
    judge_nr = final["nodeRuns"][judge_node["id"]]
    assert judge_nr["status"] == "succeeded"
    assert "judge" in final["artifacts"]


@pytest.mark.asyncio
async def test_engine_node_failure_marks_run_failed(monkeypatch):
    """LLM 请求失败时节点 failed、run failed。"""
    wf = hotfix_workflow()
    import akm.flow.engine as fe

    async def _boom(body, client, api_path="chat/completions", plugin_manager=None):
        raise RuntimeError("模拟上游失败")

    monkeypatch.setattr(fe, "_forward_request", _boom)
    import akm.flow.models as fm

    monkeypatch.setattr(
        fm,
        "resolve_model_catalog",
        lambda: [{"id": "gpt-test", "name": "GPT Test", "provider": "custom", "model": "gpt-test", "strengths": ["code", "reason"], "costPer1k": None}],
    )
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "修复")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "failed"
    first_node = wf["nodes"][0]
    assert final["nodeRuns"][first_node["id"]]["status"] == "failed"
    assert "模拟上游失败" in final["nodeRuns"][first_node["id"]]["error"]


# ── 存储层 ─────────────────────────────────────────────────────

def test_workflow_crud():
    wf = hotfix_workflow()
    flow_db.insert_workflow(wf)
    got = flow_db.get_workflow(wf["id"])
    assert got is not None
    assert len(got["nodes"]) == len(wf["nodes"])
    updated = flow_db.update_workflow(wf["id"], {"name": "改名"})
    assert updated["name"] == "改名"
    assert flow_db.list_workflows()[0]["id"] == wf["id"]
    assert flow_db.delete_workflow(wf["id"]) is True
    assert flow_db.get_workflow(wf["id"]) is None


def test_run_crud():
    run = {"id": "run_test", "workflowId": "wf_test", "status": "running", "input": {"prompt": "x"}, "nodeRuns": {}, "artifacts": {}, "startedAt": flow_db.now_iso()}
    flow_db.insert_run(run)
    got = flow_db.get_run("run_test")
    assert got["status"] == "running"
    got["status"] = "succeeded"
    flow_db.update_run("run_test", got)
    assert flow_db.get_run("run_test")["status"] == "succeeded"
    runs, total = flow_db.list_runs()
    assert total == 1
    assert len(runs) == 1


def test_templates_instantiate():
    from akm.flow.router import _instantiate

    for factory in (standard_dev_workflow, hotfix_workflow, dual_model_workflow):
        wf = factory()
        inst = _instantiate(wf)
        assert inst["id"] != wf["id"]
        assert len(inst["nodes"]) == len(wf["nodes"])
        assert len(inst["edges"]) == len(wf["edges"])
        # 边指向的节点 id 都已重映射
        node_ids = {n["id"] for n in inst["nodes"]}
        for e in inst["edges"]:
            assert e["source"] in node_ids
            assert e["target"] in node_ids


# ── 二期：human 审批 ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_engine_human_auto_approve_by_default(_monkey_forward):
    """默认 flow_human_auto_approve=true 时 human 节点自动放行，工作流可跑通。"""
    wf = hotfix_workflow()
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "修复 bug")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "succeeded"
    human_node = next(n for n in wf["nodes"] if n["type"] == "human")
    assert final["nodeRuns"][human_node["id"]]["status"] == "succeeded"
    assert "output" in final["artifacts"]


@pytest.mark.asyncio
async def test_engine_human_waits_and_resume_approve(_monkey_forward, monkeypatch):
    """flow_human_auto_approve=false 时 human 节点挂起，resume approve 后续跑成功。"""

    monkeypatch.setattr(
        "akm.config.load_config",
        lambda: {"flow_human_auto_approve": False},
    )
    wf = hotfix_workflow()
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "修复 bug")
    human_node = next(n for n in wf["nodes"] if n["type"] == "human")
    # 等 human 节点进入 waiting_human
    for _ in range(50):
        cur = engine.get_run(run["id"])
        if cur["status"] == "waiting_human":
            break
        await asyncio.sleep(0.05)
    cur = engine.get_run(run["id"])
    assert cur["status"] == "waiting_human"
    assert cur.get("pendingHumanNodeId") == human_node["id"]
    assert cur["nodeRuns"][human_node["id"]]["status"] == "waiting_human"
    # approve 后应继续跑完
    await engine.resume(run["id"], {"action": "approve", "note": "同意"})
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "succeeded"
    assert final["nodeRuns"][human_node["id"]]["status"] == "succeeded"


@pytest.mark.asyncio
async def test_engine_human_resume_reject_fails_run(_monkey_forward, monkeypatch):
    """resume reject 时 run 置 failed。"""

    monkeypatch.setattr(
        "akm.config.load_config",
        lambda: {"flow_human_auto_approve": False},
    )
    wf = hotfix_workflow()
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "修复 bug")
    human_node = next(n for n in wf["nodes"] if n["type"] == "human")
    for _ in range(50):
        cur = engine.get_run(run["id"])
        if cur["status"] == "waiting_human":
            break
        await asyncio.sleep(0.05)
    await engine.resume(run["id"], {"action": "reject", "note": "不同意"})
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "failed"
    assert final["nodeRuns"][human_node["id"]]["status"] == "failed"


@pytest.mark.asyncio
async def test_engine_human_resume_wrong_state(_monkey_forward, monkeypatch):
    """非 waiting_human 状态 resume 应抛错。"""

    monkeypatch.setattr(
        "akm.config.load_config",
        lambda: {"flow_human_auto_approve": False},
    )
    wf = hotfix_workflow()
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "修复 bug")
    for _ in range(50):
        cur = engine.get_run(run["id"])
        if cur["status"] == "waiting_human":
            break
        await asyncio.sleep(0.05)
    # 先 approve 一次让 run 离开 waiting_human
    await engine.resume(run["id"], {"action": "approve"})
    await engine._tasks[run["id"]]
    # 此时再 resume 应报错（run 已终态）
    with pytest.raises(ValueError):
        await engine.resume(run["id"], {"action": "approve"})


def _two_gate_workflow() -> dict:
    """两个 human 闸门并行的工作流：intake → gate_a / gate_b → output。

    用于验证「同 run 多个闸门同时在等」的调度与审批行为。
    """

    def node(nid: str, ntype: str) -> dict:
        return {
            "id": nid,
            "type": ntype,
            "data": {
                "label": nid,
                "modelId": "gpt-test",
                "executor": "llm",
                "artifactKey": nid,
                "systemPrompt": nid,
                "userPromptTemplate": f"USER:{nid}",
            },
        }

    edges = [
        {"id": "e0", "source": "node_intake", "target": "gate_a"},
        {"id": "e1", "source": "node_intake", "target": "gate_b"},
        {"id": "e2", "source": "gate_a", "target": "node_output"},
        {"id": "e3", "source": "gate_b", "target": "node_output"},
    ]
    return {
        "id": "wf_two_gates",
        "name": "双闸门",
        "version": 1,
        "variables": {"projectPath": ".", "maxNodeVisits": "3"},
        "nodes": [
            node("node_intake", "intake"),
            node("gate_a", "human"),
            node("gate_b", "human"),
            node("node_output", "output"),
        ],
        "edges": edges,
    }


async def _wait_gates(engine: WorkflowEngine, run_id: str, expect: int) -> dict:
    """等 run 上挂起指定数量的闸门后返回当前 run。"""
    cur = engine.get_run(run_id)
    for _ in range(100):
        cur = engine.get_run(run_id)
        if len(cur.get("pendingHumanNodeIds") or []) >= expect:
            break
        await asyncio.sleep(0.05)
    return cur


@pytest.mark.asyncio
async def test_engine_multi_human_gates_wait_in_parallel(_monkey_forward, monkeypatch):
    """并行到达的两个 human 节点各自占一个槽位，不再互相顶掉（旧实现第二个直接报错）。"""
    monkeypatch.setattr("akm.config.load_config", lambda: {"flow_human_auto_approve": False})
    engine = WorkflowEngine(_fake_app())
    run = await engine.start(_two_gate_workflow(), "发布")

    cur = await _wait_gates(engine, run["id"], 2)
    assert cur["status"] == "waiting_human"
    assert cur["pendingHumanNodeIds"] == ["gate_a", "gate_b"]
    assert cur["pendingHumanNodeId"] == "gate_a"
    assert cur["nodeRuns"]["gate_a"]["status"] == "waiting_human"
    assert cur["nodeRuns"]["gate_b"]["status"] == "waiting_human"

    # 两个闸门同时在等时不允许猜，必须显式指定 nodeId
    with pytest.raises(ValueError, match="必须指定 nodeId"):
        await engine.resume(run["id"], {"action": "approve"})

    # 先放行 A：run 仍在等 B，单值字段要指向剩下的那个
    await engine.resume(run["id"], {"action": "approve", "note": "A 通过"}, node_id="gate_a")
    mid = engine.get_run(run["id"])
    assert mid["pendingHumanNodeIds"] == ["gate_b"]
    assert mid["pendingHumanNodeId"] == "gate_b"
    assert mid["nodeRuns"]["gate_b"]["status"] == "waiting_human"

    # 再放行 B：两个闸门都过后交付节点照常执行
    await engine.resume(run["id"], {"action": "approve", "note": "B 通过"}, node_id="gate_b")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "succeeded"
    assert final["pendingHumanNodeIds"] == []
    assert final["nodeRuns"]["gate_a"]["status"] == "succeeded"
    assert final["nodeRuns"]["gate_b"]["status"] == "succeeded"
    assert final["nodeRuns"]["node_output"]["status"] == "succeeded"


@pytest.mark.asyncio
async def test_engine_resume_unknown_node_id_rejected(_monkey_forward, monkeypatch):
    """指定了不在等待中的 nodeId 时应报错，而不是静默放行别的闸门。"""
    monkeypatch.setattr("akm.config.load_config", lambda: {"flow_human_auto_approve": False})
    engine = WorkflowEngine(_fake_app())
    run = await engine.start(_two_gate_workflow(), "发布")
    await _wait_gates(engine, run["id"], 2)

    with pytest.raises(ValueError, match="不在等待审批中"):
        await engine.resume(run["id"], {"action": "approve"}, node_id="gate_not_exist")
    # 报错不能有副作用：两个闸门还在等
    cur = engine.get_run(run["id"])
    assert cur["pendingHumanNodeIds"] == ["gate_a", "gate_b"]
    await engine.cancel(run["id"])


@pytest.mark.asyncio
async def test_engine_cancel_rejects_all_human_gates(_monkey_forward, monkeypatch):
    """cancel 必须拒掉所有挂起的闸门，而不是只唤醒第一个。"""
    monkeypatch.setattr("akm.config.load_config", lambda: {"flow_human_auto_approve": False})
    engine = WorkflowEngine(_fake_app())
    run = await engine.start(_two_gate_workflow(), "发布")
    await _wait_gates(engine, run["id"], 2)

    cancelled = await engine.cancel(run["id"])
    assert cancelled["status"] == "cancelled"
    task = engine._tasks.get(run["id"])
    if task is not None:
        with pytest.raises(asyncio.CancelledError):
            await task
    assert run["nodeRuns"]["gate_a"]["status"] == "cancelled"
    assert run["nodeRuns"]["gate_b"]["status"] == "cancelled"
    # 槽位随任务收尾一起清空，残留 future 会让后续审批打到已结束的 run 上
    assert not engine._human_waits.get(run["id"])
    # 挂起节点集合也要作废：残留会让列表/详情继续显示「等待审批」
    assert run["pendingHumanNodeIds"] == []
    assert run["pendingHumanNodeId"] is None


# ── 二期：retry ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_engine_retry_on_error(_monkey_forward, monkeypatch):
    """retry.on=error 时首次失败后重试成功。"""
    wf = hotfix_workflow()
    # 给 intake 节点配 retry：首次失败、重试成功
    intake = next(n for n in wf["nodes"] if n["type"] == "intake")
    intake["data"]["retry"] = {"max": 1, "on": "error"}
    calls = {"n": 0}

    async def flaky(body, client, api_path="chat/completions", plugin_manager=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("上游超时")
        import json

        return {
            "status_code": 200,
            "body": json.dumps({"choices": [{"message": {"role": "assistant", "content": "已完成。\n\n## 结论\npass"}}]}),
            "key_alias": "t",
            "provider": "p",
            "model": "m",
        }

    import akm.flow.engine as fe

    monkeypatch.setattr(fe, "_forward_request", flaky)
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "重试测试")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "succeeded"
    assert calls["n"] >= 2


@pytest.mark.asyncio
async def test_engine_retry_on_review_fail(_monkey_forward, monkeypatch):
    """retry.on=review_fail 时结论 fail 会重试同节点。"""
    wf = hotfix_workflow()
    intake = next(n for n in wf["nodes"] if n["type"] == "intake")
    intake["data"]["retry"] = {"max": 1, "on": "review_fail"}
    calls = {"n": 0}

    async def flaky(body, client, api_path="chat/completions", plugin_manager=None):
        calls["n"] += 1
        import json

        if calls["n"] <= 1:
            text = "有严重问题。\n\n## 结论\nfail"
        else:
            text = "已修复。\n\n## 结论\npass"
        return {
            "status_code": 200,
            "body": json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]}),
            "key_alias": "t",
            "provider": "p",
            "model": "m",
        }

    import akm.flow.engine as fe

    monkeypatch.setattr(fe, "_forward_request", flaky)
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "审查重试")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "succeeded"
    assert calls["n"] >= 2


# ── 二期：pi-agent 节点 ────────────────────────────────────────

@pytest.mark.asyncio
async def test_engine_pi_coding_node_runs_pi_agent(_monkey_forward):
    """pi-agent 编码节点走 run_pi_agent 执行（fixture 已 mock），产物链完整。"""
    wf = hotfix_workflow()
    app = _fake_app()
    engine = WorkflowEngine(app)
    run = await engine.start(wf, "编码测试")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])
    assert final["status"] == "succeeded"
    code_node = next(n for n in wf["nodes"] if n["type"] == "code")
    assert final["nodeRuns"][code_node["id"]]["status"] == "succeeded"
    assert "output" in final["artifacts"]


@pytest.mark.asyncio
async def test_llm_chat_failure_audit_uses_request_model(monkeypatch, _monkey_forward):
    """LLM 失败路径的审计 model 应取请求体模型，而非 key 的 models 匹配列表（逗号拼接）。"""
    import akm.server as server_mod
    from akm.flow import engine as flow_engine

    captured: dict = {}

    async def _fake_submit_audit_log(app, data):
        captured.update(data)

    async def _fake_forward(body, client, api_path="chat/completions", plugin_manager=None):
        # 模拟失败：result.model 是 key 的 models 匹配列表（逗号拼接）
        return {
            "status_code": 503,
            "body": "",
            "key_alias": "",
            "provider": "",
            "model": "gpt-5.6-terra,gpt-5.4-mini,gpt-5.4",
            "latency_ms": 0,
        }

    monkeypatch.setattr(server_mod, "_submit_audit_log", _fake_submit_audit_log)
    monkeypatch.setattr(flow_engine, "_forward_request", _fake_forward)
    # 避免 5xx 自动重试的真实退避等待（重试耗尽后最终失败）
    import akm.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "load_config", lambda: {"agent_flow": {"llm_retry_base_delay": 0.001}})

    eng = flow_engine.WorkflowEngine(_fake_app())
    model = {"id": "gpt-test", "name": "GPT Test", "provider": "openai", "model": "gpt-5.6-terra", "strengths": []}
    with pytest.raises(RuntimeError) as exc:
        await eng._llm_chat(model, [{"role": "user", "content": "审查以下代码"}])
    assert "503" in str(exc.value)
    # 审计 model 必须是请求体的单个模型，而不是 key 的 models 列表
    assert captured.get("model") == "gpt-5.6-terra"
    assert captured.get("status_code") == 503


@pytest.mark.asyncio
async def test_llm_chat_retries_on_5xx_then_succeeds(monkeypatch, _monkey_forward):
    """LLM 节点对瞬时 5xx 自动重试，重试成功后正常返回并只写一条成功审计。"""
    import json

    import akm.config as cfg_mod
    import akm.server as server_mod
    from akm.flow import engine as flow_engine

    monkeypatch.setattr(cfg_mod, "load_config", lambda: {"agent_flow": {"llm_retry_base_delay": 0.001}})
    submitted: list[dict] = []
    calls = {"n": 0}

    async def _fake_submit_audit_log(app, data):
        submitted.append(data)

    async def _flaky_forward(body, client, api_path="chat/completions", plugin_manager=None):
        calls["n"] += 1
        if calls["n"] == 1:
            # 第一次返回上游瞬时 503（body 空、0ms）
            return {"status_code": 503, "body": "", "key_alias": "", "provider": "", "model": "m", "latency_ms": 0}
        payload = {
            "choices": [{"message": {"role": "assistant", "content": "已完成"}}],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 6},
            },
        }
        return {"status_code": 200, "body": json.dumps(payload), "key_alias": "t", "provider": "p", "model": "m"}

    monkeypatch.setattr(server_mod, "_submit_audit_log", _fake_submit_audit_log)
    monkeypatch.setattr(flow_engine, "_forward_request", _flaky_forward)

    eng = flow_engine.WorkflowEngine(_fake_app())
    model = {"id": "gpt-test", "name": "GPT Test", "provider": "openai", "model": "gpt-test", "strengths": []}
    out = await eng._llm_chat(model, [{"role": "user", "content": "hi"}])
    # 第一次 503 → 重试一次成功，共 2 次调用
    assert calls["n"] == 2
    assert "已完成" in out["text"]
    # 重试中间的失败尝试不落库，只有成功一次
    assert len(submitted) == 1
    assert submitted[0]["status_code"] == 200
    # 成功审计应带上游上下文缓存命中 token
    assert submitted[0]["cached_tokens"] == 6
    assert submitted[0]["cache_creation_tokens"] == 0


@pytest.mark.asyncio
async def test_llm_chat_reads_llm_params_from_config(monkeypatch, _monkey_forward):
    """_llm_chat 的 temperature/max_tokens/重试参数读 agent_flow 配置。"""
    import json

    import akm.config as cfg_mod
    import akm.server as server_mod
    from akm.flow import engine as flow_engine

    captured: dict = {}

    async def _fake_submit_audit_log(app, data):
        pass

    async def _capture_forward(body, client, api_path="chat/completions", plugin_manager=None):
        captured.update(body)
        payload = {
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        return {"status_code": 200, "body": json.dumps(payload), "key_alias": "t", "provider": "p", "model": "m"}

    monkeypatch.setattr(cfg_mod, "load_config", lambda: {"agent_flow": {"llm_temperature": 0.9, "llm_max_tokens": 2048}})
    monkeypatch.setattr(server_mod, "_submit_audit_log", _fake_submit_audit_log)
    monkeypatch.setattr(flow_engine, "_forward_request", _capture_forward)

    eng = flow_engine.WorkflowEngine(_fake_app())
    model = {"id": "m", "name": "M", "provider": "p", "model": "deepseek-v4-pro", "strengths": []}
    await eng._llm_chat(model, [{"role": "user", "content": "hi"}])

    assert captured["temperature"] == 0.9
    assert captured["max_tokens"] == 2048


def test_worktrees_root_reads_config(monkeypatch):
    """agent_flow.worktrees_root 自定义 worktree 沙箱根目录。"""
    import akm.config as cfg_mod

    from akm.flow import worktree as wt_mod

    monkeypatch.setattr(cfg_mod, "load_config", lambda: {"agent_flow": {"worktrees_root": "/tmp/akm-wt"}})
    paths = wt_mod.plan_worktree_paths("run123", "node456")
    assert paths["dir"].startswith("/tmp/akm-wt/run123/nodes/node456")

    # 未配置时回退默认 ~/.akm/flow_worktrees
    monkeypatch.setattr(cfg_mod, "load_config", lambda: {})
    assert wt_mod._worktrees_root() == wt_mod.WORKTREES_ROOT


def test_wsdiff_limits_reads_config(monkeypatch):
    """agent_flow.wsdiff_* 自定义工作区快照/差异边界。"""
    import akm.config as cfg_mod

    from akm.flow import workspace_diff as wsd

    monkeypatch.setattr(
        cfg_mod,
        "load_config",
        lambda: {"agent_flow": {"wsdiff_max_file_bytes": 1024, "wsdiff_max_files_scan": 5, "wsdiff_max_diffs": 3}},
    )
    limits = wsd._flow_wsdiff_limits()
    assert limits == {"max_file_bytes": 1024, "max_files_scan": 5, "max_diffs": 3, "max_content_chars": 24_000}


def test_engine_recover_stale_runs_marks_failed(_isolated_db):
    """启动时清理 DB 中残留 running 状态的僵尸运行（服务重启会丢内存任务）。"""
    # 造一条 status='running' 的僵尸运行：一个节点 running、一个节点 pending
    wf = standard_dev_workflow()
    t = flow_db.now_iso()
    run = {
        "id": "run_stale01",
        "workflowId": wf["id"],
        "status": "running",
        "input": {"prompt": "旧任务"},
        "workflowSnapshot": wf,
        "nodeRuns": {
            "node_n1": {"nodeId": "node_n1", "status": "running", "logs": []},
            "node_n2": {"nodeId": "node_n2", "status": "pending", "logs": []},
        },
        "artifacts": {},
        "totals": {},
        "startedAt": t,
        "createdAt": t,
        "finishedAt": "",
    }
    flow_db.insert_run(run)

    WorkflowEngine(_fake_app())
    restored = flow_db.get_run("run_stale01")
    assert restored is not None
    assert restored["status"] == "failed"
    assert restored["finishedAt"]
    assert restored["nodeRuns"]["node_n1"]["status"] == "failed"
    assert "服务重启" in (restored["nodeRuns"]["node_n1"].get("error") or "")
    assert restored["nodeRuns"]["node_n2"]["status"] == "skipped"


def test_db_list_runs_running(_isolated_db):
    """list_runs_running 只返回 running 状态的运行。"""
    t = flow_db.now_iso()
    for rid, status in [("run_a", "running"), ("run_b", "succeeded"), ("run_c", "failed")]:
        flow_db.insert_run({
            "id": rid,
            "workflowId": "wf_x",
            "status": status,
            "input": {},
            "workflowSnapshot": {"nodes": [], "edges": []},
            "nodeRuns": {},
            "artifacts": {},
            "totals": {},
            "startedAt": t,
            "createdAt": t,
            "finishedAt": t if status != "running" else "",
        })
    assert {r["id"] for r in flow_db.list_runs_running()} == {"run_a"}


# ── 条件边屏障 & 人工闸门消息 ───────────────────────────────────

def _v2_style_workflow() -> dict:
    """复刻「双审查 + 提交闸门」边结构：两条 fail 边汇入同一修复节点。

    这是标准功能开发 v2 的真实形状：审查①fail 时审查②根本不会执行，
    修复节点的第二条前驱会永远停在 pending。
    """

    def node(nid: str, ntype: str, artifact_key: str) -> dict:
        return {
            "id": nid,
            "type": ntype,
            "data": {
                "label": nid,
                "modelId": "gpt-test",
                "executor": "llm",
                "artifactKey": artifact_key,
                "systemPrompt": nid,
                "userPromptTemplate": f"USER:{nid}",
            },
        }

    edges = [
        {"source": "node_intake", "target": "node_plan"},
        {"source": "node_plan", "target": "node_approve"},
        {"source": "node_approve", "target": "node_code"},
        {"source": "node_code", "target": "node_rev_req"},
        {"source": "node_rev_req", "target": "node_rev_edge", "condition": "pass"},
        {"source": "node_rev_req", "target": "node_fix", "condition": "fail"},
        {"source": "node_rev_edge", "target": "node_test", "condition": "pass"},
        {"source": "node_rev_edge", "target": "node_fix", "condition": "fail"},
        {"source": "node_fix", "target": "node_rev_req", "loop": True},
        {"source": "node_test", "target": "node_gate"},
        {"source": "node_gate", "target": "node_output"},
    ]
    for idx, edge in enumerate(edges):
        edge["id"] = f"edge_{idx}"
    return {
        "id": "wf_v2_style",
        "name": "v2 风格",
        "version": 1,
        "variables": {"projectPath": ".", "maxNodeVisits": "3"},
        "nodes": [
            node("node_intake", "intake", "intake"),
            node("node_plan", "plan", "plan"),
            node("node_approve", "human", "approval"),
            node("node_code", "code", "code"),
            node("node_rev_req", "review", "review_req"),
            node("node_rev_edge", "review", "review_edge"),
            node("node_test", "test", "test"),
            node("node_gate", "human", "commit_gate"),
            node("node_fix", "fix", "fix"),
            node("node_output", "output", "output"),
        ],
        "edges": edges,
    }


@pytest.mark.asyncio
async def test_engine_conditional_fail_branch_runs_fix(_monkey_forward, monkeypatch):
    """审查①判 fail 时必须真的跑修复节点，并最终走到交付汇总。

    条件边只在命中时才成为屏障：未命中的 pass 边不该把审查②算作修复的前驱。
    """
    import json

    import akm.flow.engine as fe

    calls = {"node_rev_req": 0}

    async def _forward(body, client, api_path="chat/completions", plugin_manager=None):
        system = body["messages"][0]["content"]
        if system == "node_rev_req":
            calls["node_rev_req"] += 1
            # 首次判 fail 进入修复环，修复后的复审转为 pass
            text = "## 结论\nfail" if calls["node_rev_req"] == 1 else "## 结论\npass"
        else:
            text = "## 结论\npass"
        payload = {
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        return {
            "status_code": 200,
            "body": json.dumps(payload),
            "key_alias": "t",
            "provider": "p",
            "model": "m",
        }

    monkeypatch.setattr(fe, "_forward_request", _forward)

    wf = _v2_style_workflow()
    engine = WorkflowEngine(_fake_app())
    run = await engine.start(wf, "实现登录功能")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])

    assert final["status"] == "succeeded"
    assert final["nodeRuns"]["node_fix"]["status"] == "succeeded"
    assert final["nodeRuns"]["node_rev_edge"]["status"] == "succeeded"
    assert final["nodeRuns"]["node_output"]["status"] == "succeeded"
    assert "output" in final["artifacts"]
    # 修复产出确实进入了产物链
    assert "fix" in final["artifacts"]


@pytest.mark.asyncio
async def test_engine_human_gate_message_is_rendered(_monkey_forward, monkeypatch):
    """人工闸门推送的消息必须渲染过模板，不能把 {{...}} 字面量给人看。"""
    monkeypatch.setattr("akm.config.load_config", lambda: {"flow_human_auto_approve": False})

    wf = hotfix_workflow()
    human_node = next(n for n in wf["nodes"] if n["type"] == "human")
    human_node["data"]["userPromptTemplate"] = "请审阅方案：{{artifacts.intake}}"

    engine = WorkflowEngine(_fake_app())
    run = await engine.start(wf, "修复 bug")
    for _ in range(50):
        if engine.get_run(run["id"])["status"] == "waiting_human":
            break
        await asyncio.sleep(0.05)
    cur = engine.get_run(run["id"])
    assert cur["status"] == "waiting_human"

    joined = "\n".join(log.get("message") or "" for log in cur["nodeRuns"][human_node["id"]]["logs"])
    assert "{{" not in joined
    assert "请审阅方案：" in joined
    # 上游产物确实渲染进了消息
    assert "你好，已完成处理" in joined

    await engine.resume(run["id"], {"action": "approve", "note": "同意"})
    await engine._tasks[run["id"]]


@pytest.mark.asyncio
async def test_engine_human_auto_approve_leaves_trace(_monkey_forward):
    """自动放行要让人看得见：留一条日志说明是自动批准，而不是静默通过。"""
    wf = hotfix_workflow()
    human_node = next(n for n in wf["nodes"] if n["type"] == "human")

    engine = WorkflowEngine(_fake_app())
    run = await engine.start(wf, "修复 bug")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])

    assert final["status"] == "succeeded"
    assert final["nodeRuns"][human_node["id"]]["status"] == "succeeded"
    joined = "\n".join(log.get("message") or "" for log in final["nodeRuns"][human_node["id"]]["logs"])
    assert "自动" in joined


@pytest.mark.asyncio
async def test_engine_unreachable_output_marks_run_failed(_monkey_forward, monkeypatch):
    """审查一直不过、交付节点永远走不到时，run 必须 failed 而不是 succeeded。

    否则用户看到「成功」，却拿不到任何交付产物。
    """
    import json

    import akm.flow.engine as fe

    async def _forward(body, client, api_path="chat/completions", plugin_manager=None):
        system = body["messages"][0]["content"]
        text = "## 结论\nfail" if system == "node_rev_req" else "## 结论\npass"
        payload = {
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        return {
            "status_code": 200,
            "body": json.dumps(payload),
            "key_alias": "t",
            "provider": "p",
            "model": "m",
        }

    monkeypatch.setattr(fe, "_forward_request", _forward)

    wf = _v2_style_workflow()
    engine = WorkflowEngine(_fake_app())
    run = await engine.start(wf, "实现登录功能")
    await engine._tasks[run["id"]]
    final = engine.get_run(run["id"])

    assert final["nodeRuns"]["node_output"]["status"] != "succeeded"
    assert final["status"] == "failed"


def test_cancel_cleans_run_worktrees(_isolated_db, monkeypatch, tmp_path):
    """取消运行必须清掉 worktree 目录：子任务已 cancel，没人再认领这些目录。"""

    engine = WorkflowEngine(_fake_app())
    run_dir = tmp_path / "wt" / "run1"
    (run_dir / "node").mkdir(parents=True)
    run = {
        "id": "run1",
        "status": "running",
        "nodeRuns": {},
        "artifacts": {},
        "workflowSnapshot": {"variables": {}},
        "worktrees": {"runPath": str(run_dir), "nodePaths": {"n1": str(run_dir / "node")}},
    }
    flow_db.insert_run(run)
    engine._runs["run1"] = run

    import asyncio

    asyncio.run(engine.cancel("run1"))

    assert not run_dir.exists()
    assert "worktrees" not in run


def test_cancel_keeps_worktrees_when_keep_flag(_isolated_db, monkeypatch, tmp_path):
    """keepWorktree=true 时取消也要保留目录，用户明确要留产物。"""
    engine = WorkflowEngine(_fake_app())
    run_dir = tmp_path / "wt" / "run2"
    run_dir.mkdir(parents=True)
    run = {
        "id": "run2",
        "status": "running",
        "nodeRuns": {},
        "artifacts": {},
        "workflowSnapshot": {"variables": {"keepWorktree": True}},
        "worktrees": {"runPath": str(run_dir), "nodePaths": {}},
    }
    flow_db.insert_run(run)
    engine._runs["run2"] = run

    import asyncio

    asyncio.run(engine.cancel("run2"))

    assert run_dir.exists()
    assert run["worktrees"]["runPath"] == str(run_dir)


def test_recover_stale_runs_cleans_worktrees(_isolated_db, tmp_path):
    """服务重启后残留 running 的 run，其 worktree 目录必须一并回收。"""
    run_dir = tmp_path / "wt" / "run3"
    run_dir.mkdir(parents=True)
    flow_db.insert_run(
        {
            "id": "run3",
            "workflowId": "wf",
            "status": "running",
            "input": {"prompt": "p", "files": [], "variables": {}},
            "nodeRuns": {},
            "artifacts": {},
            "totals": {},
            "workflowSnapshot": {"variables": {}},
            "worktrees": {"runPath": str(run_dir), "nodePaths": {}},
        }
    )

    WorkflowEngine(_fake_app())

    assert not run_dir.exists()
    assert flow_db.get_run("run3")["status"] == "failed"
    assert "worktrees" not in flow_db.get_run("run3")


class _BlockingProc:
    """永不退出的子进程替身：只用于验证取消路径会杀掉进程组。"""

    def __init__(self, pid=424242):
        self.pid = pid
        self.returncode = None
        self.stdout = _NeverStream()
        self.stderr = _NeverStream()

    async def wait(self):
        await asyncio.sleep(3600)

    def terminate(self):
        raise ProcessLookupError


class _NeverStream:
    """readline 永不返回，模拟 CLI 卡住不出声。"""

    async def readline(self):
        await asyncio.sleep(3600)


@pytest.mark.parametrize(
    ("mod_path", "func_name"),
    [
        ("akm.flow.pi_runner", "_run_pi_cli"),
        ("akm.flow.opencode_runner", "_run_opencode_cli"),
        ("akm.flow.codex_runner", "_run_codex_cli"),
    ],
)
async def test_cancel_kills_cli_process_group(mod_path, func_name, monkeypatch):
    """取消运行时必须杀掉 CLI 进程组。

    只 cancel 读任务不够：子进程会继续在同一个 worktree 里写文件，
    用户以为已取消、实际仓库还在被改。
    """
    import importlib

    runner_mod = importlib.import_module(mod_path)
    signals: list[int] = []

    async def _fake_exec(*args, **kwargs):
        return _BlockingProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(runner_mod, "_kill_process_tree", lambda proc, *a, **kw: signals.append(15))
    monkeypatch.setattr(runner_mod, "_resolve_pi_binary", lambda: "/bin/pi", raising=False)
    monkeypatch.setattr(runner_mod, "_resolve_node_binary", lambda: None, raising=False)
    monkeypatch.setattr(runner_mod, "_resolve_opencode_binary", lambda: "/bin/oc", raising=False)
    monkeypatch.setattr(runner_mod, "_resolve_codex_binary", lambda: "/bin/cx", raising=False)
    opts = {"cwd": ".", "systemPrompt": "s", "userPrompt": "u"}
    task = asyncio.create_task(getattr(runner_mod, func_name)(opts, 60000, None))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert signals == [15]


def test_runs_evicts_oldest_when_over_limit(_isolated_db, monkeypatch):
    """内存里的 run 不能只增不删：超上限时淘汰最旧的，执行中的保留。"""
    import akm.flow.engine as fe

    monkeypatch.setattr(fe, "_MAX_INMEMORY_RUNS", 3)
    engine = WorkflowEngine(_fake_app())
    for i in range(6):
        rid = f"r{i}"
        flow_db.insert_run({"id": rid, "status": "succeeded", "nodeRuns": {}, "artifacts": {}})
        engine._runs[rid] = {"id": rid, "status": "succeeded"}
        engine._evict_old_runs()

    assert list(engine._runs) == ["r3", "r4", "r5"]
    # 被淘汰的仍能从库里读到（只是不再常驻内存）
    assert engine.get_run("r0")["id"] == "r0"


def test_runs_evict_skips_running(_isolated_db, monkeypatch):
    """执行中的 run 不能被淘汰：淘汰后引擎拿不到同一个对象，进度会丢。"""
    import akm.flow.engine as fe

    monkeypatch.setattr(fe, "_MAX_INMEMORY_RUNS", 2)
    engine = WorkflowEngine(_fake_app())

    async def _never():
        await asyncio.sleep(3600)

    async def _run():
        engine._runs["live"] = {"id": "live", "status": "running"}
        engine._tasks["live"] = asyncio.create_task(_never())
        engine._runs["done1"] = {"id": "done1", "status": "succeeded"}
        engine._runs["done2"] = {"id": "done2", "status": "succeeded"}
        engine._evict_old_runs()
        assert "live" in engine._runs
        assert "done1" not in engine._runs
        engine._tasks["live"].cancel()

    asyncio.run(_run())


def test_write_text_atomic_keeps_file_intact_on_failure(tmp_path):
    """原子写：中途失败不能留下半截文件或临时文件，原内容保持可读。"""
    from akm.config import write_text_atomic

    work = tmp_path / "cfg"
    work.mkdir()
    target = work / "config.json"
    write_text_atomic(str(target), '{"a": 1}')
    assert target.read_text("utf-8") == '{"a": 1}'

    # 用不可编码的对象触发写入中途异常，模拟磁盘写失败
    with pytest.raises(TypeError):
        write_text_atomic(str(target), object())  # type: ignore[arg-type]

    assert target.read_text("utf-8") == '{"a": 1}'
    assert sorted(p.name for p in work.iterdir()) == ["config.json"]


async def test_run_pi_agent_raises_instead_of_mock(monkeypatch):
    """pi CLI 不可用必须抛错让节点 failed，不能返回 mock 假成功。

    历史实现会回退到一段「模拟开发摘要」，下游 review/output 节点据此判定
    成功，用户拿到的却是一个没有任何改动的仓库。
    """
    import akm.flow.pi_runner as pr

    async def _boom(opts, timeout_ms, ref):
        raise FileNotFoundError("pi 命令不存在")

    monkeypatch.setattr(pr, "_run_pi_cli", _boom)
    logs: list[str] = []

    with pytest.raises(FileNotFoundError):
        await pr.run_pi_agent({"cwd": ".", "userPrompt": "u", "on_log": lambda m, lvl="info": logs.append(m)})

    assert not hasattr(pr, "_run_pi_mock")
    assert not any("mock" in line.lower() for line in logs)


def test_write_text_atomic_preserves_existing_mode(tmp_path):
    """原子写要沿用原文件权限：0600 的配置不能被放宽成 0644。"""
    import os as os_mod

    from akm.config import write_text_atomic

    work = tmp_path / "cfg"
    work.mkdir()
    target = work / "config.json"
    write_text_atomic(str(target), "{}")
    os_mod.chmod(target, 0o600)

    write_text_atomic(str(target), '{"b": 2}')

    assert target.read_text("utf-8") == '{"b": 2}'
    assert os_mod.stat(target).st_mode & 0o777 == 0o600
