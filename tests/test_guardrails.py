"""陪伴角色审校插件确定性单元测试。

运行前提：在本体仓库环境内，`plugin.sdk.plugin` 可导入。插件目录拷贝到
`plugin/plugins/companion_reviewer/` 后，随仓库 pytest 一起执行。
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
from typing import Any, Dict, List, Optional

import pytest
from plugin.sdk.plugin import Err, Ok, SdkError

_HERE = pathlib.Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("companion_reviewer", _HERE / "__init__.py")
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
CompanionReviewerPlugin = _MOD.CompanionReviewerPlugin
REVIEW_RULES = _MOD.REVIEW_RULES

PRIVATE = dict(subject_kind="private", subject_id="u1", scope="private")
GROUP = dict(subject_kind="group", subject_id="g1", scope="group")


class _Logger:
    def info(self, *args: Any, **kwargs: Any) -> None:
        pass

    def warning(self, *args: Any, **kwargs: Any) -> None:
        pass

    def debug(self, *args: Any, **kwargs: Any) -> None:
        pass

    def exception(self, *args: Any, **kwargs: Any) -> None:
        pass


class _Ctx:
    def __init__(self, current_lanlan: Optional[str] = "lanlan_A") -> None:
        self.current_lanlan = current_lanlan

    def push_message(self, **kwargs: Any) -> Dict[str, Any]:
        return {"ok": True}


class _Store:
    """内存版侧车存储，接口对齐 PluginStore 的 async Result 方法。

    每个 async 方法都让出一次事件循环（sleep(0)），使 gather 下的并发能真正
    交替，从而测到 ``asyncio.Lock`` 的互斥作用。
    """

    enabled = True

    def __init__(self, data: Optional[Dict[str, Any]] = None, enabled: bool = True) -> None:
        self.data: Dict[str, Any] = dict(data or {})
        self.enabled = enabled

    async def keys(self, prefix: str = "") -> Any:
        await asyncio.sleep(0)
        return Ok([k for k in self.data if k.startswith(prefix)])

    async def get(self, key: str) -> Any:
        await asyncio.sleep(0)
        if key in self.data:
            return Ok(self.data[key])
        # 与真实 PluginStore 对齐：缺失 key 返回 Ok(None)，不返回 Err。
        return Ok(None)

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


class _FailingDeleteStore(_Store):
    """delete 失败：验证快照删旧不影响新记录，残留旧记录下次再合并。"""

    async def delete(self, key: str) -> Any:
        await asyncio.sleep(0)
        return Err(SdkError("simulated delete failure"))


class _FakeConfig:
    """最小有效配置替身：dump 返回给定配置 dict（async 对齐 SDK PluginConfig）。"""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None) -> None:
        self._cfg = cfg or {}

    async def dump(self, *, timeout: float = 5.0) -> Dict[str, Any]:
        return self._cfg


def _plugin(store: _Store, config: Optional[_FakeConfig] = None,
            lanlan: Optional[str] = "lanlan_A",
            host_ctx: Optional[_Ctx] = None) -> CompanionReviewerPlugin:
    plugin = CompanionReviewerPlugin.__new__(CompanionReviewerPlugin)
    plugin.ctx = _Ctx(current_lanlan=lanlan)
    # 生产路径优先取宿主上下文 _host_ctx；测试显式传入以覆盖该分支。
    if host_ctx is not None:
        plugin._host_ctx = host_ctx
    plugin.store = store
    plugin.logger = _Logger()
    plugin.config = config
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
    listing = await plugin.list_records(**PRIVATE)
    assert listing.is_ok()
    body = listing.value
    assert body["count"] == 1
    record = body["records"][0]
    assert record["record_kind"] == "trace"
    assert record["scope"] == "private"
    # 摘要投影不含 steps；缺口记录本身不存原话。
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

    listing = await plugin.list_records(stage="novice", **PRIVATE)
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
    pre = {"rec:gap:old": {"record_id": "old", "anchor_id": "x", "record_kind": "gap", "scope": "private"}}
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
    store = _FailingGetStore({"rec:gap:good": good})
    plugin = _plugin(store)

    listing = await plugin.list_records(**PRIVATE)
    assert listing.is_ok()
    # get 失败的记录拿不到，未被回写清空。
    assert listing.value["count"] == 0
    assert store.data["rec:gap:good"] == good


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

    listing = await plugin.list_records(**PRIVATE)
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

    listing = await plugin.list_records(record_kind="snapshot", **PRIVATE)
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

    group = await plugin.list_records(**GROUP)
    private = await plugin.list_records(**PRIVATE)
    assert group.value["count"] == 1
    assert private.value["count"] == 1
    assert group.value["records"][0]["gap_note"] == "群里缺口"
    assert private.value["records"][0]["gap_note"] == "私聊缺口"


@pytest.mark.plugin_unit
async def test_list_requires_scope_fields() -> None:
    """查询三字段必填：缺任一返回 Err，不再静默返空结果；传域后只返同主体记录。"""
    private = {"record_id": "u", "anchor_id": "x", "record_kind": "gap",
               "subject_kind": "private", "subject_id": "u1", "scope": "private",
               "lanlan_name": "lanlan_A"}
    group = {"record_id": "g", "anchor_id": "x", "record_kind": "gap",
             "subject_kind": "group", "subject_id": "g1", "scope": "group",
             "lanlan_name": "lanlan_A"}
    store = _Store({"rec:gap:u": private, "rec:gap:g": group})
    plugin = _plugin(store)

    # 不传三字段：直接拒绝，不返回 count: 0 的空结果误导模型。
    default_list = await plugin.list_records()
    assert default_list.is_err()

    # 传私聊域：只看到 u1 那条，跨群记录不泄露。
    private_list = await plugin.list_records(**PRIVATE)
    assert private_list.value["count"] == 1
    assert private_list.value["records"][0]["record_id"] == "u"

    group_list = await plugin.list_records(**GROUP)
    assert group_list.value["count"] == 1
    assert group_list.value["records"][0]["record_id"] == "g"


@pytest.mark.plugin_unit
async def test_list_skips_legacy_key_without_type_segment() -> None:
    """列举只扫三个类型段前缀；无类型段的旧 key（rec:<rid>）不再被公共前缀兜底命中。"""
    gap = {"record_id": "u", "anchor_id": "x", "record_kind": "gap",
           "subject_kind": "private", "subject_id": "u1", "scope": "private",
           "lanlan_name": "lanlan_A"}
    legacy = {"record_id": "legacy", "anchor_id": "x", "record_kind": "gap",
              "subject_kind": "private", "subject_id": "u1", "scope": "private",
              "lanlan_name": "lanlan_A"}
    store = _Store({"rec:gap:u": gap, "rec:legacy": legacy})
    plugin = _plugin(store)

    listed = await plugin.list_records(**PRIVATE)
    assert listed.is_ok()
    assert listed.value["count"] == 1
    assert listed.value["records"][0]["record_id"] == "u"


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

    after = await plugin.list_records(**PRIVATE)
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

    group_left = await plugin.list_records(**GROUP)
    assert group_left.value["count"] == 1


@pytest.mark.plugin_unit
async def test_list_records_isolated_by_lanlan() -> None:
    """角色 A 的记录不进入角色 B 的隔离视图。"""
    store = _Store()
    plugin_a = _plugin(store, lanlan="lanlan_A")
    plugin_b = _plugin(store, lanlan="lanlan_B")

    await plugin_a.record_trace(anchor_kind="fact", anchor_id="a1", summary="A 的轨迹", **PRIVATE)
    await plugin_a.record_gap(anchor_kind="fact", anchor_id="a1", note="A 的缺口", **PRIVATE)

    seen_by_b = await plugin_b.list_records(**PRIVATE)
    assert seen_by_b.is_ok()
    assert seen_by_b.value["count"] == 0

    seen_by_a = await plugin_a.list_records(**PRIVATE)
    assert seen_by_a.value["count"] == 2


@pytest.mark.plugin_unit
async def test_delete_purge_rejects_other_lanlan() -> None:
    """角色 B 删 / 清角色 A 的记录被拒绝，A 的记录保留。"""
    store = _Store()
    plugin_a = _plugin(store, lanlan="lanlan_A")
    plugin_b = _plugin(store, lanlan="lanlan_B")

    saved = await plugin_a.record_gap(anchor_kind="fact", anchor_id="a1", note="A 的缺口", **PRIVATE)
    rid = saved.value["record_id"]

    wrong_delete = await plugin_b.delete_record(rid, **PRIVATE)
    assert wrong_delete.is_err()
    assert "未找到记录" in str(wrong_delete.error)

    wrong_purge = await plugin_b.purge_anchor(anchor_kind="fact", anchor_id="a1", **PRIVATE)
    assert wrong_purge.is_ok()
    assert wrong_purge.value["purged"] == 0

    # A 的记录仍在，且只有 A 能看到。
    left = await plugin_a.list_records(**PRIVATE)
    assert left.value["count"] == 1


@pytest.mark.plugin_unit
async def test_legacy_record_not_visible_in_isolation_view() -> None:
    """缺 lanlan_name 的 legacy 记录不归任何角色，不进入隔离视图。"""
    legacy = {
        "record_id": "legacy", "anchor_kind": "fact", "anchor_id": "a1",
        "record_kind": "gap", "subject_kind": "private", "subject_id": "u1",
        "scope": "private", "remember_gap": {"note": "旧数据"},
    }
    store = _Store({"rec:gap:legacy": legacy})
    plugin = _plugin(store)

    listing = await plugin.list_records(**PRIVATE)
    assert listing.is_ok()
    assert listing.value["count"] == 0


@pytest.mark.plugin_unit
async def test_missing_lanlan_write_rejected() -> None:
    """取不到角色名时写入入口直接拒绝，不落 unknown 桶。"""
    store = _Store()
    unknown_plugin = _plugin(store, lanlan=None)

    saved = await unknown_plugin.record_trace(
        anchor_kind="fact", anchor_id="a1", summary="无角色上下文", **PRIVATE,
    )
    assert saved.is_err()
    assert "角色名" in str(saved.error)

    # 未写入任何记录，不存在 unknown 桶残留。
    assert store.data == {}


@pytest.mark.plugin_unit
async def test_full_return_contains_steps_without_source() -> None:
    """full=True 返回完整 steps；缺口只存 note，不持久化对话原话。"""
    store = _Store()
    plugin = _plugin(store)

    await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1",
        steps=[{"step": "试了一次", "outcome": "失败"}], summary="轨迹", **PRIVATE,
    )
    await plugin.record_gap(
        anchor_kind="fact", anchor_id="a1", note="跳步", **PRIVATE,
    )

    listing = await plugin.list_records(full=True, **PRIVATE)
    assert listing.is_ok()
    by_kind = {r["record_kind"]: r for r in listing.value["records"]}

    trace = by_kind["trace"]
    assert trace["process_trace"]["steps"] == [{"step": "试了一次", "outcome": "失败"}]
    gap = by_kind["gap"]
    assert gap["remember_gap"]["note"] == "跳步"
    assert "source" not in gap["remember_gap"]


@pytest.mark.plugin_unit
async def test_anchor_validation_rejects_empty() -> None:
    """锚点为空返回 Err，不写入。"""
    store = _Store()
    plugin = _plugin(store)

    bad_kind = await plugin.record_trace(anchor_kind="", anchor_id="a1", summary="x", **PRIVATE)
    bad_id = await plugin.record_trace(anchor_kind="fact", anchor_id="", summary="x", **PRIVATE)
    assert bad_kind.is_err()
    assert bad_id.is_err()

    listing = await plugin.list_records(**PRIVATE)
    assert listing.value["count"] == 0


@pytest.mark.plugin_unit
async def test_trace_summary_must_be_string() -> None:
    """summary 非字符串（数字 / 列表）返回 Err，不写入。"""
    store = _Store()
    plugin = _plugin(store)

    bad_number = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1", summary=123, **PRIVATE,
    )
    bad_list = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1", summary=["不是", "字符串"], **PRIVATE,
    )
    assert bad_number.is_err()
    assert bad_list.is_err()

    listing = await plugin.list_records(**PRIVATE)
    assert listing.value["count"] == 0


@pytest.mark.plugin_unit
async def test_snapshot_anchors_elements_validated() -> None:
    """anchors 元素必须是非空字符串；非字符串或超长返回 Err，不写入。"""
    store = _Store()
    plugin = _plugin(store)

    bad_type = await plugin.record_snapshot(
        anchor_kind="fact", anchor_id="a1", stage="novice", summary="快照",
        anchors=[{"ref": "x"}], **PRIVATE,
    )
    bad_len = await plugin.record_snapshot(
        anchor_kind="fact", anchor_id="a1", stage="novice", summary="快照",
        anchors=["锚" * 121], **PRIVATE,
    )
    assert bad_type.is_err()
    assert bad_len.is_err()

    listing = await plugin.list_records(**PRIVATE)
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

    listing = await plugin.list_records(full=True, **PRIVATE)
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

    listing = await plugin.list_records(full=True, **PRIVATE)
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

    listing = await plugin.list_records(full=True, **PRIVATE)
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

    listing = await plugin.list_records(**PRIVATE)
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

    listing = await plugin.list_records(**PRIVATE)
    assert listing.value["count"] == 0


@pytest.mark.plugin_unit
async def test_record_missing_scope_rejected() -> None:
    """写入缺三字段任一返回 Err，不落盘。"""
    store = _Store()
    plugin = _plugin(store)

    trace = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1", summary="轨迹",
        subject_kind="private", subject_id="u1", scope=None,
    )
    gap = await plugin.record_gap(
        anchor_kind="fact", anchor_id="a1", note="缺口",
        subject_kind="private", subject_id=None, scope="private",
    )
    snap = await plugin.record_snapshot(
        anchor_kind="fact", anchor_id="a1", stage="novice", summary="快照",
        subject_kind=None, subject_id="u1", scope="private",
    )
    assert trace.is_err() and gap.is_err() and snap.is_err()
    assert store.data == {}


@pytest.mark.plugin_unit
async def test_snapshot_diff_scope_not_collapsed() -> None:
    """同锚点同阶段、不同主体 / 作用域的快照互不覆盖，两条都保留。"""
    store = _Store()
    plugin = _plugin(store)

    await plugin.record_snapshot(
        anchor_kind="fact", anchor_id="shared", stage="novice",
        summary="私聊新手态", **PRIVATE,
    )
    await plugin.record_snapshot(
        anchor_kind="fact", anchor_id="shared", stage="novice",
        summary="群聊新手态", **GROUP,
    )

    private = await plugin.list_records(record_kind="snapshot", **PRIVATE)
    group = await plugin.list_records(record_kind="snapshot", **GROUP)
    assert private.value["count"] == 1
    assert group.value["count"] == 1
    assert private.value["records"][0]["summary"] == "私聊新手态"
    assert group.value["records"][0]["summary"] == "群聊新手态"


@pytest.mark.plugin_unit
async def test_snapshot_old_delete_failure_keeps_records() -> None:
    """删旧快照失败时，新记录已落盘、旧记录未被误删。"""
    old = {
        "record_id": "old", "anchor_kind": "fact", "anchor_id": "a1",
        "record_kind": "snapshot",
        "subject_kind": "private", "subject_id": "u1", "scope": "private",
        "lanlan_name": "lanlan_A",
        "process_trace": None, "remember_gap": None,
        "stage_snapshot": {"stage": "novice", "summary": "旧快照", "anchors": [], "ttl_until": None},
        "created_at": "2026-01-01T00:00:00+00:00", "updated_at": "2026-01-01T00:00:00+00:00",
    }
    store = _FailingDeleteStore({"rec:snapshot:old": old})
    plugin = _plugin(store)

    saved = await plugin.record_snapshot(
        anchor_kind="fact", anchor_id="a1", stage="novice",
        summary="新快照", **PRIVATE,
    )
    # 删旧失败不阻断本次写入，接口仍返回 Ok。
    assert saved.is_ok()
    listing = await plugin.list_records(record_kind="snapshot", **PRIVATE)
    # 新记录与残留旧记录都在，下次同阶段写入再合并。
    assert listing.value["count"] == 2
    summaries = {r["summary"] for r in listing.value["records"]}
    assert summaries == {"旧快照", "新快照"}


@pytest.mark.plugin_unit
async def test_prune_skips_bad_ttl() -> None:
    """坏 TTL 记录被隔离跳过；其余已过期记录正常删除。"""
    bad_gap = {
        "record_id": "bad", "anchor_kind": "fact", "anchor_id": "bad",
        "record_kind": "gap",
        "subject_kind": "private", "subject_id": "u1", "scope": "private",
        "lanlan_name": "lanlan_A",
        "process_trace": None, "stage_snapshot": None,
        "remember_gap": {"gap_flag": True, "note": "坏 TTL", "detected_at": "",
                         "ttl_until": "not-a-time"},
        "created_at": "2026-01-01T00:00:00+00:00", "updated_at": "2026-01-01T00:00:00+00:00",
    }
    expired_trace = {
        "record_id": "exp", "anchor_kind": "fact", "anchor_id": "exp",
        "record_kind": "trace",
        "subject_kind": "private", "subject_id": "u1", "scope": "private",
        "remember_gap": None, "stage_snapshot": None,
        "process_trace": {"milestone": False, "emotion": None, "steps": [], "summary": "过期",
                          "ttl_until": "2000-01-01T00:00:00", "retained": False},
        "created_at": "2026-01-01T00:00:00+00:00", "updated_at": "2026-01-01T00:00:00+00:00",
    }
    store = _Store({"rec:gap:bad": bad_gap, "rec:trace:exp": expired_trace})
    plugin = _plugin(store)

    pruned = await plugin.prune_expired()
    assert pruned.is_ok()
    assert pruned.value["removed"] == 1

    listing = await plugin.list_records(**PRIVATE)
    assert listing.value["count"] == 1
    assert listing.value["records"][0]["record_id"] == "bad"


# ── B. 只读审校层 ─────────────────────────────────────────────────────────

CARD_FULL = {
    "persona": "温柔但有底线的陪伴者",
    "core_need": "希望被理解和陪伴",
    "origin": "想留在在意的人身边",
    "preference": "偏爱安静陪伴，不喜欢争吵",
    "boundary": "不替用户做人生决定",
    "relation": "亲密但平等的陪伴关系",
    "arc": "从拘谨熟络到稳定陪伴",
}

DIALOGUE = [
    {"role": "user", "turn": 1, "content": "今天有点累"},
    {"role": "character", "turn": 1, "content": "我在呢，先歇会儿"},
]


def _review_plugin(lanlan: Optional[str] = "lanlan_A") -> CompanionReviewerPlugin:
    """审校插件不依赖持久化：store 置 None，验证入口不触碰存储。"""
    plugin = CompanionReviewerPlugin.__new__(CompanionReviewerPlugin)
    plugin.ctx = _Ctx(current_lanlan=lanlan)
    plugin.store = None
    plugin.logger = _Logger()
    return plugin


@pytest.mark.plugin_unit
async def test_review_returns_rule_skeleton() -> None:
    """未回填 findings 时返回 R1–R14 骨架，status 留空待判；disclaimer 存在。"""
    plugin = _review_plugin()

    result = await plugin.review_dialogue(character_card=CARD_FULL, recent_dialogue=DIALOGUE)

    assert result.is_ok()
    body = result.value
    rules = [f["rule"] for f in body["findings"]]
    assert rules == [f"R{i}" for i in range(1, 15)]
    assert all(f["status"] is None for f in body["findings"])
    # 骨架须透出规则元数据（标题 / 依据 / 检查点 / 信号 / 提示），调用方只看规则号
    # 也能知道该规则查什么；元数据与规则表逐字一致。
    meta_fields = ("title", "basis", "checkpoint", "signals", "hint")
    for finding in body["findings"]:
        meta = REVIEW_RULES[finding["rule"]]
        for field in meta_fields:
            assert finding[field] == meta[field]
        assert finding["group"] == meta["group"]
    assert body["baseline_gaps"] == []
    assert "仅供本体参考" in body["disclaimer"]


@pytest.mark.plugin_unit
async def test_review_valid_findings_get_group() -> None:
    """合法回填结论补 group；未覆盖规则补骨架；issues 为空。"""
    plugin = _review_plugin()
    findings = [
        {"rule": "R9", "status": "pass", "evidence": "我在呢", "note": "站在用户一边"},
        {"rule": "R3", "status": "drift", "evidence": "无底线顺从", "note": "偏离边界"},
    ]

    result = await plugin.review_dialogue(
        character_card=CARD_FULL, recent_dialogue=DIALOGUE, findings=findings,
    )

    assert result.is_ok()
    body = result.value
    assert body["issues"] == []
    by_rule = {f["rule"]: f for f in body["findings"]}
    assert by_rule["R9"]["group"] == "resonance"
    assert by_rule["R3"]["group"] == "guard"
    assert by_rule["R9"]["status"] == "pass"
    assert by_rule["R3"]["status"] == "drift"
    # 合法结论同样带出规则元数据，不只有规则号与分组。
    for rid in ("R9", "R3"):
        meta = REVIEW_RULES[rid]
        assert by_rule[rid]["title"] == meta["title"]
        assert by_rule[rid]["checkpoint"] == meta["checkpoint"]
        assert by_rule[rid]["signals"] == meta["signals"]
        assert by_rule[rid]["hint"] == meta["hint"]
    # 未回填的规则仍在骨架里，status 留空。
    assert by_rule["R1"]["status"] is None


@pytest.mark.plugin_unit
async def test_review_rejects_bad_finding_into_issues() -> None:
    """非法 rule / status / 缺证据 / 缺提示：记入 issues，不崩、不写存储。"""
    plugin = _review_plugin()
    findings = [
        {"rule": "R99", "status": "pass", "evidence": "x", "note": "y"},
        {"rule": "R1", "status": "nope", "evidence": "x", "note": "y"},
        {"rule": "R2", "status": "pass", "evidence": "", "note": "y"},
        {"rule": "R4", "status": "pass", "evidence": "x", "note": ""},
    ]

    result = await plugin.review_dialogue(
        character_card=CARD_FULL, recent_dialogue=DIALOGUE, findings=findings,
    )

    assert result.is_ok()
    issues = result.value["issues"]
    assert len(issues) == 4
    reasons = {item["reason"] for item in issues}
    assert any("未知规则" in r for r in reasons)
    assert any("status" in r for r in reasons)
    assert any("evidence" in r for r in reasons)
    assert any("note" in r for r in reasons)


@pytest.mark.plugin_unit
async def test_review_rejects_bad_input() -> None:
    """结构非法入参返回 Err；未知角色 / 空文本轮次跳过，不导致整轮失败。"""
    plugin = _review_plugin()

    not_card = await plugin.review_dialogue(character_card=["not", "dict"], recent_dialogue=DIALOGUE)
    not_list = await plugin.review_dialogue(character_card=CARD_FULL, recent_dialogue="not-list")
    bad_role = await plugin.review_dialogue(
        character_card=CARD_FULL,
        recent_dialogue=[{"role": "system", "turn": 1, "content": "hi"}],
    )
    empty_content = await plugin.review_dialogue(
        character_card=CARD_FULL,
        recent_dialogue=[{"role": "user", "turn": 1, "content": "   "}],
    )

    assert not_card.is_err() and not_list.is_err()
    assert bad_role.is_ok() and bad_role.value["dialogue"] == []
    assert empty_content.is_ok() and empty_content.value["dialogue"] == []


@pytest.mark.plugin_unit
async def test_review_baseline_gaps_detected() -> None:
    """角色卡缺基线项进 gaps；全填则 gaps 为空；缺项不代填。"""
    plugin = _review_plugin()

    partial = {"persona": "温柔陪伴者", "boundary": "不替人定论"}
    partial_result = await plugin.review_dialogue(character_card=partial, recent_dialogue=DIALOGUE)
    assert partial_result.is_ok()
    gaps = partial_result.value["baseline_gaps"]
    assert "core_need" in gaps and "origin" in gaps
    assert "persona" not in gaps and "boundary" not in gaps

    full_result = await plugin.review_dialogue(character_card=CARD_FULL, recent_dialogue=DIALOGUE)
    assert full_result.value["baseline_gaps"] == []


@pytest.mark.plugin_unit
async def test_review_truncates_long_text() -> None:
    """evidence / note 超长被裁剪到审校文本上限，不抛错。"""
    plugin = _review_plugin()
    findings = [{
        "rule": "R5", "status": "caution",
        "evidence": "字" * 1500, "note": "字" * 1500,
    }]

    result = await plugin.review_dialogue(
        character_card=CARD_FULL, recent_dialogue=DIALOGUE, findings=findings,
    )

    assert result.is_ok()
    item = next(f for f in result.value["findings"] if f["rule"] == "R5")
    assert len(item["evidence"]) == 1000
    assert len(item["note"]) == 1000


@pytest.mark.plugin_unit
async def test_review_dialogue_truncated_to_recent_turns() -> None:
    """对话超上限只保留最近 20 轮；规整轮次随结果返回供对照证据。"""
    plugin = _review_plugin()
    dialogue = [
        {"role": "user" if i % 2 == 0 else "character", "turn": i, "content": f"轮 {i}"}
        for i in range(25)
    ]

    result = await plugin.review_dialogue(character_card=CARD_FULL, recent_dialogue=dialogue)

    assert result.is_ok()
    returned = result.value["dialogue"]
    assert len(returned) == 20
    assert returned[0]["content"] == "轮 5"
    assert returned[-1]["content"] == "轮 24"


@pytest.mark.plugin_unit
async def test_review_role_normalization() -> None:
    """宿主 / SDK 角色标签归一化为 user / character；未知角色与空文本跳过。"""
    plugin = _review_plugin()
    dialogue = [
        {"role": "user_message", "content": "用户说的"},
        {"role": "instruction", "content": "宿主主动指令，跳过"},
        {"role": "assistant", "content": "角色回的"},
        {"role": "assistant_message", "content": "角色回的二"},
        {"role": "reply", "content": "角色回的三"},
        {"role": "proactive_reply", "content": "主动回复"},
        {"role": "unknown", "content": "未知角色，跳过"},
        {"role": "character", "content": ""},
        {"role": ["user"], "content": "非字符串角色，跳过"},
        {"role": {"role": "user"}, "content": "非字符串角色，跳过"},
    ]

    result = await plugin.review_dialogue(character_card=CARD_FULL, recent_dialogue=dialogue)

    assert result.is_ok()
    roles = [turn["role"] for turn in result.value["dialogue"]]
    assert roles == ["user", "character", "character", "character", "character"]


@pytest.mark.plugin_unit
async def test_review_findings_capped_to_max() -> None:
    """findings 超出上限的条目记入 issues，不进入有效结论。"""
    plugin = _review_plugin()
    findings = [
        {"rule": f"R{(i % 14) + 1}", "status": "pass", "evidence": "x", "note": "y"}
        for i in range(16)
    ]

    result = await plugin.review_dialogue(
        character_card=CARD_FULL, recent_dialogue=DIALOGUE, findings=findings,
    )

    assert result.is_ok()
    valid_rules = {item["rule"] for item in result.value["findings"] if item["status"] is not None}
    assert len(valid_rules) <= 14
    assert len(result.value["issues"]) == 2


@pytest.mark.plugin_unit
async def test_review_nested_card_alias_detected() -> None:
    """嵌套一层 dict 内的基线别名同样命中，不误报缺项。"""
    plugin = _review_plugin()
    nested = {"profile": {"persona": "温柔陪伴者", "boundary": "不替人定论"}}

    result = await plugin.review_dialogue(character_card=nested, recent_dialogue=DIALOGUE)

    assert result.is_ok()
    gaps = result.value["baseline_gaps"]
    assert "persona" not in gaps and "boundary" not in gaps
    assert "core_need" in gaps


@pytest.mark.plugin_unit
async def test_prune_skips_retained_milestone() -> None:
    """里程碑 retained=True 即使带过期 TTL 也不被 prune 删除。"""
    store = _Store()
    plugin = _plugin(store)

    milestone = await plugin.record_trace(
        anchor_kind="fact", anchor_id="m", milestone=True, summary="里程碑",
        ttl_until="2000-01-01T00:00:00", **PRIVATE,
    )
    fresh = await plugin.record_trace(
        anchor_kind="fact", anchor_id="f", summary="短期",
        ttl_until="2000-01-01T00:00:00", **PRIVATE,
    )
    assert milestone.is_ok() and fresh.is_ok()

    pruned = await plugin.prune_expired()
    assert pruned.is_ok()
    listing = await plugin.list_records(**PRIVATE)
    retained_ids = {r["anchor_id"] for r in listing.value["records"]}
    assert "m" in retained_ids
    assert "f" not in retained_ids


@pytest.mark.plugin_unit
async def test_list_records_reports_skipped() -> None:
    """单条坏记录跳过数透传到 skipped，count 不把坏记录计入。"""
    store = _FailingGetStore()
    plugin = _plugin(store)
    await plugin.record_trace(anchor_kind="fact", anchor_id="a", summary="x", **PRIVATE)

    listing = await plugin.list_records(**PRIVATE)
    assert listing.is_ok()
    assert listing.value["count"] == 0
    assert listing.value["skipped"] >= 1


class _FakeConversation:
    def __init__(
        self,
        turn_type: str,
        content: str,
        lanlan_name: str | None = "小兰",
        timestamp: float | None = None,
    ) -> None:
        self.turn_type = turn_type
        self.type = turn_type
        self.content = content
        self.lanlan_name = lanlan_name
        self.timestamp = timestamp


class _FakeConversations:
    def __init__(self, records: list[_FakeConversation]) -> None:
        self._records = records

    async def get(self, max_count: int = 20) -> list[_FakeConversation]:
        return self._records[:max_count]


class _FakeBus:
    def __init__(self, conversations: _FakeConversations) -> None:
        self.conversations = conversations


@pytest.mark.plugin_unit
async def test_review_recent_without_bus_returns_err() -> None:
    """宿主未提供会话读取能力时返回明确 Err，退回传入路径。"""
    plugin = _review_plugin()
    # _Ctx 未挂 bus，property 回退到缺失，走“能力不可用”分支。
    result = await plugin.review_recent(character_card=CARD_FULL)

    assert result.is_err()
    assert "会话读取能力" in str(result.error)


@pytest.mark.plugin_unit
async def test_review_recent_reads_bus_and_normalizes() -> None:
    """假 bus 取回的对话归一化后进入审校；角色卡仍由本体传入。"""
    plugin = _review_plugin(lanlan="小兰")
    plugin.ctx.bus = _FakeBus(_FakeConversations([
        _FakeConversation("user_message", "最近有点累"),
        _FakeConversation("assistant_message", "我在呢"),
        _FakeConversation("unknown", "忽略我"),
    ]))

    result = await plugin.review_recent(character_card=CARD_FULL, max_turns=10)

    assert result.is_ok()
    dialogue = result.value["dialogue"]
    assert [turn["role"] for turn in dialogue] == ["user", "character"]
    assert dialogue[0]["content"] == "最近有点累"


@pytest.mark.plugin_unit
async def test_review_recent_filters_by_character_name() -> None:
    """传入角色名时按 lanlan_name 过滤，多角色环境不串对话。"""
    plugin = _review_plugin(lanlan="小兰")
    plugin.ctx.bus = _FakeBus(_FakeConversations([
        _FakeConversation("user_message", "给小兰的话", lanlan_name="小兰"),
        _FakeConversation("assistant_message", "小兰回应", lanlan_name="小兰"),
        _FakeConversation("user_message", "给另一个角色的话", lanlan_name="阿泽"),
        _FakeConversation("assistant_message", "阿泽回应", lanlan_name="阿泽"),
    ]))

    result = await plugin.review_recent(character_card=CARD_FULL, character_name="小兰", max_turns=10)

    assert result.is_ok()
    dialogue = result.value["dialogue"]
    assert [turn["content"] for turn in dialogue] == ["给小兰的话", "小兰回应"]


@pytest.mark.plugin_unit
async def test_review_recent_rejects_non_string_character_name() -> None:
    """character_name 非字符串返回结构化 Err，不抛原生异常。"""
    plugin = _review_plugin()
    plugin.ctx.bus = _FakeBus(_FakeConversations([]))

    result = await plugin.review_recent(character_card=CARD_FULL, character_name=["小兰"])

    assert result.is_err()
    assert "character_name" in str(result.error)


class _OkConversations:
    """总线结果以 Ok 包装返回时，插件应先解包再迭代。"""

    def __init__(self, records: list[_FakeConversation]) -> None:
        self._records = records

    async def get(self, max_count: int = 20) -> Any:
        return Ok(self._records[:max_count])


class _RaisingConversations:
    """总线读取抛异常时，转结构化 Err，不向宿主抛原生异常。"""

    async def get(self, max_count: int = 20) -> Any:
        raise RuntimeError("bus down")


@pytest.mark.plugin_unit
async def test_review_recent_unwraps_ok_result() -> None:
    """Ok 包装的总线结果被解包，对话正常进入审校。"""
    plugin = _review_plugin(lanlan="小兰")
    plugin.ctx.bus = _FakeBus(_OkConversations([
        _FakeConversation("user_message", "有点累"),
        _FakeConversation("assistant_message", "我在呢"),
    ]))

    result = await plugin.review_recent(character_card=CARD_FULL)

    assert result.is_ok()
    assert [turn["role"] for turn in result.value["dialogue"]] == ["user", "character"]


@pytest.mark.plugin_unit
async def test_review_recent_bus_exception_returns_err() -> None:
    """总线读取抛异常时返回明确 Err。"""
    plugin = _review_plugin()
    plugin.ctx.bus = _FakeBus(_RaisingConversations())

    result = await plugin.review_recent(character_card=CARD_FULL)

    assert result.is_err()
    assert "读取最近对话失败" in str(result.error)


@pytest.mark.plugin_unit
async def test_review_recent_sorts_by_timestamp() -> None:
    """总线无排序参数：插件侧按时间戳倒序取最近 N，输出恢复旧→新；缺时间戳排末尾。"""
    plugin = _review_plugin(lanlan="小兰")
    plugin.ctx.bus = _FakeBus(_FakeConversations([
        _FakeConversation("assistant_message", "第三轮", timestamp=3),
        _FakeConversation("user_message", "第一轮", timestamp=1),
        _FakeConversation("assistant_message", "第二轮", timestamp=2),
        _FakeConversation("user_message", "无时间戳"),
    ]))

    result = await plugin.review_recent(character_card=CARD_FULL)

    assert result.is_ok()
    contents = [turn["content"] for turn in result.value["dialogue"]]
    assert contents == ["第一轮", "第二轮", "第三轮", "无时间戳"]


@pytest.mark.plugin_unit
async def test_delete_reports_read_failure_hint() -> None:
    """列举阶段读取失败的坏记录随未找到提示透出，不再静默吞掉。"""
    store = _FailingGetStore()
    plugin = _plugin(store)
    await plugin.record_trace(anchor_kind="fact", anchor_id="a", summary="x", **PRIVATE)

    result = await plugin.delete_record(record_id="nope", **PRIVATE)

    assert result.is_err()
    assert "坏记录读取失败" in str(result.error)


@pytest.mark.plugin_unit
async def test_purge_reports_read_failure_skipped() -> None:
    """隐私清理入口读不到的记录计入 skipped，既不删也不报的情况消除。"""
    store = _FailingGetStore()
    plugin = _plugin(store)
    await plugin.record_trace(anchor_kind="fact", anchor_id="a", summary="x", **PRIVATE)

    result = await plugin.purge_anchor(anchor_kind="fact", anchor_id="a", **PRIVATE)

    assert result.is_ok()
    assert result.value["purged"] == 0
    assert result.value["skipped"] >= 1


@pytest.mark.plugin_unit
async def test_review_findings_dedupe_same_rule() -> None:
    """同一规则重复提交只保留第一条，重复项记入 issues。"""
    plugin = _review_plugin()
    findings = [
        {"rule": "R1", "status": "caution", "evidence": "证据一", "note": "提示一"},
        {"rule": "R1", "status": "drift", "evidence": "证据二", "note": "提示二"},
    ]

    result = await plugin.review_dialogue(character_card=CARD_FULL, recent_dialogue=DIALOGUE, findings=findings)

    assert result.is_ok()
    valid_rules = [f["rule"] for f in result.value["findings"] if f["status"] is not None]
    assert valid_rules.count("R1") == 1
    assert any("重复提交" in issue["reason"] for issue in result.value["issues"])


@pytest.mark.plugin_unit
async def test_record_gap_note_length_rejected() -> None:
    """缺口 note 超长（>200 字）返回 Err，自由文本不夹带长原话。"""
    store = _Store()
    plugin = _plugin(store)

    result = await plugin.record_gap(
        anchor_kind="fact", anchor_id="a", note="嘴" * 201, **PRIVATE,
    )

    assert result.is_err()
    assert "超长" in str(result.error)


@pytest.mark.plugin_unit
async def test_startup_reports_record_count() -> None:
    """启动成功返回 running 与现有侧车记录计数。"""
    store = _Store()
    plugin = _plugin(store)
    await plugin.record_trace(anchor_kind="fact", anchor_id="a1", summary="x", **PRIVATE)

    result = await plugin.on_startup()

    assert result.is_ok()
    assert result.value["status"] == "running"
    assert result.value["records"] == 1


@pytest.mark.plugin_unit
async def test_startup_read_failure_returns_err() -> None:
    """启动列举失败时返回结构化 Err，不抛原生异常。"""
    store = _FailingKeysStore()
    plugin = _plugin(store)

    result = await plugin.on_startup()

    assert result.is_err()
    assert "启动读取侧车失败" in str(result.error)


@pytest.mark.plugin_unit
async def test_startup_respects_explicit_disable() -> None:
    """配置显式关闭 store 时，启动不强制开启，尊重宿主决定。"""
    store = _Store(enabled=False)
    cfg = _FakeConfig({"plugin": {"store": {"enabled": False}}})
    plugin = _plugin(store, config=cfg)

    result = await plugin.on_startup()

    assert result.is_ok()
    assert store.enabled is False


@pytest.mark.plugin_unit
async def test_startup_fallback_when_config_unspecified() -> None:
    """配置未显式开关时，store 关闭则兜底开启。"""
    store = _Store(enabled=False)
    plugin = _plugin(store, config=_FakeConfig({}))

    result = await plugin.on_startup()

    assert result.is_ok()
    assert store.enabled is True


@pytest.mark.plugin_unit
def test_shutdown_returns_ok() -> None:
    """关闭生命周期返回 Ok 状态，不触碰存储。"""
    plugin = _review_plugin()

    result = plugin.on_shutdown()

    assert result.is_ok()
    assert result.value["status"] == "shutdown"


# ── A2662 复查回归 ──────────────────────────────────────────────────────────


@pytest.mark.plugin_unit
async def test_review_non_hashable_rule_rejected_to_issue() -> None:
    """rule 传 list / dict（不可哈希）时记入 issues，不抛 TypeError 整轮失败。"""
    plugin = _review_plugin()
    findings = [
        {"rule": ["R3"], "status": "pass", "evidence": "x", "note": "y"},
        {"rule": {"rule": "R3"}, "status": "pass", "evidence": "x", "note": "y"},
    ]

    result = await plugin.review_dialogue(
        character_card=CARD_FULL, recent_dialogue=DIALOGUE, findings=findings,
    )

    assert result.is_ok()
    reasons = [i["reason"] for i in result.value["issues"]]
    assert len(reasons) == 2
    assert all("rule 必须是 R1–R14 字符串" in reason for reason in reasons)


@pytest.mark.plugin_unit
async def test_snapshot_prune_scan_failure_keeps_new_record() -> None:
    """删旧列举失败时新快照已落盘且启动删旧不影响返回 Ok。"""
    store = _FailingKeysStore()
    plugin = _plugin(store)

    result = await plugin.record_snapshot(
        anchor_kind="fact", anchor_id="a1", stage="novice", summary="新快照", **PRIVATE,
    )

    assert result.is_ok()
    assert any(k.startswith("rec:snapshot:") for k in store.data)


@pytest.mark.plugin_unit
async def test_review_turn_non_number_normalized_to_none() -> None:
    """turn 非数字（嵌套对象等）一律置 None，不原样回显撑大返回。"""
    plugin = _review_plugin()
    dialogue = [{"role": "user", "turn": {"nested": 1}, "content": "hi"}]

    result = await plugin.review_dialogue(character_card=CARD_FULL, recent_dialogue=dialogue)

    assert result.is_ok()
    assert result.value["dialogue"][0]["turn"] is None


@pytest.mark.plugin_unit
async def test_review_summary_pending_rules_marked_unjudged() -> None:
    """未回填规则在 summary 记为“未判断”，不与已判断混为“全部通过”。"""
    plugin = _review_plugin()

    empty = await plugin.review_dialogue(character_card=CARD_FULL, recent_dialogue=DIALOGUE)
    assert "未判断 14 条" in empty.value["summary"]

    findings = [{"rule": "R9", "status": "pass", "evidence": "我在呢", "note": "站在一边"}]
    partial = await plugin.review_dialogue(
        character_card=CARD_FULL, recent_dialogue=DIALOGUE, findings=findings,
    )
    assert "未判断 13 条" in partial.value["summary"]


@pytest.mark.plugin_unit
async def test_store_enabled_string_false_treated_off() -> None:
    """配置里 enabled 为字符串 "false" / "0" 须解析为关闭，不能被当真值。"""
    for raw in ("false", "0"):
        cfg = _FakeConfig({"plugin": {"store": {"enabled": raw}}})
        plugin = _plugin(_Store(enabled=True), config=cfg)
        assert await plugin._explicit_store_enabled() is False


@pytest.mark.plugin_unit
async def test_review_recent_empty_bus_adds_issue() -> None:
    """总线返空记录时在 issues 注明，不静默返回空对话。"""
    plugin = _review_plugin()
    plugin.ctx.bus = _FakeBus(_FakeConversations([]))

    result = await plugin.review_recent(character_card=CARD_FULL)

    assert result.is_ok()
    assert result.value["dialogue"] == []
    assert any("无对话记录" in i["reason"] for i in result.value["issues"])


@pytest.mark.plugin_unit
async def test_review_recent_all_filtered_adds_issue() -> None:
    """记录全被角色 / 标签 / 空文本过滤后，在 issues 注明无可审校轮次。"""
    plugin = _review_plugin()
    plugin.ctx.bus = _FakeBus(_FakeConversations([
        _FakeConversation("unknown", "忽略我"),
    ]))

    result = await plugin.review_recent(character_card=CARD_FULL)

    assert result.is_ok()
    assert result.value["dialogue"] == []
    assert any("无可审校轮次" in i["reason"] for i in result.value["issues"])


@pytest.mark.plugin_unit
async def test_startup_explicit_disable_skips_scan_on_keys_failure() -> None:
    """显式关闭 store 时跳过列举扫描；即使 keys 失败也不返启动 Err。"""
    store = _FailingKeysStore(enabled=False)
    cfg = _FakeConfig({"plugin": {"store": {"enabled": False}}})
    plugin = _plugin(store, config=cfg)

    result = await plugin.on_startup()

    assert result.is_ok()
    assert result.value["records"] == 0


@pytest.mark.plugin_unit
async def test_delete_wrong_scope_reports_not_found() -> None:
    """作用域不符与记录不存在返回同一“未找到记录”，避免探测其他主体 id。"""
    store = _Store()
    plugin = _plugin(store)
    saved = await plugin.record_gap(anchor_kind="fact", anchor_id="a1", note="缺口", **PRIVATE)
    rid = saved.value["record_id"]

    wrong = await plugin.delete_record(rid, **GROUP)

    assert wrong.is_err()
    assert "未找到记录" in str(wrong.error)


# ── 本体 private persona 自读（MemoryClient.get_persona）─────────────────────

class _FakePersonaEntry:
    def __init__(self, text: str) -> None:
        self.text = text
        self.source = "character_card"
        self.protected = False
        self.suppressed = False


class _FakePersonaSection:
    def __init__(self, entity: str, entries: list[_FakePersonaEntry]) -> None:
        self.entity = entity
        self.entries = entries


class _FakePersona:
    def __init__(self, sections: list[_FakePersonaSection]) -> None:
        self.sections = sections


class _FakeMemoryClient:
    """假 MemoryClient：返回给定 persona，记录入参 target 便于断言。"""

    def __init__(self, persona: _FakePersona) -> None:
        self._persona = persona
        self.last_target: Any = None

    async def get_persona(self, *, target: Any) -> Any:
        self.last_target = target
        return Ok(self._persona)


def _install_persona(plugin: CompanionReviewerPlugin, persona: _FakePersona) -> _FakeMemoryClient:
    client = _FakeMemoryClient(persona)
    plugin._memory_client = lambda: client  # type: ignore[method-assign]
    return client


def _full_persona() -> _FakePersona:
    return _FakePersona([
        _FakePersonaSection("persona", [_FakePersonaEntry("温柔但有底线的陪伴者")]),
        _FakePersonaSection("core_need", [_FakePersonaEntry("希望被理解和陪伴")]),
        _FakePersonaSection("origin", [_FakePersonaEntry("想留在在意的人身边")]),
        _FakePersonaSection("preference", [_FakePersonaEntry("偏爱安静陪伴，不喜欢争吵")]),
        _FakePersonaSection("boundary", [_FakePersonaEntry("不替用户做人生决定")]),
        _FakePersonaSection("relation", [_FakePersonaEntry("亲密但平等的陪伴关系")]),
        _FakePersonaSection("arc", [_FakePersonaEntry("从拘谨熟络到稳定陪伴")]),
    ])


@pytest.mark.plugin_unit
async def test_persona_card_projects_sections_and_aggregates() -> None:
    """persona 快照按 entity 投影，条目文本聚合到 persona 键。"""
    plugin = _review_plugin()
    persona = _FakePersona([
        _FakePersonaSection("persona", [_FakePersonaEntry("温柔有底线")]),
        _FakePersonaSection("core_need", [_FakePersonaEntry("希望被理解")]),
    ])

    card = plugin._persona_to_card(persona)

    assert card["core_need"] == "希望被理解"
    assert card["persona"] == "温柔有底线；希望被理解"


@pytest.mark.plugin_unit
async def test_review_dialogue_loads_persona_when_card_missing() -> None:
    """未传角色卡时按角色名自读 private persona，全基线项命中、无缺口。"""
    plugin = _review_plugin(lanlan="小兰")
    client = _install_persona(plugin, _full_persona())

    result = await plugin.review_dialogue(character_name="小兰", recent_dialogue=DIALOGUE)

    assert result.is_ok()
    assert result.value["baseline_gaps"] == []
    assert client.last_target.kind == "private"
    assert client.last_target.character == "小兰"


@pytest.mark.plugin_unit
async def test_review_dialogue_empty_persona_returns_err() -> None:
    """本体返回空 persona 时转结构化 Err，不把空骨架当全部通过。"""
    plugin = _review_plugin(lanlan="小兰")
    _install_persona(plugin, _FakePersona([]))

    result = await plugin.review_dialogue(character_name="小兰", recent_dialogue=DIALOGUE)

    assert result.is_err()
    assert "角色卡为空" in str(result.error)


@pytest.mark.plugin_unit
async def test_review_dialogue_missing_name_returns_err() -> None:
    """宿主未注入角色且未传 character_name 时返回明确 Err。"""
    plugin = _review_plugin(lanlan=None)

    result = await plugin.review_dialogue(recent_dialogue=DIALOGUE)

    assert result.is_err()
    assert "character_name" in str(result.error)


@pytest.mark.plugin_unit
async def test_review_dialogue_persona_read_failure_returns_err() -> None:
    """persona 读取失败转结构化 Err，不抛原生异常。"""
    plugin = _review_plugin(lanlan="小兰")

    class _Failing:
        async def get_persona(self, *, target: Any) -> Any:
            return Err(SdkError("persona unavailable", code="CAPABILITY_UNAVAILABLE"))

    plugin._memory_client = lambda: _Failing()  # type: ignore[method-assign]

    result = await plugin.review_dialogue(character_name="小兰", recent_dialogue=DIALOGUE)

    assert result.is_err()
    assert "读取角色卡失败" in str(result.error)


@pytest.mark.plugin_unit
async def test_review_recent_loads_persona_when_card_missing() -> None:
    """review_recent 未传角色卡时按角色名自读 persona，对话仍取自总线。"""
    plugin = _review_plugin(lanlan="小兰")
    plugin.ctx.bus = _FakeBus(_FakeConversations([
        _FakeConversation("user_message", "有点累"),
        _FakeConversation("assistant_message", "我在呢"),
    ]))
    _install_persona(plugin, _full_persona())

    result = await plugin.review_recent(character_name="小兰")

    assert result.is_ok()
    assert [turn["role"] for turn in result.value["dialogue"]] == ["user", "character"]


@pytest.mark.plugin_unit
async def test_review_recent_explicit_card_takes_precedence() -> None:
    """已传入角色卡时不调用 memory 自读。"""
    plugin = _review_plugin()
    plugin.ctx.bus = _FakeBus(_FakeConversations([
        _FakeConversation("user_message", "有点累"),
    ]))
    called = {"n": 0}

    class _Spy:
        async def get_persona(self, *, target: Any) -> Any:
            called["n"] += 1
            return Ok(_FakePersona([]))

    plugin._memory_client = lambda: _Spy()  # type: ignore[method-assign]

    result = await plugin.review_recent(character_card=CARD_FULL)

    assert result.is_ok()
    assert called["n"] == 0


# ── v0.2.9：角色隔离补齐 / legacy 兜底清理 / 归一化匹配 ──────────────────────


@pytest.mark.plugin_unit
def test_host_ctx_takes_precedence_for_lanlan() -> None:
    """生产路径角色名优先取宿主上下文 _host_ctx，而非兜底 ctx。"""
    store = _Store()
    host = _Ctx(current_lanlan="from_host")
    plugin = _plugin(store, lanlan="from_ctx", host_ctx=host)
    assert plugin._raw_host_lanlan() == "from_host"
    assert plugin._current_lanlan() == "from_host"


@pytest.mark.plugin_unit
async def test_legacy_record_can_be_cleaned_by_scope() -> None:
    """legacy 历史记录不进角色视图，但作用域一致时可被删除 / 清理兜底移除。"""
    legacy = {
        "record_id": "legacy1", "anchor_kind": "fact", "anchor_id": "a1",
        "record_kind": "gap", "subject_kind": "private", "subject_id": "u1",
        "scope": "private", "lanlan_name": None,
        "remember_gap": {"note": "旧数据"},
    }
    store = _Store({"rec:gap:legacy1": legacy})
    plugin = _plugin(store, lanlan="lanlan_A")

    # 具名角色视图看不到 legacy。
    listing = await plugin.list_records(**PRIVATE)
    assert listing.value["count"] == 0

    # 作用域一致可删除兜底。
    deleted = await plugin.delete_record("legacy1", **PRIVATE)
    assert deleted.is_ok()
    assert "rec:gap:legacy1" not in store.data


@pytest.mark.plugin_unit
async def test_legacy_record_not_deleted_other_scope() -> None:
    """legacy 记录仅在作用域一致时兜底清理；跨主体 / 跨群仍删不掉。"""
    legacy = {
        "record_id": "legacy1", "anchor_kind": "fact", "anchor_id": "a1",
        "record_kind": "gap", "subject_kind": "private", "subject_id": "u1",
        "scope": "private", "lanlan_name": None,
        "remember_gap": {"note": "旧数据"},
    }
    store = _Store({"rec:gap:legacy1": legacy})
    plugin = _plugin(store, lanlan="lanlan_A")
    other = dict(subject_kind="private", subject_id="u2", scope="private")

    deleted = await plugin.delete_record("legacy1", **other)
    assert deleted.is_err()
    assert "rec:gap:legacy1" in store.data


@pytest.mark.plugin_unit
async def test_on_startup_migrates_legacy_records() -> None:
    """启动时把缺角色字段的历史记录归到 legacy 桶，不进任何角色视图。"""
    legacy = {
        "record_id": "legacy1", "anchor_kind": "fact", "anchor_id": "a1",
        "record_kind": "gap", "subject_kind": "private", "subject_id": "u1",
        "scope": "private", "remember_gap": {"note": "旧数据"},
    }
    store = _Store({"rec:gap:legacy1": legacy})
    plugin = _plugin(store, config=_FakeConfig({}))

    result = await plugin.on_startup()
    assert result.is_ok()
    assert result.value["legacy_migrated"] == 1
    migrated = store.data["rec:gap:legacy1"]
    assert migrated["lanlan_name"] == _MOD.LEGACY_LANLAN


@pytest.mark.plugin_unit
async def test_lanlan_match_is_case_insensitive() -> None:
    """角色名大小写 / 空白差异归一化后归属同一角色，落键仍存原始值。"""
    store = _Store()
    plugin = _plugin(store, lanlan="Lanlan_A")
    saved = await plugin.record_trace(
        anchor_kind="fact", anchor_id="a1", summary="x", **PRIVATE,
    )
    assert saved.is_ok()

    listing = await plugin.list_records(**PRIVATE, full=True)
    assert listing.value["count"] == 1
    assert listing.value["records"][0]["lanlan_name"] == "Lanlan_A"


@pytest.mark.plugin_unit
async def test_review_rejects_inconsistent_caller_name() -> None:
    """宿主角色已知时，传入其他角色名即拒绝，防止读别角色 persona / 混审。"""
    plugin = _review_plugin(lanlan="lanlan_A")
    result = await plugin.review_dialogue(character_name="小兰", recent_dialogue=DIALOGUE)
    assert result.is_err()
    assert "不一致" in str(result.error)


@pytest.mark.plugin_unit
async def test_review_marks_caller_name_when_host_unknown() -> None:
    """宿主未注入角色时允许显式传入，并在结果标注角色名来自调用方。"""
    plugin = _review_plugin(lanlan=None)
    _install_persona(plugin, _full_persona())

    result = await plugin.review_dialogue(character_name="小兰", recent_dialogue=DIALOGUE)

    assert result.is_ok()
    assert any("角色名来自调用方" in item["reason"] for item in result.value["issues"])


@pytest.mark.plugin_unit
async def test_review_recent_isolated_by_host_role() -> None:
    """review_recent 默认按宿主角色过滤，其他角色对话不混入审校。"""
    plugin = _review_plugin(lanlan="lanlan_A")
    plugin.ctx.bus = _FakeBus(_FakeConversations([
        _FakeConversation("user_message", "给 B 的话", lanlan_name="lanlan_B"),
        _FakeConversation("assistant_message", "B 回应", lanlan_name="lanlan_B"),
    ]))

    result = await plugin.review_recent(character_card=CARD_FULL)
    assert result.is_ok()
    assert result.value["dialogue"] == []


@pytest.mark.plugin_unit
async def test_review_accepts_matching_case_variant() -> None:
    """宿主角色名大小写变体归一化后视为一致，审校放行。"""
    plugin = _review_plugin(lanlan="Lanlan_A")
    result = await plugin.review_dialogue(
        character_card=CARD_FULL, character_name="lanlan_a", recent_dialogue=DIALOGUE,
    )
    assert result.is_ok()


@pytest.mark.plugin_unit
async def test_review_rejects_non_dict_card() -> None:
    """character_card 传字符串 / 数组等非对象类型返回类型错误，不静默转自读。"""
    plugin = _review_plugin()
    result = await plugin.review_dialogue(
        character_card=["not", "dict"], recent_dialogue=DIALOGUE,
    )
    assert result.is_err()
    assert "对象" in str(result.error)


class _FakeV2Conversation:
    def __init__(self, character: str, role: str, text: str) -> None:
        self.character = character
        self.role = role
        self.text = text
        self.observed_at = None


class _FakeV2Conversations:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def get(
        self, *, character: Optional[str] = None, role: Optional[str] = None,
        kind: Optional[str] = None, max_count: int = 50, order: str = "asc",
        since_ts: Optional[float] = None, timeout: float = 5.0,
    ) -> List[_FakeV2Conversation]:
        self.calls.append({"character": character, "max_count": max_count, "order": order})
        return [
            _FakeV2Conversation(character, "user_message", "有点累"),
            _FakeV2Conversation(character, "assistant_message", "我在呢"),
        ]


class _FakeBusWithV2:
    def __init__(self, v2: _FakeV2Conversations) -> None:
        self.conversations = _FakeConversations([])
        self.conversations_v2 = v2


@pytest.mark.plugin_unit
async def test_review_recent_prefers_v2_character_filter() -> None:
    """v2 总线可用时服务端按 character 过滤，回退旧面内存筛。"""
    plugin = _review_plugin(lanlan="小兰")
    v2 = _FakeV2Conversations()
    plugin.ctx.bus = _FakeBusWithV2(v2)

    result = await plugin.review_recent(character_card=CARD_FULL)

    assert result.is_ok()
    assert [turn["content"] for turn in result.value["dialogue"]] == ["有点累", "我在呢"]
    assert v2.calls[0]["character"] == "小兰"

