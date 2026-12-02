"""config.py 的 agent_config 归组行为测试。

归组约定：磁盘 config.json 中 agent 相关配置全部收进嵌套 ``agent_config`` 对象，
但内存层（load_config 返回值）始终保持扁平 agent_* 键，业务代码无感。
"""

import json

import pytest

import akm.config as cfg


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    """把 CONFIG_DIR / CONFIG_PATH 指向临时目录，隔离真实配置。"""
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setattr(cfg, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(cfg, "CONFIG_PATH", str(cfg_dir / "config.json"))
    yield cfg_dir


def _read_raw(cfg_dir) -> dict:
    """直接读磁盘上的 config.json 原文。"""
    with open(cfg_dir / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def test_save_groups_all_agent_keys_into_nested_config(isolated_config):
    """save 后磁盘顶层不再有 agent_* 与 tavily_api_key，全部收进 agent_config。"""
    cfg.save_config({"agent_max_turns": 5, "http_proxy_enabled": True})
    raw = _read_raw(isolated_config)
    # 顶层不再散落 agent 相关键
    for key in ("agent_max_turns", "agent_email_smtp_password", "tavily_api_key"):
        assert key not in raw, f"顶层不应再出现 {key}"
    # agent_config 含全部归组键
    assert set(raw["agent_config"].keys()) == set(cfg.AGENT_GROUP_KEYS)
    assert raw["agent_config"]["agent_max_turns"] == 5
    # 非 agent 键仍在顶层
    assert raw["http_proxy_enabled"] is True


def test_load_expands_agent_config_nested(isolated_config):
    """load 把嵌套 agent_config 展开到扁平键，并应用默认值。"""
    (isolated_config / "config.json").write_text(
        json.dumps({"agent_config": {"agent_max_turns": 7, "agent_email_enabled": True}}),
        encoding="utf-8",
    )
    cfg_loaded = cfg.load_config()
    assert cfg_loaded["agent_max_turns"] == 7
    assert cfg_loaded["agent_email_enabled"] is True
    # 未配置的归组键仍回默认值
    assert cfg_loaded["agent_notify_enabled"] is True
    # 内存层保持扁平，不出现嵌套
    assert "agent_config" not in cfg_loaded


def test_load_nested_prefers_over_flat_legacy(isolated_config):
    """同时存在顶层旧键与嵌套时，嵌套优先（兼容用户既有顶层配置）。"""
    (isolated_config / "config.json").write_text(
        json.dumps({"agent_max_turns": 3, "agent_config": {"agent_max_turns": 9}}),
        encoding="utf-8",
    )
    cfg_loaded = cfg.load_config()
    assert cfg_loaded["agent_max_turns"] == 9


def test_save_accepts_nested_agent_config_data(isolated_config):
    """调用方直接传嵌套 agent_config 时，保存后不丢配置。"""
    cfg.save_config({"agent_config": {"agent_max_turns": 11, "agent_max_tool_calls": 22}})
    cfg_loaded = cfg.load_config()
    assert cfg_loaded["agent_max_turns"] == 11
    assert cfg_loaded["agent_max_tool_calls"] == 22


def test_save_roundtrip_keeps_nested_config(isolated_config):
    """load 后修改扁平键再 save，嵌套归组不丢。"""
    cfg.save_config({"agent_config": {"agent_max_turns": 13}})
    cfg_loaded = cfg.load_config()
    cfg_loaded["agent_max_turns"] = 15
    cfg.save_config(cfg_loaded)
    raw = _read_raw(isolated_config)
    assert raw["agent_config"]["agent_max_turns"] == 15
    assert "agent_max_turns" not in raw
    assert cfg.load_config()["agent_max_turns"] == 15


def test_load_defaults_when_file_missing(isolated_config):
    """配置文件不存在时返回默认值，且不出现嵌套键。"""
    cfg_loaded = cfg.load_config()
    assert cfg_loaded["agent_max_turns"] == 200
    assert "agent_session_auto_save" not in cfg_loaded
    assert "agent_session_retention_days" not in cfg_loaded
    assert "agent_session_max_files" not in cfg_loaded
    assert cfg_loaded["agent_subagent_enabled"] is True
    assert cfg_loaded["agent_subagent_max_depth"] == 1
    assert "agent_config" not in cfg_loaded


def test_load_config_discards_legacy_agent_session_keys(isolated_config):
    """旧配置中的服务端会话持久化键被丢弃，不会继续暴露或保存。"""
    (isolated_config / "config.json").write_text(
        json.dumps({"agent_config": {
            "agent_session_auto_save": True,
            "agent_session_retention_days": 3,
            "agent_session_max_files": 200,
            "agent_max_turns": 100,
        }}),
        encoding="utf-8",
    )
    loaded = cfg.load_config()
    assert loaded["agent_max_turns"] == 100
    for key in ("agent_session_auto_save", "agent_session_retention_days", "agent_session_max_files"):
        assert key not in loaded

    cfg.save_config({"agent_max_turns": 101})
    saved = json.loads((isolated_config / "config.json").read_text(encoding="utf-8"))
    assert "agent_session_auto_save" not in saved.get("agent_config", {})
    assert "agent_session_retention_days" not in saved.get("agent_config", {})
    assert "agent_session_max_files" not in saved.get("agent_config", {})


def test_subagent_config_loads_from_nested_agent_config(isolated_config):
    """子 Agent 开关和最大嵌套层数应从 agent_config 展开并规范化。"""
    (isolated_config / "config.json").write_text(
        json.dumps({"agent_config": {"agent_subagent_enabled": False, "agent_subagent_max_depth": "3"}}),
        encoding="utf-8",
    )
    cfg_loaded = cfg.load_config()
    assert cfg_loaded["agent_subagent_enabled"] is False
    assert cfg_loaded["agent_subagent_max_depth"] == 3


def test_subagent_config_saves_into_nested_agent_config(isolated_config):
    """子 Agent 配置保存后应归组到 agent_config，供服务重启后读取。"""
    cfg.save_config({"agent_subagent_enabled": False, "agent_subagent_max_depth": -2})
    raw = _read_raw(isolated_config)
    assert raw["agent_config"]["agent_subagent_enabled"] is False
    assert raw["agent_config"]["agent_subagent_max_depth"] == 0


def test_agent_flow_master_switches_default_on(isolated_config):
    """agent/flow 总开关默认开启，仅显式设 false 才关闭。"""
    cfg_loaded = cfg.load_config()
    assert cfg_loaded["agent_enabled"] is True
    assert cfg_loaded["flow_enabled"] is True


def test_agent_flow_master_switches_load_from_nested(isolated_config):
    """总开关从 agent_config 嵌套读取并布尔归一化（显式 false 生效）。"""
    (isolated_config / "config.json").write_text(
        json.dumps({"agent_config": {"agent_enabled": False, "flow_enabled": False}}),
        encoding="utf-8",
    )
    cfg_loaded = cfg.load_config()
    assert cfg_loaded["agent_enabled"] is False
    assert cfg_loaded["flow_enabled"] is False


def test_agent_flow_master_switches_save_into_nested(isolated_config):
    """总开关保存后归组到 agent_config，磁盘顶层不再保留。"""
    cfg.save_config({"agent_enabled": False, "flow_enabled": False})
    raw = _read_raw(isolated_config)
    assert raw["agent_config"]["agent_enabled"] is False
    assert raw["agent_config"]["flow_enabled"] is False
    assert "agent_enabled" not in raw
    assert "flow_enabled" not in raw
