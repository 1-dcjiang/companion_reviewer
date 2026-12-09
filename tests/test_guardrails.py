"""记忆护栏插件确定性单元测试。

运行前提：在本体仓库环境内，`plugin.sdk.plugin` 可导入。插件目录拷贝到
`plugin/plugins/memory_guardrails/` 后，随仓库 pytest 一起执行。
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
from typing import Any, Dict, Optional

import pytest

from plugin.sdk.plugin import Ok, Err, SdkError

_HERE = pathlib.Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("memory_guardrails", _HERE / "__init__.py")
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
MemoryGuardrailsPlugin = _MOD.MemoryGuardrailsPlugin


class _Logger:
    def info(self, *args: Any, **kwargs: Any) -> None:
        pass

    def warning(self, *args: Any, **kwargs: Any) -> None:
        pass

    def exception(self, *args: Any, **kwargs: Any) -> None:
        pass


class _Ctx:
    def push_message(self, **kwargs: Any) -> Dict[str, Any]:
        return {"ok": True}


class _Store:
    """内存版侧车存储，接口对齐 PluginStore 的 async Result 方法。"""

    enabled = True

    def __init__(self, data: Optional[Dict[str, Any]] = None) -> None:
        self.data: Dict[str, Any] = dict(data or {})

    async def keys(self, prefix: str = "") -> Any:
        return Ok([k for k in self.data if k.startswith(prefix)])

    async def get(self, key: str) -> Any:
        if key in self.data:
            return Ok(self.data[key])
        return Err(SdkError("not found"))

    async def set(self, key: str, value: Any) -> Any:
        self.data[key] = value
        return Ok(None)

    async def delete(self, key: str) -> Any:
        if key in self.data:
            del self.data[key]
            return Ok(True)
        return Ok(False)


class _FailingStore(_Store):
    """列举即失败的存储，用于验证读异常不清空历史数据（S1）。"""

    async def keys(self, prefix: str = "") -> Any:
        return Err(SdkError("simulated read failure"))


def _plugin(store: _Store) -> MemoryGuardrailsPlugin:
    plugin = MemoryGuardrailsPlugin.__new__(MemoryGuardrailsPlugin)
    plugin.ctx = _Ctx()
    plugin.store = store
    plugin.logger = _Logger()
    plugin._rw_lock = asyncio.Lock()
    return plugin


@pytest.mark.plugin_unit
async def test_record_trace_and_summary_projection() -> None:
    store = _Store()
    plugin = _plugin(store)

    result = await plugin.record_trace(
        anchor_kind="fact",
        anchor_id="anchor-1",
        subject_kind="private",
        subject_id="u1",
        scope="private",
        milestone=True,
        emotion="curious",
        steps=[{"step": "试了一次"}],
        summary="记住了要点",
    )

    assert result.is_ok()
    listing = await plugin.list_records(anchor_id="anchor-1")
    assert listing.is_ok()
    body = listing.value
    assert body["count"] == 1
    record = body["records"][0]
    assert record["record_kind"] == "trace"
    assert record["scope"] == "private"
    # 摘要投影不含 steps / 原话。
    assert "steps" not in record
    assert "source" not in record


@pytest.mark.plugin_unit
async def test_list_by_stage_does_not_crash_with_trace_s3() -> None:
    """S3：库里有 trace 时，按 stage 查询不得因 None 块崩。"""
    store = _Store()
    plugin = _plugin(store)

    await plugin.record_trace(anchor_kind="fact", anchor_id="a1", summary="轨迹")
    snap = await plugin.record_snapshot(
        anchor_kind="fact", anchor_id="a1", stage="novice", summary="新手态"
    )
    assert snap.is_ok()

    listing = await plugin.list_records(stage="novice")
    assert listing.is_ok()
    body = listing.value
    assert body["count"] == 1
    assert body["records"][0]["stage"] == "novice"


@pytest.mark.plugin_unit
async def test_naive_ttl_does_not_raise_s6() -> None:
    """S6：naive TTL 写入不报错；prune 对 naive 时间比较不抛 TypeError。"""
    store = _Store()
    plugin = _plugin(store)

    # 过去时刻的 naive 时间（无时区），按 UTC 视为已过期。
    result = await plugin.record_trace(
        anchor_kind="fact",
        anchor_id="a1",
        summary="会过期的轨迹",
        ttl_until="2000-01-01T00:00:00",
    )
    assert result.is_ok()

    pruned = await plugin.prune_expired()
    assert pruned.is_ok()
    assert pruned.value["removed"] == 1


@pytest.mark.plugin_unit
async def test_invalid_ttl_returns_err() -> None:
    store = _Store()
    plugin = _plugin(store)

    result = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1", summary="x", ttl_until="not-a-time"
    )
    assert result.is_err()


@pytest.mark.plugin_unit
async def test_read_failure_does_not_wipe_data_s1() -> None:
    """S1：列举失败返回 Err，且预置历史记录不被清空或覆盖。"""
    pre = {"rec:old": {"record_id": "old", "anchor_id": "x", "record_kind": "gap"}}
    failing = _FailingStore(pre)
    plugin = _plugin(failing)

    listed = await plugin.list_records()
    assert listed.is_err()
    purged = await plugin.purge_anchor(anchor_kind="fact", anchor_id="x")
    assert purged.is_err()
    # 读失败没有把既有数据覆盖成空列表，也没删除旧记录。
    assert failing.data == pre


@pytest.mark.plugin_unit
async def test_concurrent_writes_no_loss_s2() -> None:
    """S2：并发写入口在锁内完成，记录不互相覆盖丢失。"""
    store = _Store()
    plugin = _plugin(store)

    async def one(i: int) -> Any:
        return await plugin.record_trace(
            anchor_kind="fact", anchor_id=f"a{i}", summary=f"轨迹 {i}"
        )

    results = await asyncio.gather(*(one(i) for i in range(10)))
    assert all(r.is_ok() for r in results)

    listing = await plugin.list_records()
    assert listing.is_ok()
    assert listing.value["count"] == 10


@pytest.mark.plugin_unit
async def test_scope_filter_isolation_s5() -> None:
    """S5：群聊记录与私聊记录按作用域过滤，互不串。"""
    store = _Store()
    plugin = _plugin(store)

    await plugin.record_gap(
        anchor_kind="fact", anchor_id="shared", note="群里缺口",
        subject_kind="group", subject_id="g1", scope="group",
    )
    await plugin.record_gap(
        anchor_kind="fact", anchor_id="shared", note="私聊缺口",
        subject_kind="private", subject_id="u1", scope="private",
    )

    group = await plugin.list_records(scope="group")
    private = await plugin.list_records(scope="private")
    assert group.value["count"] == 1
    assert private.value["count"] == 1
    assert group.value["records"][0]["gap_note"] == "群里缺口"
    assert private.value["records"][0]["gap_note"] == "私聊缺口"


@pytest.mark.plugin_unit
async def test_delete_and_purge_anchor() -> None:
    store = _Store()
    plugin = _plugin(store)

    await plugin.record_trace(anchor_kind="fact", anchor_id="a1", summary="t1")
    await plugin.record_gap(anchor_kind="fact", anchor_id="a1", note="g1")

    listing = await plugin.list_records(anchor_id="a1")
    assert listing.value["count"] == 2

    purged = await plugin.purge_anchor(anchor_kind="fact", anchor_id="a1")
    assert purged.is_ok()
    assert purged.value["purged"] == 2

    after = await plugin.list_records(anchor_id="a1")
    assert after.value["count"] == 0
