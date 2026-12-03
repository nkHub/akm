"""akm/flow/path_lock.py 的测试：项目路径互斥锁。

这块逻辑原来完全没测试，但它决定「两个编码节点会不会同时改同一个目录」，
一旦失效是静默的数据损坏，不会有报错提示。
"""

import asyncio
import os

import pytest

from akm.flow import path_lock


@pytest.fixture(autouse=True)
def _clean_locks():
    """每个用例前后清空模块级状态，避免用例之间互相影响。"""
    path_lock._holders.clear()
    path_lock._queues.clear()
    yield
    path_lock._holders.clear()
    path_lock._queues.clear()


# ── normalize_project_path ──────────────────────────────────────

def test_normalize_project_path_absolute_stable():
    """同一目录的不同写法必须归一到同一个 key，否则锁形同虚设。"""
    a = path_lock.normalize_project_path("/tmp")
    b = path_lock.normalize_project_path("//tmp/./")
    c = path_lock.normalize_project_path("/tmp/")
    assert a == b == c
    assert os.path.isabs(a)
    # 归一结果必须是 realpath（macOS 上 /tmp 是指向 /private/tmp 的软链）
    assert a == os.path.realpath("/tmp")


def test_normalize_project_path_relative_and_empty(monkeypatch, tmp_path):
    """相对路径按 cwd 解析；空串/None 视为当前目录。"""
    monkeypatch.chdir(tmp_path)
    expected = path_lock.normalize_project_path(str(tmp_path))
    assert path_lock.normalize_project_path(".") == expected
    assert path_lock.normalize_project_path("") == expected
    assert path_lock.normalize_project_path(None) == expected
    assert path_lock.normalize_project_path("   ") == expected


def test_normalize_project_path_expands_user(monkeypatch, tmp_path):
    """~ 要展开，否则 ~/x 与 /Users/.../x 会被当成两把不同的锁。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    assert path_lock.normalize_project_path("~") == path_lock.normalize_project_path(str(tmp_path))


# ── acquire / release ───────────────────────────────────────────

async def test_acquire_free_path_takes_lock_immediately(tmp_path):
    """路径空闲时立刻拿到锁，且 debug 快照能看到持有者。"""
    path = str(tmp_path)
    release = await path_lock.acquire_path_lock(path, "run_1", "node_a")
    debug = path_lock.path_lock_debug()
    assert debug["holders"][path_lock.normalize_project_path(path)] == ("run_1", "node_a")
    release()
    assert path_lock.path_lock_debug()["holders"] == {}


async def test_acquire_waits_then_inherits_on_release(tmp_path):
    """后到者必须等前者释放，释放时把持有权直接移交给排队者。"""
    path = str(tmp_path)
    key = path_lock.normalize_project_path(path)
    release_a = await path_lock.acquire_path_lock(path, "run_1", "node_a")

    wait_b = asyncio.create_task(path_lock.acquire_path_lock(path, "run_2", "node_b"))
    await asyncio.sleep(0)  # 让 B 进队
    assert not wait_b.done()
    assert path_lock.path_lock_debug()["queueSizes"] == {key: 1}

    release_a()
    holder = await asyncio.wait_for(wait_b, timeout=1)
    # 移交后持有者换成 B
    assert path_lock.path_lock_debug()["holders"][key] == ("run_2", "node_b")
    holder()


async def test_release_is_idempotent(tmp_path):
    """重复释放不能把锁从后来的持有者手里抢走。"""
    path = str(tmp_path)
    key = path_lock.normalize_project_path(path)
    release_a = await path_lock.acquire_path_lock(path, "run_1", "node_a")
    wait_b = asyncio.create_task(path_lock.acquire_path_lock(path, "run_2", "node_b"))
    await asyncio.sleep(0)
    release_a()
    get_b = await asyncio.wait_for(wait_b, timeout=1)

    # A 的 release 再喊一次（比如 finally 被跑了两遍），不该影响 B
    release_a()
    assert path_lock.path_lock_debug()["holders"][key] == ("run_2", "node_b")
    get_b()
    assert path_lock.path_lock_debug()["holders"] == {}


# ── release_path_locks_for_run（cancel 路径）────────────────────

async def test_release_for_run_frees_held_and_rejects_waiters(tmp_path):
    """cancel 一个 run 时：它持有的锁要放掉，它排队的等待者要以 RuntimeError 拒绝。"""
    path = str(tmp_path)
    key = path_lock.normalize_project_path(path)
    release_a = await path_lock.acquire_path_lock(path, "run_1", "node_a")

    waiter = asyncio.create_task(path_lock.acquire_path_lock(path, "run_1", "node_b"))
    await asyncio.sleep(0)
    assert path_lock.path_lock_debug()["queueSizes"] == {key: 1}

    path_lock.release_path_locks_for_run("run_1")

    # 持有权已释放，队列里也没了（等待者被拒）
    assert key not in path_lock.path_lock_debug()["holders"]
    with pytest.raises(RuntimeError, match="cancelled"):
        await waiter
    release_a()  # 幂等，仍无副作用
    assert path_lock.path_lock_debug()["holders"] == {}


async def test_release_for_run_keeps_other_runs_queued(tmp_path):
    """取消一个 run 不能牵连别的 run 的排队者。"""
    path = str(tmp_path)
    key = path_lock.normalize_project_path(path)
    release_a = await path_lock.acquire_path_lock(path, "run_1", "node_a")

    cancelled = asyncio.create_task(path_lock.acquire_path_lock(path, "run_2", "node_b"))
    keep = asyncio.create_task(path_lock.acquire_path_lock(path, "run_3", "node_c"))
    await asyncio.sleep(0)
    assert path_lock.path_lock_debug()["queueSizes"] == {key: 2}

    path_lock.release_path_locks_for_run("run_2")

    with pytest.raises(RuntimeError, match="cancelled"):
        await cancelled
    release_a()
    get_c = await asyncio.wait_for(keep, timeout=1)
    assert path_lock.path_lock_debug()["holders"][key] == ("run_3", "node_c")
    get_c()


async def test_release_skips_cancelled_waiter_in_queue(tmp_path):
    """排队中的等待者被取消后，释放锁时不能把它抬成持有者，要让给下一个。

    否则锁交到一个已经没人跑的协程手里，整个 key 永久死锁。
    """
    path = str(tmp_path)
    key = path_lock.normalize_project_path(path)
    release_a = await path_lock.acquire_path_lock(path, "run_1", "node_a")

    dropped = asyncio.create_task(path_lock.acquire_path_lock(path, "run_2", "node_b"))
    keeper = asyncio.create_task(path_lock.acquire_path_lock(path, "run_3", "node_c"))
    await asyncio.sleep(0)
    assert path_lock.path_lock_debug()["queueSizes"] == {key: 2}

    # 模拟排队者所在 task 被取消：future 变成 done() 但还留在队列里
    dropped.cancel()
    with pytest.raises(asyncio.CancelledError):
        await dropped

    release_a()
    get_c = await asyncio.wait_for(keeper, timeout=1)
    assert path_lock.path_lock_debug()["holders"][key] == ("run_3", "node_c")
    get_c()
    assert path_lock.path_lock_debug()["holders"] == {}
