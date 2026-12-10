"""记忆护栏插件（Memory Guardrails）。

插件侧车（sidecar）记录层，承载三项本体未显式覆盖的增量：

- ``process_trace``：学习轨迹、卡点、试错与经验总结。
- ``remember_gap``：复述缺口，标记未巩固、含糊或跳步的位置。
- ``stage_snapshot``：新手态 / 成熟态双快照，互不覆盖。

撞车边界（务必遵守）：

1. **不写本体条目**：本插件只读写自己的 PluginStore 侧车记录，不调用本体
   fact / reflection / persona 的写入口，也不向本体条目挂附加字段。
2. **不重造本体内核**：三态反馈、证据 / 置信打分、精炼合并、时间归档、召回
   分桶、来源标记均由本体负责，本插件不重复实现。
3. **字段不撞名**：不新建 ``feedback_state`` / ``confidence`` / ``anchor_links``
   之类字段；与本体的关联只存本体条目 id，不复制条目正文。条目 id 的真实格式
   以本体代码为准，这里不写死前缀。
4. **不绕本体写存储**：除自己的 PluginStore 外，不调用任何改本体存储的入口。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from plugin.sdk.plugin import (
    Err,
    NekoPluginBase,
    Ok,
    SdkError,
    lifecycle,
    neko_plugin,
    plugin_entry,
    timer_interval,
)

RECORD_PREFIX = "rec:"

# 本插件自己的记录类型；阶段是插件概念，不与本体 tier 取值混用。
RECORD_KINDS = ("trace", "gap", "snapshot")
STAGES = ("novice", "expert")

MAX_STEPS = 20
MAX_TEXT_LEN = 2000
MAX_LIST_ITEMS = 50
DEFAULT_LIMIT = 50
MAX_STEP_FIELD_LEN = 200
# 标识类字段长度上限：锚点、作用域主体、情绪标注、锚点引用。
MAX_ANCHOR_LEN = 120
MAX_SCOPE_LEN = 120
MAX_EMOTION_LEN = 40
MAX_ANCHOR_REF_LEN = 120
MAX_STEP_KEY_LEN = 80


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ttl(value: Optional[str]) -> Tuple[Optional[datetime], Optional[str]]:
    """解析 TTL；naive 时间按 UTC 处理，``Z`` 结尾按 UTC，非法值返回错误信息。

    ``None`` 或纯空白视为未设置（长期保留），不按非法处理。
    """
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None, None
    if not isinstance(value, str):
        return None, "ttl_until 必须是 ISO 8601 字符串"
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None, "ttl_until 不是合法 ISO 8601 时间"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt, None


@neko_plugin
class MemoryGuardrailsPlugin(NekoPluginBase):
    """记忆护栏侧车记录插件。"""

    def __init__(self, ctx):
        super().__init__(ctx)
        # 入口读写互斥用 asyncio.Lock：这些入口都跑在主命令循环上，同循环竞争安全。
        # 定时器 prune 在独立线程 / 独立事件循环执行，故意不持这把锁（每条记录
        # 独立存储键，只删过期条目，与写入天然不冲突），避免跨循环共用 asyncio.Lock
        # 触发 "attached to a different loop"；不使用阻塞式 threading.Lock，以免在
        # 含 await 的临界区阻塞事件循环。
        self._lock_instance: Optional[asyncio.Lock] = None

    @property
    def _rw_lock(self) -> asyncio.Lock:
        if getattr(self, "_lock_instance", None) is None:
            self._lock_instance = asyncio.Lock()
        return self._lock_instance

    # ── 入参校验 ──

    @staticmethod
    def _check_str(value: Any, field: str, *, required: bool = False,
                    max_len: int = MAX_TEXT_LEN) -> Tuple[Optional[str], Optional[str]]:
        if value is None:
            if required:
                return None, f"{field} 不能为空"
            return "", None
        if not isinstance(value, str):
            return None, f"{field} 必须是字符串"
        value = value.strip()
        if required and not value:
            return None, f"{field} 不能为空"
        if len(value) > max_len:
            return None, f"{field} 超长（≤{max_len} 字）"
        return value, None

    @staticmethod
    def _check_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"true", "1", "yes", "y"}
        return bool(value)

    @staticmethod
    def _check_str_list(value: Any, field: str, *, max_items: int = MAX_LIST_ITEMS,
                        max_item_len: int = MAX_ANCHOR_REF_LEN
                        ) -> Tuple[Optional[List[str]], Optional[str]]:
        if value is None:
            return [], None
        if not isinstance(value, list):
            return None, f"{field} 必须是字符串数组"
        if len(value) > max_items:
            return None, f"{field} 条数超限（≤{max_items}）"
        for item in value:
            if not isinstance(item, str):
                return None, f"{field} 元素必须是字符串"
            if len(item.strip()) > max_item_len:
                return None, f"{field} 元素超长（≤{max_item_len} 字）"
        return [item.strip() for item in value if item.strip()], None

    @staticmethod
    def _check_dict_list(value: Any, field: str, *, max_items: int = MAX_STEPS
                         ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        if value is None:
            return [], None
        if not isinstance(value, list):
            return None, f"{field} 必须是对象数组"
        if len(value) > max_items:
            return None, f"{field} 条数超限（≤{max_items}）"
        for item in value:
            if not isinstance(item, dict):
                return None, f"{field} 元素必须是对象"
        return value, None

    @staticmethod
    def _check_scope(subject_kind: Any, subject_id: Any, scope: Any
                     ) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
        """作用域三字段必填、非空、长度受限。"""
        out: Dict[str, str] = {}
        for field, value in (("subject_kind", subject_kind), ("subject_id", subject_id), ("scope", scope)):
            if not isinstance(value, str) or not value.strip():
                return None, f"{field} 必填且必须是非空字符串"
            if len(value.strip()) > MAX_SCOPE_LEN:
                return None, f"{field} 超长（≤{MAX_SCOPE_LEN} 字）"
            out[field] = value.strip()
        return out, None

    @staticmethod
    def _clip_step_value(value: Any) -> Any:
        """递归裁剪步骤内字符串：顶层 / 嵌套 list / dict 中的字符串都受限长。"""
        if isinstance(value, str):
            return value[:MAX_STEP_FIELD_LEN]
        if isinstance(value, list):
            return [MemoryGuardrailsPlugin._clip_step_value(v) for v in value]
        if isinstance(value, dict):
            return {
                str(k)[:MAX_STEP_KEY_LEN]: MemoryGuardrailsPlugin._clip_step_value(v)
                for k, v in value.items()
            }
        return value

    @staticmethod
    def _sanitize_steps(steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """裁剪步骤对象内字符串字段长度，避免单条 steps 过大。"""
        cleaned: List[Dict[str, Any]] = []
        for item in steps:
            cleaned.append({
                str(key)[:MAX_STEP_KEY_LEN]: MemoryGuardrailsPlugin._clip_step_value(value)
                for key, value in item.items()
            })
        return cleaned

    @staticmethod
    def _check_jsonable(value: Any, path: str = "record") -> Optional[str]:
        """递归校验记录符合 PluginStore 的 JSON 兼容规则。

        与 SDK ``_is_json_value`` 对齐：None / str / int / float / bool、list、
        dict（键必须为 str）；其余类型判为不可存储，返回带路径的错误说明。
        """
        if value is None or isinstance(value, (str, int, float, bool)):
            return None
        if isinstance(value, list):
            for i, item in enumerate(value):
                err = MemoryGuardrailsPlugin._check_jsonable(item, f"{path}[{i}]")
                if err:
                    return err
            return None
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    return f"{path} 的键必须是字符串: {key!r}"
                err = MemoryGuardrailsPlugin._check_jsonable(item, f"{path}.{key}")
                if err:
                    return err
            return None
        return f"{path} 含不支持的类型: {type(value).__name__}"

    @staticmethod
    def _check_anchor(anchor_kind: Any, anchor_id: Any) -> Optional[str]:
        if not isinstance(anchor_kind, str) or not anchor_kind.strip():
            return "anchor_kind 必须是非空字符串（自由标签，不写死枚举）"
        if len(anchor_kind.strip()) > MAX_ANCHOR_LEN:
            return f"anchor_kind 超长（≤{MAX_ANCHOR_LEN} 字）"
        if not isinstance(anchor_id, str) or not anchor_id.strip():
            return "anchor_id 不能为空；关联只存本体条目 id"
        if len(anchor_id.strip()) > MAX_ANCHOR_LEN:
            return f"anchor_id 超长（≤{MAX_ANCHOR_LEN} 字）"
        return None

    # ── 持久化：每条记录一个 key，列举时逐条读取，不做整表重写 ──

    async def _iter_records(self) -> Tuple[List[Tuple[str, Dict[str, Any]]], List[str]]:
        """列举全部侧车记录。

        返回 ``(records, failed_keys)``：列举失败抛 SdkError，由入口转成 Err；
        单条坏记录跳过、不回写，其 key 进 ``failed_keys`` 供调用方统计跳过量。
        """
        keys_r = await self.store.keys(RECORD_PREFIX)
        if isinstance(keys_r, Err):
            raise SdkError(f"列举侧车记录失败: {keys_r.error}")
        keys = keys_r.value or []
        out: List[Tuple[str, Dict[str, Any]]] = []
        failed: List[str] = []
        for key in keys:
            r = await self.store.get(key)
            if isinstance(r, Err):
                self.logger.warning("读取侧车记录失败 key={}: {}", key, r.error)
                failed.append(key)
                continue
            value = r.value
            if isinstance(value, dict):
                out.append((key, value))
        return out, failed

    async def _set_record(self, record: Dict[str, Any]) -> None:
        bad = self._check_jsonable(record)
        if bad:
            raise SdkError(bad)
        rid = record["record_id"]
        r = await self.store.set(f"{RECORD_PREFIX}{rid}", record)
        if isinstance(r, Err):
            raise SdkError(f"写入侧车记录失败: {r.error}")

    async def _delete_record_by_key(self, key: str) -> None:
        r = await self.store.delete(key)
        if isinstance(r, Err):
            raise SdkError(f"删除侧车记录失败: {r.error}")

    # ── 生命周期 ──

    @lifecycle(id="startup")
    async def on_startup(self, **_):
        # 与 memo_reminder 一致：init 阶段 store 被关闭时兜底打开，避免启动显示
        # 0 条、写入却报错。
        if not self.store.enabled:
            self.store.enabled = True
            self.logger.info("MemoryGuardrails store force-enabled at startup")
        try:
            records, _ = await self._iter_records()
        except SdkError as exc:
            return Err(SdkError(f"启动读取侧车失败: {exc}"))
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
            "不写入本体记忆条目。emotion 仅作标注、不参与保留决策；作用域三字段必填。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "anchor_kind": {"type": "string", "description": "关联的本体条目类型（自由标签，以本体为准）。"},
                "anchor_id": {"type": "string", "description": "关联的本体条目 id，格式以本体代码为准。"},
                "subject_kind": {"type": "string", "description": "作用域主体类型（私聊 / 群聊 / 主题），必填。"},
                "subject_id": {"type": "string", "description": "作用域主体 id，必填。"},
                "scope": {"type": "string", "description": "作用域标签，必填。"},
                "milestone": {"type": "boolean", "default": False, "description": "是否为里程碑事件。"},
                "emotion": {"type": "string", "description": "当时主导情绪，仅标注；可空，非字符串归一为无。"},
                "steps": {"type": "array", "items": {"type": "object"}, "description": "过程步骤：{ step, blocker, attempt, outcome }。"},
                "summary": {"type": "string", "description": "轨迹摘要。"},
                "ttl_until": {"type": "string", "description": "保留截止时间（ISO 8601）；可空，不传或为空表示长期保留。"},
            },
            "required": ["anchor_kind", "anchor_id", "subject_kind", "subject_id", "scope"],
        },
        llm_result_fields=["record_id", "record_kind"],
    )
    async def record_trace(
        self,
        anchor_kind: Any,
        anchor_id: Any,
        subject_kind: Optional[str] = None,
        subject_id: Optional[str] = None,
        scope: Optional[str] = None,
        milestone: Any = False,
        emotion: Optional[str] = None,
        steps: Optional[List[Dict[str, Any]]] = None,
        summary: Any = "",
        ttl_until: Optional[str] = None,
        **_,
    ):
        err = self._check_anchor(anchor_kind, anchor_id)
        if err:
            return Err(SdkError(err))
        scope_fields, err = self._check_scope(subject_kind, subject_id, scope)
        if err:
            return Err(SdkError(err))
        summary, err = self._check_str(summary, "summary")
        if err:
            return Err(SdkError(err))
        steps, err = self._check_dict_list(steps, "steps", max_items=MAX_STEPS)
        if err:
            return Err(SdkError(err))
        steps = self._sanitize_steps(steps)
        ttl_dt, err = _parse_ttl(ttl_until)
        if err:
            return Err(SdkError(err))
        milestone = self._check_bool(milestone)
        if isinstance(emotion, str) and emotion.strip():
            emotion_value = emotion.strip()[:MAX_EMOTION_LEN]
        else:
            emotion_value = None

        trace = {
            "milestone": milestone,
            "emotion": emotion_value,
            "steps": steps,
            "summary": summary,
            "ttl_until": ttl_dt.isoformat() if ttl_dt else None,
            "retained": milestone or ttl_dt is None,
        }
        record = {
            "record_id": uuid.uuid4().hex[:12],
            "anchor_kind": anchor_kind.strip(),
            "anchor_id": anchor_id.strip(),
            "record_kind": "trace",
            "subject_kind": scope_fields["subject_kind"],
            "subject_id": scope_fields["subject_id"],
            "scope": scope_fields["scope"],
            "process_trace": trace,
            "remember_gap": None,
            "stage_snapshot": None,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        try:
            async with self._rw_lock:
                await self._set_record(record)
        except SdkError as exc:
            return Err(SdkError(str(exc)))
        return Ok({"record_id": record["record_id"], "record_kind": "trace"})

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
                "anchor_kind": {"type": "string"},
                "anchor_id": {"type": "string"},
                "subject_kind": {"type": "string", "description": "作用域主体类型，必填。"},
                "subject_id": {"type": "string", "description": "作用域主体 id，必填。"},
                "scope": {"type": "string", "description": "作用域标签，必填。"},
                "note": {"type": "string", "description": "缺口位置：哪一步含糊、跳步或未表态。"},
                "source": {"type": "string", "description": "触发判断的原话或上下文片段。"},
                "ttl_until": {"type": "string", "description": "可选 TTL（ISO 8601）；可空，不传或为空表示长期保留。"},
            },
            "required": ["anchor_kind", "anchor_id", "subject_kind", "subject_id", "scope", "note"],
        },
        llm_result_fields=["record_id", "record_kind"],
    )
    async def record_gap(
        self,
        anchor_kind: Any,
        anchor_id: Any,
        note: Any,
        source: Any = "",
        subject_kind: Optional[str] = None,
        subject_id: Optional[str] = None,
        scope: Optional[str] = None,
        ttl_until: Optional[str] = None,
        **_,
    ):
        err = self._check_anchor(anchor_kind, anchor_id)
        if err:
            return Err(SdkError(err))
        scope_fields, err = self._check_scope(subject_kind, subject_id, scope)
        if err:
            return Err(SdkError(err))
        note, err = self._check_str(note, "note", required=True)
        if err:
            return Err(SdkError(err))
        source, err = self._check_str(source, "source")
        if err:
            return Err(SdkError(err))
        ttl_dt, err = _parse_ttl(ttl_until)
        if err:
            return Err(SdkError(err))

        gap = {
            "gap_flag": True,
            "note": note,
            "source": source,
            "detected_at": _now_iso(),
            "ttl_until": ttl_dt.isoformat() if ttl_dt else None,
        }
        record = {
            "record_id": uuid.uuid4().hex[:12],
            "anchor_kind": anchor_kind.strip(),
            "anchor_id": anchor_id.strip(),
            "record_kind": "gap",
            "subject_kind": scope_fields["subject_kind"],
            "subject_id": scope_fields["subject_id"],
            "scope": scope_fields["scope"],
            "process_trace": None,
            "remember_gap": gap,
            "stage_snapshot": None,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        try:
            async with self._rw_lock:
                await self._set_record(record)
        except SdkError as exc:
            return Err(SdkError(str(exc)))
        return Ok({"record_id": record["record_id"], "record_kind": "gap"})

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
                "anchor_kind": {"type": "string"},
                "anchor_id": {"type": "string"},
                "subject_kind": {"type": "string", "description": "作用域主体类型，必填。"},
                "subject_id": {"type": "string", "description": "作用域主体 id，必填。"},
                "scope": {"type": "string", "description": "作用域标签，必填。"},
                "stage": {"type": "string", "enum": list(STAGES), "description": "novice 或 expert。"},
                "summary": {"type": "string", "description": "该阶段认知表征。"},
                "anchors": {"type": "array", "items": {"type": "string"}, "description": "额外指向其他本体条目 id 的引用。"},
                "ttl_until": {"type": "string", "description": "可选 TTL（ISO 8601）；可空，不传或为空表示长期保留。"},
            },
            "required": ["anchor_kind", "anchor_id", "subject_kind", "subject_id", "scope", "stage", "summary"],
        },
        llm_result_fields=["record_id", "record_kind"],
    )
    async def record_snapshot(
        self,
        anchor_kind: Any,
        anchor_id: Any,
        stage: Any,
        summary: Any,
        anchors: Optional[List[str]] = None,
        subject_kind: Optional[str] = None,
        subject_id: Optional[str] = None,
        scope: Optional[str] = None,
        ttl_until: Optional[str] = None,
        **_,
    ):
        err = self._check_anchor(anchor_kind, anchor_id)
        if err:
            return Err(SdkError(err))
        scope_fields, err = self._check_scope(subject_kind, subject_id, scope)
        if err:
            return Err(SdkError(err))
        if stage not in STAGES:
            return Err(SdkError(f"stage 必须是 {STAGES} 之一: {stage!r}"))
        summary, err = self._check_str(summary, "summary", required=True)
        if err:
            return Err(SdkError(err))
        anchors, err = self._check_str_list(anchors, "anchors")
        if err:
            return Err(SdkError(err))
        ttl_dt, err = _parse_ttl(ttl_until)
        if err:
            return Err(SdkError(err))

        snapshot = {
            "stage": stage,
            "summary": summary,
            "snapshot_at": _now_iso(),
            "anchors": anchors,
            "ttl_until": ttl_dt.isoformat() if ttl_dt else None,
        }
        record = {
            "record_id": uuid.uuid4().hex[:12],
            "anchor_kind": anchor_kind.strip(),
            "anchor_id": anchor_id.strip(),
            "record_kind": "snapshot",
            "subject_kind": scope_fields["subject_kind"],
            "subject_id": scope_fields["subject_id"],
            "scope": scope_fields["scope"],
            "process_trace": None,
            "remember_gap": None,
            "stage_snapshot": snapshot,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        try:
            async with self._rw_lock:
                # 先写新快照，成功后再删同锚点 + 同作用域 + 同阶段的旧快照；
                # 避免先删后写在中间失败时连旧快照一起丢。
                await self._set_record(record)
                existing, _ = await self._iter_records()
                for old_key, old in existing:
                    if (
                        old.get("anchor_kind") == record["anchor_kind"]
                        and old.get("anchor_id") == record["anchor_id"]
                        and old.get("record_kind") == "snapshot"
                        and old.get("subject_kind") == record["subject_kind"]
                        and old.get("subject_id") == record["subject_id"]
                        and old.get("scope") == record["scope"]
                        and (old.get("stage_snapshot") or {}).get("stage") == stage
                        and old.get("record_id") != record["record_id"]
                    ):
                        # 旧快照删除失败只记日志并继续：新记录已落盘即成功，
                        # 残留的旧快照会在下次同阶段写入时被合并。
                        try:
                            await self._delete_record_by_key(old_key)
                        except SdkError as del_exc:
                            self.logger.warning("删除旧快照失败 key={}: {}", old_key, del_exc)
        except SdkError as exc:
            return Err(SdkError(str(exc)))
        return Ok({"record_id": record["record_id"], "record_kind": "snapshot"})

    # ── 入口：查询侧车记录 ──

    @plugin_entry(
        id="list_records",
        name="查询护栏记录",
        description=(
            "按本体条目 id、记录类型、阶段或作用域筛选侧车记录。默认只返回摘要字段，"
            "不含 steps / 原话；带分页上限，避免一次塞爆上下文。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "anchor_id": {"type": "string", "description": "可选：只查指定本体条目 id。"},
                "anchor_kind": {"type": "string", "description": "可选：按锚点类型过滤。"},
                "record_kind": {"type": "string", "enum": list(RECORD_KINDS), "description": "可选：trace / gap / snapshot。"},
                "stage": {"type": "string", "enum": list(STAGES), "description": "可选：仅快照按 novice / expert 过滤。"},
                "subject_kind": {"type": "string", "description": "必填：按作用域主体类型等值过滤。"},
                "subject_id": {"type": "string", "description": "必填：按作用域主体 id 等值过滤。"},
                "scope": {"type": "string", "description": "必填：按作用域标签等值过滤。"},
                "limit": {"type": "integer", "default": DEFAULT_LIMIT, "description": "返回条数上限。"},
                "offset": {"type": "integer", "default": 0, "description": "分页偏移。"},
                "full": {"type": "boolean", "default": False, "description": "是否返回完整字段（含 steps / 原话）。"},
            },
            "required": ["subject_kind", "subject_id", "scope"],
        },
        llm_result_fields=["count", "records"],
    )
    async def list_records(
        self,
        anchor_id: Optional[str] = None,
        anchor_kind: Optional[str] = None,
        record_kind: Optional[str] = None,
        stage: Optional[str] = None,
        subject_kind: Optional[str] = None,
        subject_id: Optional[str] = None,
        scope: Optional[str] = None,
        limit: Any = DEFAULT_LIMIT,
        offset: Any = 0,
        full: Any = False,
        **_,
    ):
        if record_kind and record_kind not in RECORD_KINDS:
            return Err(SdkError(f"record_kind 必须是 {RECORD_KINDS} 之一"))
        if stage and stage not in STAGES:
            return Err(SdkError(f"stage 必须是 {STAGES} 之一"))
        scope_fields, err = self._check_scope(subject_kind, subject_id, scope)
        if err:
            return Err(SdkError(err))
        try:
            limit = int(limit)
            offset = int(offset)
        except (TypeError, ValueError):
            return Err(SdkError("limit / offset 必须是整数"))
        if limit < 0 or offset < 0:
            return Err(SdkError("limit / offset 不能为负"))
        limit = min(limit, MAX_LIST_ITEMS)
        full = self._check_bool(full)

        try:
            async with self._rw_lock:
                existing, _ = await self._iter_records()
        except SdkError as exc:
            return Err(SdkError(str(exc)))

        filtered: List[Dict[str, Any]] = []
        for _, record in existing:
            if anchor_id and record.get("anchor_id") != anchor_id:
                continue
            if anchor_kind and record.get("anchor_kind") != anchor_kind:
                continue
            if record_kind and record.get("record_kind") != record_kind:
                continue
            # 三字段严格等值：查询与写入 / 删除 / 清理口径一致，
            # 杜绝只传 scope 跨主体（private 跨用户、group 跨群）返回。
            if record.get("subject_kind") != scope_fields["subject_kind"]:
                continue
            if record.get("subject_id") != scope_fields["subject_id"]:
                continue
            if record.get("scope") != scope_fields["scope"]:
                continue
            if stage and (record.get("stage_snapshot") or {}).get("stage") != stage:
                continue
            filtered.append(record)

        # 按创建时间倒序，分页取最新的 N 条。
        filtered.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        page = filtered[offset:offset + limit]
        records = [self._summary(r) for r in page] if not full else page
        return Ok({"count": len(filtered), "records": records})

    # ── 入口：删除 / 清理 ──

    @plugin_entry(
        id="delete_record",
        name="删除单条侧车记录",
        description="按 record_id 删除一条侧车记录；需与记录作用域一致，不影响本体条目。",
        input_schema={
            "type": "object",
            "properties": {
                "record_id": {"type": "string"},
                "subject_kind": {"type": "string", "description": "记录所属作用域主体类型。"},
                "subject_id": {"type": "string", "description": "记录所属作用域主体 id。"},
                "scope": {"type": "string", "description": "记录所属作用域标签。"},
            },
            "required": ["record_id", "subject_kind", "subject_id", "scope"],
        },
        llm_result_fields=["deleted"],
    )
    async def delete_record(
        self,
        record_id: Any,
        subject_kind: Any = None,
        subject_id: Any = None,
        scope: Any = None,
        **_,
    ):
        if not isinstance(record_id, str) or not record_id.strip():
            return Err(SdkError("record_id 不能为空"))
        scope_fields, err = self._check_scope(subject_kind, subject_id, scope)
        if err:
            return Err(SdkError(err))
        key = f"{RECORD_PREFIX}{record_id.strip()}"
        try:
            async with self._rw_lock:
                # 直接按 key 读，不再为找一条记录遍历全库。
                r = await self.store.get(key)
                if isinstance(r, Err):
                    return Err(SdkError(f"未找到记录: {record_id}"))
                record = r.value
                if not (
                    isinstance(record, dict)
                    and record.get("subject_kind") == scope_fields["subject_kind"]
                    and record.get("subject_id") == scope_fields["subject_id"]
                    and record.get("scope") == scope_fields["scope"]
                ):
                    return Err(SdkError("记录作用域不匹配，拒绝跨作用域删除"))
                deleted = await self.store.delete(key)
                if isinstance(deleted, Err):
                    return Err(SdkError(f"删除失败: {deleted.error}"))
        except SdkError as exc:
            return Err(SdkError(str(exc)))
        return Ok({"deleted": record_id.strip()})

    @plugin_entry(
        id="purge_anchor",
        name="清空某锚点的侧车记录",
        description="删除某本体条目（anchor_kind + anchor_id + 作用域）名下全部侧车记录；不影响本体条目。",
        input_schema={
            "type": "object",
            "properties": {
                "anchor_kind": {"type": "string"},
                "anchor_id": {"type": "string"},
                "subject_kind": {"type": "string", "description": "作用域主体类型，必填。"},
                "subject_id": {"type": "string", "description": "作用域主体 id，必填。"},
                "scope": {"type": "string", "description": "作用域标签，必填。"},
            },
            "required": ["anchor_kind", "anchor_id", "subject_kind", "subject_id", "scope"],
        },
        llm_result_fields=["purged"],
    )
    async def purge_anchor(
        self,
        anchor_kind: Any,
        anchor_id: Any,
        subject_kind: Any = None,
        subject_id: Any = None,
        scope: Any = None,
        **_,
    ):
        err = self._check_anchor(anchor_kind, anchor_id)
        if err:
            return Err(SdkError(err))
        scope_fields, err = self._check_scope(subject_kind, subject_id, scope)
        if err:
            return Err(SdkError(err))
        try:
            async with self._rw_lock:
                existing, _ = await self._iter_records()
                targets = [
                    (key, record) for key, record in existing
                    if record.get("anchor_kind") == anchor_kind.strip()
                    and record.get("anchor_id") == anchor_id.strip()
                    and record.get("subject_kind") == scope_fields["subject_kind"]
                    and record.get("subject_id") == scope_fields["subject_id"]
                    and record.get("scope") == scope_fields["scope"]
                ]
                purged = 0
                skipped = 0
                for key, _ in targets:
                    try:
                        await self._delete_record_by_key(key)
                        purged += 1
                    except SdkError as del_exc:
                        self.logger.warning("清理锚点记录失败 key={}: {}", key, del_exc)
                        skipped += 1
        except SdkError as exc:
            return Err(SdkError(str(exc)))
        return Ok({"purged": purged, "skipped": skipped})

    # ── 定时清理过期记录 ──

    @timer_interval(id="prune_expired", seconds=3600, auto_start=True)
    async def prune_expired(self, **_):
        """清理到 TTL 的 trace / gap / snapshot；坏记录逐条隔离，不影响其余记录。

        每条记录独立存储键，prune 只删过期条目，与写入天然不冲突，因此不持有
        入口读改写锁（避免定时器线程与主循环跨事件循环竞争同一把锁）。
        """
        try:
            existing, _ = await self._iter_records()
            now = datetime.now(timezone.utc)
            removed = 0
            for key, record in existing:
                try:
                    ttl = self._record_ttl(record)
                    if ttl is None:
                        continue
                    expires_at, parse_err = _parse_ttl(ttl)
                    if parse_err or expires_at is None:
                        # 坏 TTL 长期保留在库里，每轮只打 debug，避免每小时刷 warning。
                        self.logger.debug("跳过坏 TTL 侧车记录 key={}: {}", key, parse_err)
                        continue
                    if expires_at < now:
                        # 单条删除失败只记日志并继续，不中断整轮清理。
                        try:
                            await self._delete_record_by_key(key)
                            removed += 1
                        except SdkError as del_exc:
                            self.logger.warning("删除过期记录失败 key={}: {}", key, del_exc)
                except Exception as exc:  # noqa: BLE001 - 单条坏记录隔离
                    self.logger.warning("跳过坏侧车记录 key={}: {}", key, exc)
                    continue
        except SdkError as exc:
            return Err(SdkError(str(exc)))
        if removed > 0:
            self.logger.info("Prune expired sidecar records: removed={}", removed)
        return Ok({"removed": removed})

    # ── 摘要投影 ──

    @staticmethod
    def _record_ttl(record: Dict[str, Any]) -> Optional[str]:
        block = record.get("process_trace") or record.get("remember_gap") or record.get("stage_snapshot")
        if isinstance(block, dict):
            return block.get("ttl_until")
        return None

    @staticmethod
    def _summary(record: Dict[str, Any]) -> Dict[str, Any]:
        snapshot = record.get("stage_snapshot") or {}
        gap = record.get("remember_gap") or {}
        trace = record.get("process_trace") or {}
        return {
            "record_id": record.get("record_id"),
            "anchor_kind": record.get("anchor_kind"),
            "anchor_id": record.get("anchor_id"),
            "record_kind": record.get("record_kind"),
            "subject_kind": record.get("subject_kind"),
            "subject_id": record.get("subject_id"),
            "scope": record.get("scope"),
            "stage": snapshot.get("stage"),
            "summary": snapshot.get("summary") or trace.get("summary"),
            "gap_note": gap.get("note"),
            "created_at": record.get("created_at"),
        }
