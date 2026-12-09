"""记忆护栏插件（Memory Guardrails）。

插件侧车（sidecar）记录层，承载三项本体未显式覆盖的增量：

- ``process_trace``：学习轨迹、卡点、试错与经验总结。
- ``gap``：复述缺口，标记未巩固、含糊或跳步的位置。
- ``stage_snapshot``：新手态 / 成熟态双快照，互不覆盖。

撞车边界（务必遵守）：

1. **不写本体条目**：本插件只读写自己的 PluginStore 侧车记录，不调用本体
   fact / reflection / persona 的写入口，也不向本体条目挂附加字段。本体条目
   的未知附加字段会被白名单静默丢弃，不会保留。
2. **不重造本体内核**：三态反馈、证据 / 置信打分、精炼合并、时间归档、作用域
   隔离、召回分桶、来源标记均由本体负责，本插件不重复实现。
3. **字段不撞名**：不新建 ``feedback_state`` / ``confidence`` / ``anchor_links``
   之类字段；与本体的关联只存本体条目 id，不复制条目正文。条目 id 的真实格式
   以本体代码为准，这里不写死前缀。
4. **只读参考**：需要参考本体记忆时只读取 ``bus.memory`` 快照；旧的高层
   MemoryClient / ``ctx.query_memory`` 已废弃，不要使用。
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from plugin.sdk.plugin import (
    NekoPluginBase,
    neko_plugin,
    plugin_entry,
    lifecycle,
    timer_interval,
    Ok,
    Err,
    SdkError,
)

_STORE_KEY = "sidecar_records"

# 条目类型为示例取值，真实可取值以本体存储结构为准，不在代码里写死。
ANCHOR_KINDS = ("fact", "reflection", "persona_entry")
STAGES = ("novice", "expert")
RECORD_KINDS = ("trace", "gap", "snapshot")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None


@neko_plugin
class MemoryGuardrailsPlugin(NekoPluginBase):
    """记忆护栏侧车记录插件。"""

    def __init__(self, ctx):
        super().__init__(ctx)
        self.logger = ctx.logger
        self._lock = threading.Lock()

    # ── 持久化（同步内部读写，线程锁保护；入口经线程池调用） ──

    def _load_unlocked(self) -> List[Dict[str, Any]]:
        if not self.store.enabled:
            return []
        try:
            data = self.store._read_value(_STORE_KEY, [])
        except Exception as exc:  # noqa: BLE001 - store 异常降级为空列表
            self.logger.warning("MemoryGuardrails store read failed: {}", exc)
            return []
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def _save_unlocked(self, records: List[Dict[str, Any]]) -> None:
        if not self.store.enabled:
            raise SdkError("PluginStore is disabled — cannot persist sidecar records")
        self.store._write_value(_STORE_KEY, records)

    async def _load_records(self) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(self._load_unlocked)

    async def _save_records(self, records: List[Dict[str, Any]]) -> None:
        await asyncio.to_thread(self._save_unlocked, records)

    # ── 校验 ──

    @staticmethod
    def _validate_anchor(anchor_kind: str, anchor_id: str) -> Optional[str]:
        if anchor_kind not in ANCHOR_KINDS:
            return f"anchor_kind 必须是 {ANCHOR_KINDS} 之一: {anchor_kind!r}"
        if not isinstance(anchor_id, str) or not anchor_id.strip():
            return "anchor_id 不能为空；关联只存本体条目 id"
        return None

    # ── 生命周期 ──

    @lifecycle(id="startup")
    async def on_startup(self, **_):
        records = await self._load_records()
        self.logger.info("MemoryGuardrails started, {} sidecar records", len(records))
        return Ok({"status": "running", "records": len(records)})

    @lifecycle(id="shutdown")
    def on_shutdown(self, **_):
        self.logger.info("MemoryGuardrails shutdown")
        return Ok({"status": "shutdown"})

    # ── 入口：登记学习轨迹 ──

    @plugin_entry(
        id="record_trace",
        name="登记学习轨迹",
        description=(
            "登记一条认知形成过程（卡点、尝试、教训、总结）。过程信息存于插件侧车，"
            "不写入本体记忆条目；只对里程碑或高情绪事件保留完整轨迹，其余仅留摘要。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "anchor_kind": {
                    "type": "string",
                    "enum": list(ANCHOR_KINDS),
                    "description": "关联的本体条目类型（示例取值，以本体为准）。",
                },
                "anchor_id": {"type": "string", "description": "关联的本体条目 id，格式以本体代码为准。"},
                "milestone": {"type": "boolean", "default": False, "description": "是否为里程碑事件。"},
                "emotion": {"type": ["string", "null"], "description": "当时主导情绪，无则 null。"},
                "steps": {
                    "type": "array",
                    "description": "过程步骤：{ step, blocker, attempt, outcome }。",
                    "items": {"type": "object"},
                },
                "summary": {"type": "string", "description": "压缩后的轨迹摘要。"},
                "ttl_until": {
                    "type": ["string", "null"],
                    "description": "轨迹保留截止时间（ISO 8601）；null 表示长期保留。",
                },
            },
            "required": ["anchor_kind", "anchor_id"],
        },
        llm_result_fields=["record_id", "kind"],
    )
    async def record_trace(
        self,
        anchor_kind: str,
        anchor_id: str,
        milestone: bool = False,
        emotion: Optional[str] = None,
        steps: Optional[List[Dict[str, Any]]] = None,
        summary: str = "",
        ttl_until: Optional[str] = None,
        **_,
    ):
        invalid = self._validate_anchor(anchor_kind, anchor_id)
        if invalid:
            return Err(SdkError(invalid))

        trace = {
            "milestone": bool(milestone),
            "emotion": emotion,
            "steps": steps or [],
            "summary": summary or "",
            "ttl_until": ttl_until,
            "retained": bool(milestone) or ttl_until is None,
        }
        record = {
            "record_id": uuid.uuid4().hex[:12],
            "anchor_kind": anchor_kind,
            "anchor_id": anchor_id,
            "kind": "trace",
            "process_trace": trace,
            "gap": None,
            "stage_snapshot": None,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        records = await self._load_records()
        records.append(record)
        await self._save_records(records)
        self.logger.info("Trace recorded: anchor={}/{}", anchor_kind, anchor_id)
        return Ok({"record_id": record["record_id"], "kind": "trace"})

    # ── 入口：登记复述缺口 ──

    @plugin_entry(
        id="record_gap",
        name="登记复述缺口",
        description=(
            "登记一条未巩固缺口（含糊、跳步、未表态）。缺口不固化为稳定画像；"
            "确认信号由本体反馈链路负责，本插件只做缺口标记。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "anchor_kind": {"type": "string", "enum": list(ANCHOR_KINDS)},
                "anchor_id": {"type": "string"},
                "gap_note": {"type": "string", "description": "缺口位置：哪一步含糊、跳步或未表态。"},
                "evidence": {"type": "string", "description": "触发判断的原话或上下文片段。"},
            },
            "required": ["anchor_kind", "anchor_id", "gap_note"],
        },
        llm_result_fields=["record_id", "kind"],
    )
    async def record_gap(
        self,
        anchor_kind: str,
        anchor_id: str,
        gap_note: str,
        evidence: str = "",
        **_,
    ):
        invalid = self._validate_anchor(anchor_kind, anchor_id)
        if invalid:
            return Err(SdkError(invalid))
        if not gap_note.strip():
            return Err(SdkError("gap_note 不能为空"))

        gap = {
            "gap_flag": True,
            "gap_note": gap_note.strip(),
            "evidence": evidence or "",
            "detected_at": _now_iso(),
        }
        record = {
            "record_id": uuid.uuid4().hex[:12],
            "anchor_kind": anchor_kind,
            "anchor_id": anchor_id,
            "kind": "gap",
            "process_trace": None,
            "gap": gap,
            "stage_snapshot": None,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        records = await self._load_records()
        records.append(record)
        await self._save_records(records)
        return Ok({"record_id": record["record_id"], "kind": "gap"})

    # ── 入口：登记阶段快照 ──

    @plugin_entry(
        id="record_snapshot",
        name="登记阶段快照",
        description=(
            "登记新手态或成熟态快照。早期态不被成熟态覆盖；共情、教学、新手引导场景"
            "可调取新手态快照。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "anchor_kind": {"type": "string", "enum": list(ANCHOR_KINDS)},
                "anchor_id": {"type": "string"},
                "stage": {"type": "string", "enum": list(STAGES), "description": "novice 或 expert。"},
                "summary": {"type": "string", "description": "该阶段的认知表征。"},
                "anchors": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "额外指向其他本体条目 id 的引用。",
                },
            },
            "required": ["anchor_kind", "anchor_id", "stage", "summary"],
        },
        llm_result_fields=["record_id", "kind"],
    )
    async def record_snapshot(
        self,
        anchor_kind: str,
        anchor_id: str,
        stage: str,
        summary: str,
        anchors: Optional[List[str]] = None,
        **_,
    ):
        invalid = self._validate_anchor(anchor_kind, anchor_id)
        if invalid:
            return Err(SdkError(invalid))
        if stage not in STAGES:
            return Err(SdkError(f"stage 必须是 {STAGES} 之一: {stage!r}"))
        if not summary.strip():
            return Err(SdkError("summary 不能为空"))

        snapshot = {
            "stage": stage,
            "summary": summary.strip(),
            "snapshot_at": _now_iso(),
            "anchors": anchors or [],
        }
        record = {
            "record_id": uuid.uuid4().hex[:12],
            "anchor_kind": anchor_kind,
            "anchor_id": anchor_id,
            "kind": "snapshot",
            "process_trace": None,
            "gap": None,
            "stage_snapshot": snapshot,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        records = await self._load_records()
        # 同一锚点同一阶段保留最新快照，早期态不被覆盖为成熟态。
        kept = [
            r
            for r in records
            if not (
                r.get("anchor_id") == anchor_id
                and r.get("kind") == "snapshot"
                and r.get("stage_snapshot", {}).get("stage") == stage
            )
        ]
        kept.append(record)
        await self._save_records(kept)
        return Ok({"record_id": record["record_id"], "kind": "snapshot"})

    # ── 入口：查询侧车记录 ──

    @plugin_entry(
        id="list_records",
        name="查询护栏记录",
        description="按本体条目 id、记录类型或阶段筛选侧车记录，供召回补排序与共情场景使用。",
        input_schema={
            "type": "object",
            "properties": {
                "anchor_id": {"type": "string", "description": "可选：只查指定本体条目 id 的记录。"},
                "kind": {"type": "string", "enum": list(RECORD_KINDS), "description": "可选：trace / gap / snapshot。"},
                "stage": {"type": "string", "enum": list(STAGES), "description": "可选：仅快照记录按 novice / expert 过滤。"},
            },
        },
        llm_result_fields=["count", "records"],
    )
    async def list_records(
        self,
        anchor_id: Optional[str] = None,
        kind: Optional[str] = None,
        stage: Optional[str] = None,
        **_,
    ):
        records = await self._load_records()
        result: List[Dict[str, Any]] = []
        for record in records:
            if anchor_id and record.get("anchor_id") != anchor_id:
                continue
            if kind and record.get("kind") != kind:
                continue
            if stage and record.get("stage_snapshot", {}).get("stage") != stage:
                continue
            result.append(record)
        return Ok({"count": len(result), "records": result})

    # ── 定时清理过期轨迹 ──

    @timer_interval(id="prune_expired", seconds=3600, auto_start=True)
    async def prune_expired(self, **_):
        """清理已过 TTL 且未保留全轨迹的过程记录；快照与缺口不自动过期。"""
        records = await self._load_records()
        now = datetime.now(timezone.utc)
        kept: List[Dict[str, Any]] = []
        removed = 0
        for record in records:
            trace = record.get("process_trace")
            if record.get("kind") == "trace" and isinstance(trace, dict):
                expires_at = _parse_iso(trace.get("ttl_until"))
                retained = bool(trace.get("retained"))
                if expires_at is not None and expires_at < now and not retained:
                    removed += 1
                    continue
            kept.append(record)
        if removed:
            await self._save_records(kept)
        self.logger.info("Prune expired traces: removed={}", removed)
        return Ok({"removed": removed, "remaining": len(kept)})
