"""审计日志：写入、查询、清理"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from akm.db import get_connection

logger = logging.getLogger("akm.audit")


def _compact_audit_db(conn) -> None:
    """压缩审计数据库并尽量截断 WAL/SHM。

    项目默认启用 SQLite WAL 模式。仅执行 DELETE/UPDATE 即使配合 VACUUM，
    `akm.db-wal` 也可能还保留较大体积，导致设置页里看到的“占用”在清空后仍明显偏大。
    这里在数据变更后串行执行 VACUUM 与 wal checkpoint truncate，
    让数据库主文件和 WAL 文件都尽量回收到接近真实占用。
    """
    conn.execute("VACUUM")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def write_log(data: dict) -> None:
    """写入一条审计日志（同步版本）"""
    _do_write(data)


def _do_write(data: dict) -> None:
    """执行实际写入操作"""
    conn = get_connection()
    try:
        conn.execute(
        """INSERT INTO audit_logs
           (timestamp, provider, key_alias, model, request_body,
             response_body, status_code, latency_ms, error,
             request_headers,
             prompt_tokens, completion_tokens, total_tokens, cached_tokens, cache_creation_tokens,
             client_request_headers, client_request_body, upstream_request_headers, upstream_response_body,
             attempts, upstream_model, response_model, model_mismatch)
             VALUES (datetime('now', 'localtime'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            data.get("provider", ""),
            data.get("key_alias", ""),
            data.get("model", ""),
            data.get("request_body", ""),
            data.get("response_body", ""),
            data.get("status_code", 0),
            data.get("latency_ms", 0),
            data.get("error", ""),
            data.get("request_headers", ""),
            data.get("prompt_tokens", 0),
            data.get("completion_tokens", 0),
            data.get("total_tokens", 0),
            data.get("cached_tokens", 0),
            data.get("cache_creation_tokens", 0),
            data.get("client_request_headers", ""),
            data.get("client_request_body", ""),
            data.get("upstream_request_headers", ""),
            data.get("upstream_response_body", ""),
            data.get("attempts", ""),
            data.get("upstream_model", ""),
            # 换模型检测：上游实际返回的 model 与三态标记
            # None 表示「没取到」，与 0「确认一致」严格区分，避免统计把未知当干净
            data.get("response_model", ""),
            data.get("model_mismatch"),
            ),
        )
        conn.commit()
    finally:
        # 审计写入在后台队列里高频调用，INSERT/commit 失败时若不归还连接，
        # 长期运行会累积大量悬挂的 SQLite 句柄
        conn.close()


async def write_log_async(data: dict) -> None:
    """异步写入审计日志（在线程池中执行，避免阻塞事件循环）"""
    await asyncio.to_thread(_do_write, data)


class AuditLogQueue:
    """有界审计队列：使用固定 worker 消化写日志任务，避免无限 create_task 堆积。

    设计目标：
    1. 日志写入不阻塞主请求链路。
    2. 高峰期不再为每条日志单独创建后台任务，避免任务数量失控。
    3. 队列满时优先丢弃新增日志，并把背压信息暴露给健康监护层。
    """

    def __init__(self, maxsize: int = 512):
        self.maxsize = max(1, int(maxsize or 512))
        self._queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=self.maxsize)
        self._worker_task: asyncio.Task | None = None
        self._stopped = False
        self.dropped_count = 0
        self.failure_count = 0
        self.last_error = ""
        self.last_success_at = 0.0

    def qsize(self) -> int:
        return self._queue.qsize()

    def is_stopped(self) -> bool:
        """返回队列是否处于拒收新日志的停止态。"""
        return self._stopped

    def worker_alive(self) -> bool:
        """返回后台 worker 是否仍在运行。"""
        return self._worker_task is not None and not self._worker_task.done()

    async def start(self) -> None:
        """启动单 worker 消费队列。"""
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._stopped = False
        self._worker_task = asyncio.create_task(self._worker_loop())

    async def stop(self, timeout: float = 5.0) -> None:
        """停止 worker，并尽量在超时内等队列中已提交任务完成。"""
        self._stopped = True
        try:
            # worker 卡在写库上时 join 会永不返回，关停必须有上限
            await asyncio.wait_for(self._queue.join(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(f"审计队列关停超时（{timeout}s），丢弃 {self._queue.qsize()} 条待写日志")
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None

    async def submit(self, data: dict) -> bool:
        """提交一条日志；满载时直接丢弃并返回 False。"""
        if self._stopped:
            self._note_dropped("队列已停止")
            return False
        try:
            self._queue.put_nowait(dict(data))
            return True
        except asyncio.QueueFull:
            self._note_dropped("队列已满")
            return False

    def _note_dropped(self, reason: str) -> None:
        """记录丢弃：首次与每 100 条打一条日志，避免刷屏又不至于无声。"""
        self.dropped_count += 1
        if self.dropped_count == 1 or self.dropped_count % 100 == 0:
            logger.warning(f"审计日志丢弃（{reason}）：累计 {self.dropped_count} 条")

    async def _worker_loop(self) -> None:
        """持续消费队列，顺序写库，减少并发写 SQLite 的冲突。"""
        while True:
            item = await self._queue.get()
            try:
                await write_log_async(item)
                self.last_success_at = asyncio.get_running_loop().time()
            except Exception as exc:
                self.failure_count += 1
                self.last_error = str(exc)
            finally:
                self._queue.task_done()


async def list_logs_async(
    provider: str | None = None,
    limit: int = 50,
    offset: int = 0,
    order: str = "DESC",
    hide_empty: bool = False,
    hide_est: bool = False,
    status: str = "all",
    key_alias: str = "",
    days: int = 0,
    mismatch: bool = False,
) -> list[dict]:
    """异步查询日志，避免管理台轮询时阻塞事件循环。"""
    return await asyncio.to_thread(
        list_logs,
        provider,
        limit,
        offset,
        order,
        hide_empty,
        hide_est,
        status,
        key_alias,
        days,
        mismatch,
    )


async def count_logs_async(
    provider: str | None = None,
    hide_empty: bool = False,
    hide_est: bool = False,
    status: str = "all",
    key_alias: str = "",
    days: int = 0,
    mismatch: bool = False,
) -> int:
    """异步统计日志数量，避免同步 COUNT 阻塞请求处理。"""
    return await asyncio.to_thread(
        count_logs,
        provider,
        hide_empty,
        hide_est,
        status,
        key_alias,
        days,
        mismatch,
    )


def list_logs(
    provider: str | None = None,
    limit: int = 50,
    offset: int = 0,
    order: str = "DESC",
    hide_empty: bool = False,
    hide_est: bool = False,
    status: str = "all",
    key_alias: str = "",
    days: int = 0,
    mismatch: bool = False,
) -> list[dict]:
    """查询日志，支持分页、供应商筛选、排序、过滤空记录、状态筛选和时间范围

    order: "ASC" 按时间正序（旧→新），"DESC" 倒序（新→旧），默认 DESC
    hide_empty: True 时仅保留含请求/响应体内容的可回放记录（纯错误/空记录被过滤）
    body 相关列（request_body / response_body / client_request_body /
    upstream_response_body）任一非空即保留，见下方过滤条件。
    status: "all" 全部, "success" 仅成功(2xx), "failed" 仅失败(非2xx)
    key_alias: 按 Key 别名筛选
    days: 时间范围（天），0 表示不限制
    """
    order_clause = "ORDER BY id ASC" if order.upper() == "ASC" else "ORDER BY id DESC"
    filters = ""
    params = []
    if days > 0:
        # 自然日范围：1=今天，7=最近7个自然日（含今天），30 同理。
        # days=1 -> offset=0；days=7 -> offset=-6。
        day_offset = 1 - days
        filters += " AND timestamp >= datetime(date('now', 'localtime', ? || ' days'))"
        params.append(str(day_offset))
    if hide_empty:
        # “仅对话”判定：任一请求体/响应体列有内容即视为可回放的对话。
        # schema 演进后，客户端原始请求体与上游响应体分别落在
        # client_request_body / upstream_response_body，request_body / response_body
        # 仅在有协议转换(adapter)时记录转换后格式，因此不能用单列判断。
        filters += " AND (request_body != '' OR response_body != '' OR client_request_body != '' OR upstream_response_body != '')"
    if hide_est:
        # 默认隐藏 Codex Desktop 一类“est + 元数据特征”请求：
        # 只有同时满足 estimated 标记、极低延迟、极小 completion 才过滤，
        # 尽量避免误伤真正对话请求。
        filters += " AND NOT (request_headers LIKE '%usage_estimated_light%' AND latency_ms <= 5 AND completion_tokens <= 200)"
    if status == "success":
        filters += " AND status_code >= 200 AND status_code < 300"
    elif status == "failed":
        filters += " AND (status_code < 200 OR status_code >= 300)"
    if key_alias:
        filters += " AND key_alias = ?"
        params.append(key_alias)
    if mismatch:
        # 只筛「确认被换模型」的记录：NULL（没取到）与 0（一致）都不算
        filters += " AND model_mismatch = 1"
    conn = get_connection()
    try:
        if provider:
            rows = conn.execute(
                f"""SELECT * FROM audit_logs
                   WHERE provider = ? {filters}
                   {order_clause} LIMIT ? OFFSET ?""",
                (provider, *params, limit, offset),
            ).fetchall()
        else:
            rows = conn.execute(
                f"""SELECT * FROM audit_logs
                   WHERE 1=1 {filters}
                   {order_clause} LIMIT ? OFFSET ?""",
                (*params, limit, offset),
            ).fetchall()
    finally:
        # 管理台日志页高频轮询，查询异常时必须归还连接
        conn.close()
    return [dict(r) for r in rows]


def count_logs(
    provider: str | None = None,
    hide_empty: bool = False,
    hide_est: bool = False,
    status: str = "all",
    key_alias: str = "",
    days: int = 0,
    mismatch: bool = False,
) -> int:
    """统计日志总数，可按供应商筛选，可选过滤空记录、状态和时间范围"""
    filters = ""
    params = []
    if days > 0:
        # 自然日范围：1=今天，7=最近7个自然日（含今天），30 同理。
        day_offset = 1 - days
        filters += " AND timestamp >= datetime(date('now', 'localtime', ? || ' days'))"
        params.append(str(day_offset))
    if hide_empty:
        filters += " AND (request_body != '' OR response_body != '' OR client_request_body != '' OR upstream_response_body != '')"
    if hide_est:
        filters += " AND NOT (request_headers LIKE '%usage_estimated_light%' AND latency_ms <= 5 AND completion_tokens <= 200)"
    if status == "success":
        filters += " AND status_code >= 200 AND status_code < 300"
    elif status == "failed":
        filters += " AND (status_code < 200 OR status_code >= 300)"
    if key_alias:
        filters += " AND key_alias = ?"
        params.append(key_alias)
    if mismatch:
        # 只筛「确认被换模型」的记录：NULL（没取到）与 0（一致）都不算
        filters += " AND model_mismatch = 1"
    conn = get_connection()
    try:
        if provider:
            row = conn.execute(
                f"SELECT COUNT(*) FROM audit_logs WHERE provider = ? {filters}",
                (provider, *params),
            ).fetchone()
        else:
            row = conn.execute(
                f"SELECT COUNT(*) FROM audit_logs WHERE 1=1 {filters}",
                (*params,),
            ).fetchone()
    finally:
        # 统计与列表成对调用，同样需要异常安全的连接归还
        conn.close()
    return row[0] if row else 0


def clean_logs(before: str) -> int:
    """清理指定日期之前的日志，返回删除条数

    before: YYYY-MM-DD 格式的日期字符串
    """
    try:
        datetime.strptime(before, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"日期格式错误: {before}，需要 YYYY-MM-DD") from None
    conn = get_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM audit_logs WHERE timestamp < ?", (before,)
        )
        conn.commit()
        count = cursor.rowcount
        # 回收被删除数据占用的磁盘空间，并截断 WAL，避免设置页里看到的占用长期虚高。
        _compact_audit_db(conn)
    finally:
        # VACUUM 失败（例如并发写锁）时也必须归还连接，否则清理链路会卡住句柄
        conn.close()
    return count


async def clean_logs_async(before: str) -> int:
    """异步清理日志，避免 DELETE/VACUUM 长时间占用事件循环。"""
    return await asyncio.to_thread(clean_logs, before)


def clean_log_bodies() -> int:
    """清空审计日志的请求体/响应体及大体积请求头快照，保留来源头。"""
    conn = get_connection()
    try:
        cursor = conn.execute(
            """UPDATE audit_logs
               SET request_body = '', response_body = '',
                   client_request_body = '', upstream_response_body = '',
                   client_request_headers = '', upstream_request_headers = ''
               WHERE request_body != '' OR response_body != ''
                  OR client_request_body != '' OR upstream_response_body != ''
                  OR client_request_headers != '' OR upstream_request_headers != ''"""
        )
        conn.commit()
        count = cursor.rowcount
        # 释放清空文本后仍占用的磁盘空间，并截断 WAL，避免“清空 body 后占用不变”。
        _compact_audit_db(conn)
    finally:
        # 大批量 UPDATE/VACUUM 期间异常时必须归还连接
        conn.close()
    return count


async def clean_log_bodies_async() -> int:
    """异步清空日志体，避免大批量 UPDATE/VACUUM 阻塞服务。"""
    return await asyncio.to_thread(clean_log_bodies)


def auto_cleanup_logs() -> bool:
    """根据 `log_retention_days` 配置自动清理过期审计日志。

    在服务启动时和系统唤醒恢复时调用，计算阈值日期并清理超出保留天数的旧日志。
    该函数可在同步线程中安全调用。
    """
    try:
        from akm.config import get as config_get
    except ImportError:
        logger.warning("无法加载配置，跳过自动日志清理")
        return False
    retention_days = int(config_get("log_retention_days", 30) or 30)
    if retention_days <= 0:
        logger.info("log_retention_days 为 0，永久保留日志")
        return False
    # 用带时区的 UTC 时间，替换已弃用的 datetime.utcnow()
    threshold = (datetime.now(timezone.utc) - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    try:
        count = clean_logs(threshold)
        if count > 0:
            logger.info("自动日志清理完成: 清理 %s 之前日志，共 %d 条", threshold, count)
        return True
    except Exception as exc:
        logger.warning("自动日志清理失败: %s", exc)
        return False
