"""akm/error_log.py 的测试：内部错误日志写入。

这条路径是「客户端只看到 500、细节只落本地文件」的唯一出口，坏了就意味着
线上排障彻底失明；同时它不能自己抛异常把主链路带走。
"""

import json
import os

import pytest

from akm import error_log


@pytest.fixture()
def log_file(tmp_path, monkeypatch):
    """把 ERROR_LOG_PATH 指到临时文件（模块级常量，必须 monkeypatch）。"""
    path = tmp_path / "error.log"
    monkeypatch.setattr(error_log, "ERROR_LOG_PATH", str(path))
    return path


def _lines(path):
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_write_error_log_appends_json_line(log_file):
    """写一行 JSON：字段齐全、可解析、以换行结尾。"""
    error_log.write_error_log(
        source="proxy.forward",
        error="upstream 500",
        traceback_str="Traceback ...",
        request_path="/v1/chat/completions",
        extra={"key_alias": "work", "model": "gpt-x"},
    )

    raw = log_file.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    payload = json.loads(_lines(log_file)[0])
    assert payload["source"] == "proxy.forward"
    assert payload["error"] == "upstream 500"
    assert payload["traceback"] == "Traceback ..."
    assert payload["request_path"] == "/v1/chat/completions"
    assert payload["extra"] == {"key_alias": "work", "model": "gpt-x"}
    # ts 是带时区的 ISO 时间戳，前端按字符串直接用
    assert "T" in payload["ts"]


def test_write_error_log_defaults_and_multiple_appends(log_file):
    """可选参数缺省为空；多次调用必须逐行追加而不是覆盖。"""
    error_log.write_error_log("server.global_exception", "boom")
    error_log.write_error_log("server.global_exception", "boom again")

    lines = _lines(log_file)
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["traceback"] == ""
    assert first["request_path"] == ""
    assert first["extra"] == {}
    assert json.loads(lines[1])["error"] == "boom again"


def test_write_error_log_creates_file_with_0600(log_file):
    """错误日志可能含密钥片段，落盘权限必须是 owner-only。"""
    error_log.write_error_log("test", "x")
    assert log_file.exists()
    assert os.stat(log_file).st_mode & 0o777 == 0o600


def test_write_error_log_never_raises_when_path_unusable(tmp_path, monkeypatch):
    """写不了日志时（路径是个目录）必须静默吞掉，不能把主链路带走。"""
    monkeypatch.setattr(error_log, "ERROR_LOG_PATH", str(tmp_path))  # 目录，open 必然失败
    error_log.write_error_log("test", "should not raise")
