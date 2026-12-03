"""系统内部错误日志 — 将内部异常详情写入 ~/.akm/error.log，避免泄露给客户端。"""

import json
import os
from datetime import datetime


ERROR_LOG_DIR = os.path.expanduser("~/.akm")
os.makedirs(ERROR_LOG_DIR, exist_ok=True)
ERROR_LOG_PATH = os.path.join(ERROR_LOG_DIR, "error.log")


def write_error_log(
    source: str,
    error: str,
    traceback_str: str | None = None,
    request_path: str = "",
    extra: dict | None = None,
) -> None:
    """将内部错误详情以 JSON 行写入 ~/.akm/error.log。

    参数:
        source: 错误来源标识，如 "server.global_exception"、"proxy.forward"
        error: 错误信息的简短描述（通常为 str(exc)）
        traceback_str: 完整的调用栈字符串（来自 traceback.format_exc()）
        request_path: 触发错误的请求路径（如果有）
        extra: 额外的上下文信息（如 key_alias、model 等）
    """
    payload = {
        "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "source": source,
        "error": error,
        "traceback": traceback_str or "",
        "request_path": request_path,
        "extra": extra or {},
    }
    line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        # O_APPEND 下单次 write 是原子的，多线程并发追加不会串行打断对方；
        # 这里刻意不加锁，否则一次慢磁盘会把所有请求线程一起堵住。
        fd = os.open(ERROR_LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception:
        # 连日志都写不了时不能再抛异常，否则会把主链路一起带走
        pass
