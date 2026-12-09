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

PRIVATE = dict(subject_kind="private", subject_id="u1", scope="private")
GROUP = dict(subject_kind="group", subject_id="g1", scope="group")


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
    """内存版侧车存储，接口对齐 PluginStore 的 async Result 方法。

    每个 async 方法都让出一次事件循环（sleep(0)），使 gather 下的并发能真正
    交替，从而测到 ``asyncio.Lock`` 的互斥作用。
    """

    enabled = True

    def __init__(self, data: Optional[Dict[str, Any]] = None) -> None:
        self.data: Dict[str, Any] = dict(data or {})

    async def keys(self, prefix: str = "") -> Any:
        await asyncio.sleep(0)
        return Ok([k for k in self.data if k.startswith(prefix)])

    async def get(self, key: str) -> Any:
        await asyncio.sleep(0)
        if key in self.data:
            return Ok(self.data[key])
        return Err(SdkError("not found"))

    async def set(self, key: str, value: Any) -> Any:
        await asyncio.sleep(0)
        self.data[key] = value
        return Ok(None)

    async def delete(self, key: str) -> Any:
        await asyncio.sleep(0)
        if key in self.data:
            del self.data[key]
            return Ok(True)
        return Ok(False)


class _FailingKeysStore(_Store):
    """列举即失败的存储，验证列举异常不清空历史数据。"""

    async def keys(self, prefix: str = "") -> Any:
        await asyncio.sleep(0)
        return Err(SdkError("simulated read failure"))


class _FailingGetStore(_Store):
    """keys 成功但 get 失败：验证单条坏记录被跳过且不回写清空。"""

    async def get(self, key: str) -> Any:
        await asyncio.sleep(0)
        return Err(SdkError("simulated get failure"))


def _plugin(store: _Store) -> MemoryGuardrailsPlugin:
    plugin = MemoryGuardrailsPlugin.__new__(MemoryGuardrailsPlugin)
    plugin.ctx = _Ctx()
    plugin.store = store
    plugin.logger = _Logger()
    # 锁由属性懒创建，这里无需手动赋值。
    return plugin


@pytest.mark.plugin_unit
async def test_record_trace_and_summary_projection() -> None:
    store = _Store()
    plugin = _plugin(store)

    result = await plugin.record_trace(
        anchor_kind="fact",
        anchor_id="anchor-1",
        milestone=True,
        emotion="curious",
        steps=[{"step": "试了一次"}],
        summary="记住了要点",
        **PRIVATE,
    )

    assert result.is_ok()
    listing = await plugin.list_records(scope="private")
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
async def test_list_by_stage_does_not_crash_with_trace() -> None:
    """库里有 trace 时，按 stage 查询不得因 None 快照块崩。"""
    store = _Store()
    plugin = _plugin(store)

    await plugin.record_trace(anchor_kind="fact", anchor_id="a1", summary="轨迹", **PRIVATE)
    snap = await plugin.record_snapshot(
        anchor_kind="fact", anchor_id="a1", stage="novice", summary="新手态", **PRIVATE,
    )
    assert snap.is_ok()

    listing = await plugin.list_records(stage="novice", scope="private")
    assert listing.is_ok()
    body = listing.value
    assert body["count"] == 1
    assert body["records"][0]["stage"] == "novice"


@pytest.mark.plugin_unit
async def test_naive_and_z_suffix_ttl_parse() -> None:
    """naive TTL 按 UTC 处理；Z 结尾可解析；prune 不抛 TypeError。"""
    store = _Store()
    plugin = _plugin(store)

    naive = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1", summary="naive 过期",
        ttl_until="2000-01-01T00:00:00", **PRIVATE,
    )
    z_suffix = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a2", summary="Z 结尾过期",
        ttl_until="2000-01-01T00:00:00Z", **PRIVATE,
    )
    assert naive.is_ok()
    assert z_suffix.is_ok()

    pruned = await plugin.prune_expired()
    assert pruned.is_ok()
    assert pruned.value["removed"] == 2


@pytest.mark.plugin_unit
async def test_invalid_ttl_returns_err() -> None:
    store = _Store()
    plugin = _plugin(store)

    result = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1", summary="x", ttl_until="not-a-time", **PRIVATE,
    )
    assert result.is_err()


@pytest.mark.plugin_unit
async def test_read_failure_does_not_wipe_data() -> None:
    """列举失败返回 Err，且预置历史记录不被清空或覆盖。"""
    pre = {"rec:old": {"record_id": "old", "anchor_id": "x", "record_kind": "gap", "scope": "private"}}
    failing = _FailingKeysStore(pre)
    plugin = _plugin(failing)

    listed = await plugin.list_records()
    assert listed.is_err()
    purged = await plugin.purge_anchor(anchor_kind="fact", anchor_id="x", **PRIVATE)
    assert purged.is_err()
    # 读失败没有把既有数据覆盖成空列表，也没删除旧记录。
    assert failing.data == pre


@pytest.mark.plugin_unit
async def test_get_failure_skipped_not_wiped() -> None:
    """keys 成功但 get 失败：坏记录被跳过，不崩、不清空其余数据。"""
    good = {"record_id": "good", "anchor_id": "x", "record_kind": "gap", "scope": "private"}
    store = _FailingGetStore({"rec:good": good})
    plugin = _plugin(store)

    listing = await plugin.list_records(scope="private")
    assert listing.is_ok()
    # get 失败的记录拿不到，未被回写清空。
    assert listing.value["count"] == 0
    assert store.data["rec:good"] == good


@pytest.mark.plugin_unit
async def test_concurrent_writes_no_loss() -> None:
    """并发写入口在锁内完成，记录不互相覆盖丢失。"""
    store = _Store()
    plugin = _plugin(store)

    async def one(i: int) -> Any:
        return await plugin.record_trace(
            anchor_kind="fact", anchor_id=f"a{i}", summary=f"轨迹 {i}", **PRIVATE,
        )

    results = await asyncio.gather(*(one(i) for i in range(10)))
    assert all(r.is_ok() for r in results)

    listing = await plugin.list_records(scope="private")
    assert listing.is_ok()
    assert listing.value["count"] == 10


@pytest.mark.plugin_unit
async def test_concurrent_snapshot_same_stage_collapses() -> None:
    """并发写同锚点 + 同作用域 + 同阶段快照，最终只剩最新一条（去重 + 锁）。"""
    store = _Store()
    plugin = _plugin(store)

    async def one(i: int) -> Any:
        return await plugin.record_snapshot(
            anchor_kind="fact", anchor_id="a1", stage="novice",
            summary=f"快照 {i}", **PRIVATE,
        )

    results = await asyncio.gather(*(one(i) for i in range(5)))
    assert all(r.is_ok() for r in results)

    listing = await plugin.list_records(scope="private", record_kind="snapshot")
    assert listing.is_ok()
    assert listing.value["count"] == 1


@pytest.mark.plugin_unit
async def test_scope_filter_isolation() -> None:
    """群聊记录与私聊记录按作用域过滤，互不串。"""
    store = _Store()
    plugin = _plugin(store)

    await plugin.record_gap(
        anchor_kind="fact", anchor_id="shared", note="群里缺口", **GROUP,
    )
    await plugin.record_gap(
        anchor_kind="fact", anchor_id="shared", note="私聊缺口", **PRIVATE,
    )

    group = await plugin.list_records(scope="group")
    private = await plugin.list_records(scope="private")
    assert group.value["count"] == 1
    assert private.value["count"] == 1
    assert group.value["records"][0]["gap_note"] == "群里缺口"
    assert private.value["records"][0]["gap_note"] == "私聊缺口"


@pytest.mark.plugin_unit
async def test_missing_scope_returns_only_unscoped() -> None:
    """不传作用域时只返空作用域记录，群聊记录不泄露到私聊查询。"""
    unscoped = {"record_id": "u", "anchor_id": "x", "record_kind": "gap",
                "subject_kind": None, "subject_id": None, "scope": None}
    group = {"record_id": "g", "anchor_id": "x", "record_kind": "gap",
             "subject_kind": "group", "subject_id": "g1", "scope": "group"}
    store = _Store({"rec:u": unscoped, "rec:g": group})
    plugin = _plugin(store)

    # 不传 scope：只能看到空域那条。
    default_list = await plugin.list_records()
    assert default_list.is_ok()
    assert default_list.value["count"] == 1
    assert default_list.value["records"][0]["record_id"] == "u"

    # 传 group：只看到群域那条。
    group_list = await plugin.list_records(scope="group")
    assert group_list.value["count"] == 1
    assert group_list.value["records"][0]["record_id"] == "g"


@pytest.mark.plugin_unit
async def test_delete_rejects_wrong_scope() -> None:
    """跨作用域删除被拒绝；同作用域删除成功。"""
    store = _Store()
    plugin = _plugin(store)

    saved = await plugin.record_gap(
        anchor_kind="fact", anchor_id="a1", note="私聊缺口", **PRIVATE,
    )
    rid = saved.value["record_id"]

    wrong = await plugin.delete_record(rid, **GROUP)
    assert wrong.is_err()

    right = await plugin.delete_record(rid, **PRIVATE)
    assert right.is_ok()

    after = await plugin.list_records(scope="private")
    assert after.value["count"] == 0


@pytest.mark.plugin_unit
async def test_purge_anchor_scoped() -> None:
    """purge 只清同锚点 + 同作用域的记录，跨域记录保留。"""
    store = _Store()
    plugin = _plugin(store)

    await plugin.record_trace(anchor_kind="fact", anchor_id="a1", summary="私 t1", **PRIVATE)
    await plugin.record_gap(anchor_kind="fact", anchor_id="a1", note="私 g1", **PRIVATE)
    await plugin.record_gap(anchor_kind="fact", anchor_id="a1", note="群 g1", **GROUP)

    purged = await plugin.purge_anchor(anchor_kind="fact", anchor_id="a1", **PRIVATE)
    assert purged.is_ok()
    assert purged.value["purged"] == 2

    group_left = await plugin.list_records(scope="group")
    assert group_left.value["count"] == 1


@pytest.mark.plugin_unit
async def test_full_return_contains_steps_and_source() -> None:
    """full=True 时返回完整字段，含 steps / source 原话。"""
    store = _Store()
    plugin = _plugin(store)

    await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1",
        steps=[{"step": "试了一次", "outcome": "失败"}], summary="轨迹", **PRIVATE,
    )
    await plugin.record_gap(
        anchor_kind="fact", anchor_id="a1", note="跳步", source="当时原话片段", **PRIVATE,
    )

    listing = await plugin.list_records(scope="private", full=True)
    assert listing.is_ok()
    by_kind = {r["record_kind"]: r for r in listing.value["records"]}

    trace = by_kind["trace"]
    assert trace["process_trace"]["steps"] == [{"step": "试了一次", "outcome": "失败"}]
    gap = by_kind["gap"]
    assert gap["remember_gap"]["source"] == "当时原话片段"


@pytest.mark.plugin_unit
async def test_anchor_validation_rejects_empty() -> None:
    """锚点为空返回 Err，不写入。"""
    store = _Store()
    plugin = _plugin(store)

    bad_kind = await plugin.record_trace(anchor_kind="", anchor_id="a1", summary="x", **PRIVATE)
    bad_id = await plugin.record_trace(anchor_kind="fact", anchor_id="", summary="x", **PRIVATE)
    assert bad_kind.is_err()
    assert bad_id.is_err()

    listing = await plugin.list_records(scope="private")
    assert listing.value["count"] == 0


@pytest.mark.plugin_unit
async def test_steps_long_field_truncated() -> None:
    """steps 内超长字符串被裁剪到字段长度上限。"""
    store = _Store()
    plugin = _plugin(store)

    long_text = "字" * 250
    saved = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1", steps=[{"step": long_text}], **PRIVATE,
    )
    assert saved.is_ok()

    listing = await plugin.list_records(scope="private", full=True)
    record = listing.value["records"][0]
    step = record["process_trace"]["steps"][0]
    assert len(step["step"]) == 200


@pytest.mark.plugin_unit
async def test_emotion_non_string_normalized_to_none() -> None:
    """emotion 非字符串归一为 None，不报错。"""
    store = _Store()
    plugin = _plugin(store)

    saved = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1", emotion=123, **PRIVATE,
    )
    assert saved.is_ok()

    listing = await plugin.list_records(scope="private", full=True)
    record = listing.value["records"][0]
    assert record["process_trace"]["emotion"] is None


@pytest.mark.plugin_unit
async def test_retained_flag() -> None:
    """里程碑或长期保留记 retained=True；非里程碑且有 TTL 记 retained=False。"""
    store = _Store()
    plugin = _plugin(store)

    milestone = await plugin.record_trace(
        anchor_kind="fact", anchor_id="m", milestone=True, summary="里程碑", **PRIVATE,
    )
    long_term = await plugin.record_trace(
        anchor_kind="fact", anchor_id="l", summary="长期", **PRIVATE,
    )
    ttl = await plugin.record_trace(
        anchor_kind="fact", anchor_id="t", summary="短期",
        ttl_until="2000-01-01T00:00:00", **PRIVATE,
    )
    assert milestone.is_ok() and long_term.is_ok() and ttl.is_ok()

    listing = await plugin.list_records(scope="private", full=True)
    retained = {r["anchor_id"]: r["process_trace"]["retained"] for r in listing.value["records"]}
    assert retained["m"] is True
    assert retained["l"] is True
    assert retained["t"] is False


@pytest.mark.plugin_unit
async def test_prune_removes_expired_record() -> None:
    """已过期记录被 prune 删除，未过期保留。"""
    store = _Store()
    plugin = _plugin(store)

    expired = await plugin.record_trace(
        anchor_kind="fact", anchor_id="exp", summary="过期",
        ttl_until="2000-01-01T00:00:00", **PRIVATE,
    )
    fresh = await plugin.record_trace(
        anchor_kind="fact", anchor_id="fresh", summary="未过期", **PRIVATE,
    )
    assert expired.is_ok() and fresh.is_ok()

    pruned = await plugin.prune_expired()
    assert pruned.is_ok()
    assert pruned.value["removed"] == 1

    listing = await plugin.list_records(scope="private")
    assert listing.value["count"] == 1
    assert listing.value["records"][0]["anchor_id"] == "fresh"


@pytest.mark.plugin_unit
async def test_non_jsonable_steps_rejected() -> None:
    """steps 含不可序列化内容（如 set）时写入被拒，不落到存储。"""
    store = _Store()
    plugin = _plugin(store)

    result = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1",
        steps=[{"step": "x", "tags": {"a", "b"}}], **PRIVATE,
    )
    assert result.is_err()

    listing = await plugin.list_records(scope="private")
    assert listing.value["count"] == 0

