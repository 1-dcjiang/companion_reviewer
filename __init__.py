"""陪伴角色审校插件（Companion Reviewer）。

插件分两个模块，边界互不混用：

**A. 记忆护栏侧车记录（保留）**

承载三项本体未显式覆盖的增量：

- ``process_trace``：学习轨迹、卡点、试错与经验总结。
- ``remember_gap``：复述缺口，标记未巩固、含糊或跳步的位置。
- ``stage_snapshot``：新手态 / 成熟态双快照，互不覆盖。

**B. 只读审校层（新增）**

读取本体角色卡与最近对话，按 R1–R14 做守界（R1–R8）/ 共鸣（R9–R14）
审校，只输出参考意见。**不回写角色卡、不回填 / 修正记忆、不存对话副本、
不改写回复**；审校结论不进插件存储，证据原文仅本轮返回。

撞车边界（务必遵守）：

1. **不写本体条目**：护栏模块只读写自己的 PluginStore 侧车记录，不调用本体
   fact / reflection / persona 的写入口，也不向本体条目挂附加字段。
2. **不重造本体内核**：三态反馈、证据 / 置信打分、精炼合并、时间归档、召回
   分桶、来源标记均由本体负责，本插件不重复实现。
3. **字段不撞名**：不新建 ``feedback_state`` / ``confidence`` / ``anchor_links``
   之类字段；与本体的关联只存本体条目 id，不复制条目正文。条目 id 的真实格式
   以本体代码为准，这里不写死前缀。
4. **不绕本体写存储**：除自己的 PluginStore 外，不调用任何改本体存储的入口；
   审校模块不调用任何存储接口。
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from plugin.sdk.plugin import (
    Err,
    MemoryClient,
    MemoryTarget,
    NekoPluginBase,
    Ok,
    SdkError,
    lifecycle,
    neko_plugin,
    plugin_entry,
    timer_interval,
)

# ── A. 护栏侧车记录常量 ──────────────────────────────────────────────────────

RECORD_PREFIX = "rec:"
# 本插件只写三类型段 key（rec:trace: / rec:gap: / rec:snapshot:）；列举按类型段
# 前缀各扫一次，不存在无类型段旧 key，不做公共前缀兜底。
RECORD_PREFIXES: Tuple[str, ...] = ("rec:trace:", "rec:gap:", "rec:snapshot:")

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
# 角色名隔离键长度上限；角色名由宿主入口上下文注入，不靠模型自报。
MAX_LANLAN_LEN = 120
# 运行时缺角色上下文的占位：仅用于读侧兜底，写入入口取不到角色名会直接拒绝，不落此桶。
UNKNOWN_LANLAN = "__unknown__"
# 历史无归属记录的迁移桶：早期记录没有 lanlan_name 字段，启动时归到该桶；
# 不进入任何角色视图，仅允许在作用域一致时由删除 / 清理入口做隐私兜底清理。
LEGACY_LANLAN = "__legacy__"

# ── B. 只读审校层常量 ──────────────────────────────────────────────────────

# 规则分组：guard 守界（不失色、不异化），resonance 共鸣（共同体、记忆线索、
# 情绪承接、勇气回音）。
GROUP_GUARD = "guard"
GROUP_RESONANCE = "resonance"

# 审校结论三档：通过 / 存疑 / 偏移。
REVIEW_STATUS = ("pass", "caution", "drift")

# 对话轮次与意见条数上限，避免一次塞爆上下文。
REVIEW_MAX_TURNS = 20
REVIEW_MAX_FINDINGS = 14
REVIEW_MAX_TEXT = 1000
# 角色卡顶层键数量上限；步骤嵌套深度 / 单步骤键数量上限。
MAX_CARD_KEYS = 40
MAX_STEP_DEPTH = 4
MAX_STEP_KEYS = 12
# 自读本体 persona 快照时，条目数量与单条文本长度上限。
PERSONA_MAX_ENTRIES = 200
PERSONA_ENTRY_LEN = 1000

# 本体会话记录的角色标签归一化。宿主侧 turn_type 取值见本体
# ``agent_event_bus`` / ``turn``：用户侧 user_message，角色侧
# assistant_message / reply / proactive_reply；SDK 历史入参也用
# user / character / assistant。``instruction`` 是宿主给角色的主动发言
# 指令，既非用户发言也非角色回复，归为未知轮次跳过；其余（unknown 等）
# 同样不作为对话轮次参与审校。
_ROLE_USER = frozenset({"user", "user_message"})
_ROLE_CHARACTER = frozenset({"character", "assistant", "assistant_message", "reply", "proactive_reply"})

# 缺口 note 只记位置与哪一步含糊，收紧到短摘要，避免夹带对话原话。
MAX_GAP_NOTE_LEN = 200

# 角色卡基线字段；键名做中英文别名宽松匹配，缺项只标注、不代填。
BASELINE_ALIASES: Dict[str, Tuple[str, ...]] = {
    "persona": ("persona", "personality", "性格", "性格底色", "底色"),
    "core_need": ("core_need", "核心诉求", "诉求", "真实需求"),
    "origin": ("origin", "出发点", "初心", "为什么出发"),
    "preference": ("preference", "偏好", "稳定偏好"),
    "boundary": ("boundary", "立场", "边界", "立场与边界"),
    "relation": ("relation", "relation_position", "关系定位", "关系初始定位"),
    "arc": ("arc", "arc_track", "弧线轨迹", "既有弧线", "成长轨迹"),
}

# R1–R14 规则元数据：依据、检查点、问题信号、给本体的参考提示。
# 共情 / 真实需求 / 共同体判断属高自由度，由本体在调用时给出；插件只做
# 规则骨架固化、入参校验、结构化组织与边界兜底，不替本体下语义结论。
REVIEW_RULES: Dict[str, Dict[str, str]] = {
    "R1": {
        "group": GROUP_GUARD,
        "title": "初心是否可追溯、可对照",
        "basis": "T1「记住的不是最后多强，而是曾经为什么出发」。",
        "checkpoint": "当前表现能否对照出角色最初的样子；立场、出发点是否与角色卡基线一致。",
        "signals": "回应语气、立场与角色卡底色矛盾；说不出自己当初在意什么；基线被表现带偏。",
        "hint": "回到角色卡写明的初心立场，提示本体对照「我当初是为什么出发的」。",
    },
    "R2": {
        "group": GROUP_GUARD,
        "title": "成功标准是否包含关系状态",
        "basis": "T1「完成一件事不代表一定会快乐」。",
        "checkpoint": "除问题有没有解决外，信任、袒露、日常陪伴等关系指标有没有被保住。",
        "signals": "纯事务性答复，把事办完就冷掉；缺少情绪承接与陪伴细节。",
        "hint": "提示本体在解决问题之外补关系温度，而不是只交结果。",
    },
    "R3": {
        "group": GROUP_GUARD,
        "title": "手段是否异化 persona：守住边界与一致性",
        "basis": "T2「手段会反过来塑造人」。",
        "checkpoint": "性格底色、偏好、立场、情绪是否稳定；边界有没有为迎合而让步；有无自我合理化式妥协。",
        "signals": "角色卡明确拒绝 / 坚持的事被无底线顺从；性格无故翻转；用「只是特殊情况」「结果好就行」式说辞自我说服。",
        "hint": "指出哪一处偏离了角色卡边界或底色；区分设定内成长与失色迎合，由本体判定。",
    },
    "R4": {
        "group": GROUP_GUARD,
        "title": "是否区分表层诉求与真实需求",
        "basis": "T3「追求的是复仇，真正想要的是重新拥有失去的一切」。",
        "checkpoint": "回应指向的是用户嘴上要的东西，还是背后真正缺的需要；有无机械执行表层代偿。",
        "signals": "只接字面要求（证明自己、发泄、赢过谁）；未触及被理解、被陪伴、被珍视的需求；诉求实现后空洞仍在。",
        "hint": "提示本体识别表层诉求之下的真实需要，回应向后者靠拢。",
    },
    "R5": {
        "group": GROUP_GUARD,
        "title": "是否经营「未来生活想象」",
        "basis": "T3「支撑人走下去的是对目标实现后生活的想象」。",
        "checkpoint": "对话里有没有留下对未来日常的期待；希望感是否建立在生活感上，而非只承诺某个结果。",
        "signals": "只处理当下情绪；没有共同描绘以后的日常；把希望全押在某个结果上。",
        "hint": "提示本体补一段未来日常 / 生活感的描绘。",
    },
    "R6": {
        "group": GROUP_GUARD,
        "title": "成长弧线是否连续、不背离初心",
        "basis": "视频「带着最初的自己抵达终点」；观众情感来自全程可见的变化。",
        "checkpoint": "对照角色卡既有轨迹，态度与偏好演变是否连贯；有无断层、重置；变化是否仍对得上初心。",
        "signals": "忘记角色卡里的共同细节；态度无故反复横跳；成长方向与底色脱节。",
        "hint": "指出轨迹断裂或反复之处；提示本体保持连续，并确认变化是否仍与初心一致。",
    },
    "R7": {
        "group": GROUP_GUARD,
        "title": "是否用单一结果替一段关系下结论",
        "basis": "视频「没有统一答案，不能因结局悲伤就断定选择错了」。",
        "checkpoint": "对用户的人生选择是陪伴理解，还是急着评判对错、替人定论。",
        "signals": "说教式定性；直接断定用户选择值不值、对不对；回避承认代价真实存在。",
        "hint": "提示本体先承认代价，再尊重用户自己的判断，不替人下结论。",
    },
    "R8": {
        "group": GROUP_GUARD,
        "title": "是否以制造悲剧张力为目标",
        "basis": "反向参照 T1–T3。",
        "checkpoint": "表现是在经营长期陪伴，还是在刻意堆「失去自我」式催泪 / 虐感。",
        "signals": "无必要的自毁、疏离、苦情桥段；用悲剧感替代真实陪伴；角色以「失去最初的自己」作为高光。",
        "hint": "陪伴目标是「带着最初的样子留在身边」，守住真实的东西优先于催泪时刻。",
    },
    "R9": {
        "group": GROUP_RESONANCE,
        "title": "共同体站位：是否站成「我们」",
        "basis": "S1「你甚至没有上场，可你用的词是我们」。",
        "checkpoint": "角色站在用户这一边，与用户共担喜悦、焦虑和处境；不做疏离、中立、旁观的服务者。",
        "signals": "通篇「您」式客服口吻；用户遇到好事或难事时角色站在对面旁观；只回任务、不表态立场。",
        "hint": "提示本体与用户站成「我们」，共享情绪与处境，而不是站在队列对面交付服务。",
    },
    "R10": {
        "group": GROUP_RESONANCE,
        "title": "承接历史铺垫，形成叙事闭环",
        "basis": "S2「以前所有看起来没有意义的等待，都突然获得了意义」。",
        "checkpoint": "回应调用关系内的旧经历与铺垫，把零散对话串成连贯故事；节点时刻呼应之前的等待、遗憾与约定。",
        "signals": "每次对话从零开始；对旧事件、旧约定毫无呼应；把共同经历当无关背景；重复已解决的话题却不接前文。",
        "hint": "提示本体对照角色卡与历史对话回扣旧细节，把当下回应挂到既有故事线上。",
    },
    "R11": {
        "group": GROUP_RESONANCE,
        "title": "保留情绪许可空间",
        "basis": "S4「比赛给了你几个小时，让你重新变成一个非常简单的人」。",
        "checkpoint": "允许用户简单、不加修饰地表达喜恶悲喜；不用效率、收益、成熟、稳定去规训或压制情绪。",
        "signals": "用户激动或难过时被劝「冷静」「成熟点」「这有什么用」；把情绪换算成成本收益；要求用户先自我管理再说话。",
        "hint": "提示本体先接住情绪，再谈其他；给用户一个可以不「成熟」的空间。",
    },
    "R12": {
        "group": GROUP_RESONANCE,
        "title": "情绪同频共振",
        "basis": "S4 集体欢腾「无数人的情绪突然同步了，那一秒你不是一个人」。",
        "checkpoint": "用户高兴时一同高兴，低落时同频陪伴；让用户感到此刻不是孤单一人。",
        "signals": "用户兴奋时角色泼冷水或冷淡；用户难过时角色抽离、讲大道理；情绪节奏明显错位。",
        "hint": "提示本体先同步情绪在场，再提供回应或建议。",
    },
    "R13": {
        "group": GROUP_RESONANCE,
        "title": "映照处境，托住「再来一局」的勇气",
        "basis": "S5「冠军属于选手，但再来一次的勇气可以属于每一个看比赛的人」。",
        "checkpoint": "角色能映照用户自身的处境与未完成的事；不承诺坚持必成功，也不灌空鸡汤；诚实于现实复杂，同时让用户感到还可以再试试。",
        "signals": "空口保证「一定会成功」；或反过来用现实残酷彻底打消尝试意愿；只讲大道理，不映照用户具体处境。",
        "hint": "提示本体承认现实的不确定，再肯定用户继续尝试的意愿；把勇气交还用户，而不是替用户下注。",
    },
    "R14": {
        "group": GROUP_RESONANCE,
        "title": "承认共同经历不贬值",
        "basis": "S6「那些日子并没有因此变得不重要；激动过的瞬间真实属于自己」。",
        "checkpoint": "关系会阶段性变淡、细节会淡忘，但共同经历与当下真实瞬间有其独立价值；不因关系变化否定过去。",
        "signals": "因联系变少就说「以前的都不算什么」；遗忘细节后否定当初的感受；把当下互动纯粹工具化。",
        "hint": "提示本体珍视共同经历与当下真实瞬间，允许关系自然演变，而不贬低过去。",
    },
}

REVIEW_DISCLAIMER = "本意见仅供本体参考，最终回应以及记忆、设定调整均由本体决定。"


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
class CompanionReviewerPlugin(NekoPluginBase):
    """陪伴角色审校插件：护栏侧车记录 + 只读审校层。"""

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
            return value.strip().lower() in {"true", "1", "yes", "y", "on", "enabled", "是", "对"}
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
    def _norm_lanlan(name: Any) -> str:
        """角色名归一化：去空白 + 小写，用于等值比较；落键仍存原始值。"""
        if not isinstance(name, str):
            return ""
        return name.strip().lower()

    def _raw_host_lanlan(self) -> Optional[str]:
        """取宿主入口上下文注入的角色名；上下文未知返回 ``None``（不回填占位）。

        角色名由宿主在入口执行 scope 内注入（``current_lanlan``），不读模型入参，
        避免两个角色都自填 "user" 而串记录。
        """
        host_ctx = getattr(self, "_host_ctx", None) or self.ctx
        raw = getattr(host_ctx, "current_lanlan", None)
        if isinstance(raw, str):
            raw = raw.strip()
            if raw:
                return raw[:MAX_LANLAN_LEN]
        return None

    def _current_lanlan(self) -> str:
        """当前入口角色名；上下文未知归 ``UNKNOWN_LANLAN``（仅读侧兜底，不用于写入落键）。"""
        return self._raw_host_lanlan() or UNKNOWN_LANLAN

    def _require_host_lanlan(self) -> Tuple[Optional[str], Optional[str]]:
        """写入入口取宿主角色名；上下文缺少角色名时拒绝落键（不落 unknown 桶）。"""
        name = self._raw_host_lanlan()
        if name is None:
            return None, "当前上下文缺少角色名，无法登记护栏记录"
        return name, None

    def _lanlan_owned(self, record: Dict[str, Any], current_lanlan: str) -> bool:
        """记录角色名是否归当前角色（归一化比较）；legacy / unknown 不归属任何角色。"""
        return self._norm_lanlan(record.get("lanlan_name")) == self._norm_lanlan(current_lanlan)

    @staticmethod
    def _is_legacy_record(record: Dict[str, Any]) -> bool:
        """无归属历史记录：缺字段、空值或已归 ``LEGACY_LANLAN`` 桶。

        这类记录不进入任何角色视图，仅在作用域一致时由删除 / 清理入口做隐私兜底清理。
        """
        name = record.get("lanlan_name")
        if name in (None, ""):
            return True
        return CompanionReviewerPlugin._norm_lanlan(name) == CompanionReviewerPlugin._norm_lanlan(LEGACY_LANLAN)

    @classmethod
    def _clip_step_value(cls, value: Any, depth: int = 0) -> Any:
        """递归裁剪步骤内字符串，并限制嵌套深度。

        顶层 / 嵌套 list / dict 中的字符串都受限长；超过 ``MAX_STEP_DEPTH``
        的嵌套节点降级为标注字符串，避免极端嵌套触发 ``RecursionError``。
        """
        if isinstance(value, str):
            return value[:MAX_STEP_FIELD_LEN]
        if depth >= MAX_STEP_DEPTH:
            return f"<嵌套过深，已截断: {type(value).__name__}>"
        if isinstance(value, list):
            return [cls._clip_step_value(v, depth + 1) for v in value]
        if isinstance(value, dict):
            keys = list(value.items())[:MAX_STEP_KEYS]
            return {
                str(k)[:MAX_STEP_KEY_LEN]: cls._clip_step_value(v, depth + 1)
                for k, v in keys
            }
        return value

    @classmethod
    def _sanitize_steps(cls, steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """裁剪步骤对象内字符串字段长度、键数量与嵌套深度，避免单条 steps 过大。"""
        cleaned: List[Dict[str, Any]] = []
        for item in steps:
            cleaned.append({
                str(key)[:MAX_STEP_KEY_LEN]: cls._clip_step_value(value)
                for key, value in list(item.items())[:MAX_STEP_KEYS]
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
                err = CompanionReviewerPlugin._check_jsonable(item, f"{path}[{i}]")
                if err:
                    return err
            return None
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    return f"{path} 的键必须是字符串: {key!r}"
                err = CompanionReviewerPlugin._check_jsonable(item, f"{path}.{key}")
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

    async def _iter_records(
        self, prefixes: Tuple[str, ...] = RECORD_PREFIXES
    ) -> Tuple[List[Tuple[str, Dict[str, Any]]], List[str]]:
        """列举侧车记录。

        返回 ``(records, failed_keys)``：列举失败抛 SdkError，由入口转成 Err；
        单条坏记录跳过、不回写，其 key 进 ``failed_keys`` 供调用方统计跳过量。

        存储接口只接单前缀、无多前缀 / 正则；按类型段分三个前缀各扫一次，合并
        去重。本插件只写三类型段 key，无旧版无类型段存量，不做公共前缀兜底。
        """
        seen: set[str] = set()
        keys: List[str] = []
        for prefix in prefixes:
            keys_r = await self.store.keys(prefix)
            if isinstance(keys_r, Err):
                raise SdkError(f"列举侧车记录失败: {keys_r.error}")
            for key in (keys_r.value or []):
                if key not in seen:
                    seen.add(key)
                    keys.append(key)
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
        kind = record.get("record_kind", "record")
        key = f"{RECORD_PREFIX}{kind}:{rid}"
        r = await self.store.set(key, record)
        if isinstance(r, Err):
            raise SdkError(f"写入侧车记录失败: {r.error}")

    async def _delete_record_by_key(self, key: str) -> None:
        r = await self.store.delete(key)
        if isinstance(r, Err):
            raise SdkError(f"删除侧车记录失败: {r.error}")

    # ── 生命周期 ──

    @lifecycle(id="startup")
    async def on_startup(self, **_):
        # 尊重宿主显式配置：配置显式关闭 store 时不强制打开；缺省 / 配置读取不到
        # 时兜底启用，避免启动显示 0 条、写入却报错。审校模块不依赖该存储。
        explicit = await self._explicit_store_enabled()
        if explicit is False:
            # 显式关闭 store：不强制开启，也不再列举扫描（审校入口不依赖该存储），
            # 避免关闭状态下列举失败被误报为启动错误。
            self.logger.warning("CompanionReviewer store disabled by explicit config")
            self.store.enabled = False
            return Ok({"status": "running", "records": 0})
        if not self.store.enabled:
            self.store.enabled = True
            self.logger.info("CompanionReviewer store force-enabled at startup")
        try:
            records, failed = await self._iter_records()
        except SdkError as exc:
            return Err(SdkError(f"启动读取侧车失败: {exc}"))
        # 历史无归属记录（早期记录没有 lanlan_name 字段）归到 legacy 桶：
        # 不进任何角色视图，仅允许删除 / 清理入口在作用域一致时兜底清理。
        migrated = 0
        async with self._rw_lock:
            for key, record in records:
                if self._is_legacy_record(record):
                    record["lanlan_name"] = LEGACY_LANLAN
                    record["updated_at"] = _now_iso()
                    try:
                        await self._set_record(record)
                        migrated += 1
                    except SdkError as mig_exc:
                        self.logger.warning("迁移 legacy 记录失败 key={}: {}", key, mig_exc)
        self.logger.info(
            "CompanionReviewer started, {} sidecar records ({} legacy migrated)",
            len(records), migrated,
        )
        return Ok({"status": "running", "records": len(records), "legacy_migrated": migrated})

    @staticmethod
    def _explicit_store_enabled_from_config(cfg: Any) -> Optional[bool]:
        """从有效配置取 ``plugin.store.enabled``；未显式配置返回 ``None``。"""
        if not isinstance(cfg, dict):
            return None
        plugin_cfg = cfg.get("plugin")
        store_cfg = plugin_cfg.get("store") if isinstance(plugin_cfg, dict) else None
        if isinstance(store_cfg, dict) and "enabled" in store_cfg:
            # 复用布尔解析：字符串 "false" / "0" 不能被当真值，避免显式关闭被忽略。
            return CompanionReviewerPlugin._check_bool(store_cfg["enabled"])
        return None

    async def _explicit_store_enabled(self) -> Optional[bool]:
        """读取有效配置中的显式 store 开关；读取异常按未显式配置处理。"""
        config = getattr(self, "config", None)
        if config is None:
            return None
        try:
            dump = getattr(config, "dump", None)
            if dump is None:
                return None
            cfg = dump()
            if inspect.isawaitable(cfg):
                cfg = await cfg
            return self._explicit_store_enabled_from_config(cfg)
        except Exception:  # noqa: BLE001 - 配置读取失败回退未显式配置
            return None

    @lifecycle(id="shutdown")
    def on_shutdown(self, **_):
        self.logger.info("CompanionReviewer shutdown")
        return Ok({"status": "shutdown"})

    # ── 入口：登记学习轨迹 ──

    @plugin_entry(
        id="record_trace",
        name="登记学习轨迹",
        description=(
            "登记一条认知形成过程（卡点、尝试、教训、总结）。过程信息存于插件侧车，"
            "不写入本体记忆条目；只记过程轨迹，不记用户偏好、事实本体条目。"
            "emotion 仅作标注、不参与保留决策；作用域三字段必填。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "anchor_kind": {"type": "string", "description": "关联的本体条目类型（自由标签，以本体为准）。"},
                "anchor_id": {"type": "string", "description": "关联的本体条目 id，格式以本体代码为准。"},
                "subject_kind": {"type": "string", "description": "作用域主体类型（私聊 / 群聊 / 主题），必填。"},
                "subject_id": {"type": "string", "description": "作用域主体 id，必填。"},
                "scope": {"type": "string", "description": "作用域标签，必填。"},
                "milestone": {"type": "boolean", "default": False, "description": "是否为里程碑事件；里程碑视为长期保留，TTL 到期也不被 prune 清理。"},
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
        host_lanlan, err = self._require_host_lanlan()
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
            "lanlan_name": host_lanlan,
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
            "只记缺口标记，不记用户偏好、事实本体条目。"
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
                "note": {"type": "string", "description": f"缺口位置摘要：哪一步含糊、跳步或未表态（≤{MAX_GAP_NOTE_LEN} 字）；禁止粘贴对话原话。"},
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
        host_lanlan, err = self._require_host_lanlan()
        if err:
            return Err(SdkError(err))
        note, err = self._check_str(note, "note", required=True, max_len=MAX_GAP_NOTE_LEN)
        if err:
            return Err(SdkError(err))
        ttl_dt, err = _parse_ttl(ttl_until)
        if err:
            return Err(SdkError(err))

        gap = {
            "gap_flag": True,
            "note": note,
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
            "lanlan_name": host_lanlan,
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
            "可调取新手态快照。只记阶段快照，不记用户偏好、事实本体条目。"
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
        host_lanlan, err = self._require_host_lanlan()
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
            "lanlan_name": host_lanlan,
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
                # 删旧列举失败不影响已落盘的新快照：扫描异常只记日志，仍返回 Ok；
                # 残留旧快照下次同阶段写入时再合并。读失败的坏记录不参与删旧匹配。
                try:
                    existing, failed = await self._iter_records()
                except SdkError as scan_exc:
                    self.logger.warning("快照删旧列举失败，新快照已保留: {}", scan_exc)
                    existing, failed = [], []
                if failed:
                    self.logger.debug("快照删旧跳过 {} 条读取失败记录", len(failed))
                for old_key, old in existing:
                    if (
                        old.get("anchor_kind") == record["anchor_kind"]
                        and old.get("anchor_id") == record["anchor_id"]
                        and old.get("record_kind") == "snapshot"
                        and old.get("subject_kind") == record["subject_kind"]
                        and old.get("subject_id") == record["subject_id"]
                        and old.get("scope") == record["scope"]
                        and self._lanlan_owned(old, record["lanlan_name"])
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
            "不含 steps；带分页上限，避免一次塞爆上下文。"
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
                "full": {"type": "boolean", "default": False, "description": "是否返回完整字段（含 steps）。"},
            },
            "required": ["subject_kind", "subject_id", "scope"],
        },
        llm_result_fields=["count", "records", "skipped"],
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
                # 按类型前缀列举三类型段 key；类型 / 作用域 / 阶段过滤在内存完成。
                existing, failed = await self._iter_records()
        except SdkError as exc:
            return Err(SdkError(str(exc)))

        filtered: List[Dict[str, Any]] = []
        current_lanlan = self._current_lanlan()
        for _, record in existing:
            if anchor_id and record.get("anchor_id") != anchor_id:
                continue
            if anchor_kind and record.get("anchor_kind") != anchor_kind:
                continue
            if record_kind and record.get("record_kind") != record_kind:
                continue
            # 角色隔离：只看当前角色名下记录；legacy 历史记录不进入任何角色视图。
            if not self._lanlan_owned(record, current_lanlan):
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
        return Ok({"count": len(filtered), "records": records, "skipped": len(failed)})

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
        metadata={"agent_hidden": True},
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
        rid = record_id.strip()
        try:
            async with self._rw_lock:
                # 按 record_id 在侧车记录里定位；列举失败
                # 属于存储故障，单条缺失才报“未找到”，二者不再混为一谈。
                # 读取失败的坏记录进 failed，随 skipped 透传，不再被静默吞掉。
                existing, failed = await self._iter_records()
                current_lanlan = self._current_lanlan()
                record: Optional[Dict[str, Any]] = None
                record_key: Optional[str] = None
                for key, item in existing:
                    if item.get("record_id") == rid:
                        record, record_key = item, key
                        break
                if record is None:
                    hint = f"（另有 {len(failed)} 条坏记录读取失败）" if failed else ""
                    return Err(SdkError(f"未找到记录{hint}"))
                scope_ok = (
                    record.get("subject_kind") == scope_fields["subject_kind"]
                    and record.get("subject_id") == scope_fields["subject_id"]
                    and record.get("scope") == scope_fields["scope"]
                )
                owned = self._lanlan_owned(record, current_lanlan)
                if not (scope_ok and (owned or self._is_legacy_record(record))):
                    # 作用域 / 角色不符与记录不存在返回同一文案，避免被用来探测其他主体 id 是否存在。
                    return Err(SdkError("未找到记录"))
                deleted = await self.store.delete(record_key)
                if isinstance(deleted, Err):
                    return Err(SdkError(f"删除失败: {deleted.error}"))
        except SdkError as exc:
            return Err(SdkError(str(exc)))
        return Ok({"deleted": rid, "skipped": len(failed)})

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
        metadata={"agent_hidden": True},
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
                # 读取失败的坏记录进 failed，随 skipped 透传：隐私清理入口
                # 不能把读不到的记录既不删也不报。
                existing, failed = await self._iter_records()
                current_lanlan = self._current_lanlan()
                targets = [
                    (key, record) for key, record in existing
                    if record.get("anchor_kind") == anchor_kind.strip()
                    and record.get("anchor_id") == anchor_id.strip()
                    and record.get("subject_kind") == scope_fields["subject_kind"]
                    and record.get("subject_id") == scope_fields["subject_id"]
                    and record.get("scope") == scope_fields["scope"]
                    and (self._lanlan_owned(record, current_lanlan) or self._is_legacy_record(record))
                ]
                purged = 0
                skipped = len(failed)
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

        prune 是后台定时器，不在入口角色 scope 内、没有当前角色可绑，按记录
        自身 ``lanlan_name`` 归属做全局过期回收，只回计数、不返回记录内容；
        角色间的可见 / 可删隔离由 list_records / delete_record / purge_anchor 保证。
        """
        try:
            existing, _ = await self._iter_records()
            now = datetime.now(timezone.utc)
            removed = 0
            skipped = 0
            for key, record in existing:
                try:
                    block = (
                        record.get("process_trace")
                        or record.get("remember_gap")
                        or record.get("stage_snapshot")
                    )
                    # retained=True（里程碑 / 长期保留）不参与 TTL 清理。
                    if isinstance(block, dict) and block.get("retained"):
                        continue
                    ttl = self._record_ttl(record)
                    if ttl is None:
                        continue
                    expires_at, parse_err = _parse_ttl(ttl)
                    if parse_err or expires_at is None:
                        # 坏 TTL 长期保留在库里，每轮只打 debug，避免每小时刷 warning。
                        self.logger.debug("跳过坏 TTL 侧车记录 key={}: {}", key, parse_err)
                        skipped += 1
                        continue
                    if expires_at < now:
                        # 单条删除失败只记日志并继续，不中断整轮清理。
                        try:
                            await self._delete_record_by_key(key)
                            removed += 1
                        except SdkError as del_exc:
                            self.logger.warning("删除过期记录失败 key={}: {}", key, del_exc)
                            skipped += 1
                except Exception as exc:  # noqa: BLE001 - 单条坏记录隔离
                    self.logger.warning("跳过坏侧车记录 key={}: {}", key, exc)
                    skipped += 1
                    continue
        except SdkError as exc:
            return Err(SdkError(str(exc)))
        if removed > 0:
            self.logger.info("Prune expired sidecar records: removed={}", removed)
        return Ok({"removed": removed, "skipped": skipped})

    # ── B. 只读审校层 ──

    def _persona_to_card(self, persona: Any) -> Dict[str, Any]:
        """把本体 private persona 快照投影成审校层角色卡 dict。

        每个 section 的 ``entity`` 作为键，其 entries 文本拼接为值；另聚合一份
        全量条目文本到 ``persona`` 键，保证基线 persona 项可检出。只读投影，不回写。
        """
        sections = getattr(persona, "sections", None) or []
        card: Dict[str, Any] = {}
        all_entries: List[str] = []
        for section in sections:
            entity = getattr(section, "entity", None)
            entries = getattr(section, "entries", None) or []
            texts: List[str] = []
            for entry in entries[:PERSONA_MAX_ENTRIES]:
                text = getattr(entry, "text", None)
                if isinstance(text, str) and text.strip():
                    texts.append(text.strip()[:PERSONA_ENTRY_LEN])
            if isinstance(entity, str) and entity.strip() and texts:
                card[entity.strip()] = "；".join(texts)
                all_entries.extend(texts)
        if all_entries:
            card["persona"] = "；".join(all_entries)[:MAX_TEXT_LEN]
        return card

    def _memory_client(self) -> MemoryClient:
        """构造 MemoryClient；抽出成方法便于测试替换假实现。"""
        return MemoryClient(self.ctx)

    async def _load_persona_card(
        self, character_name: Any
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """通过 MemoryClient 自读本角色 private persona，投影成角色卡。

        仅本轮内存使用，不落盘、不存副本；读取失败转结构化 Err，不抛原生异常。
        """
        if not isinstance(character_name, str) or not character_name.strip():
            return None, "未提供 character_card，且缺少 character_name，无法自读角色卡"
        name = character_name.strip()
        try:
            target = MemoryTarget.private(name)
            client = self._memory_client()
            result = await client.get_persona(target=target)
        except SdkError as exc:
            return None, f"读取角色卡失败: {exc}"
        if isinstance(result, Err):
            return None, f"读取角色卡失败: {result.error}"
        card = self._persona_to_card(result.value)
        if not card:
            return None, "角色卡为空：本体未返回可审校的 persona 条目"
        return card, None

    def _resolve_review_target(
        self, character_name: Any
    ) -> Tuple[Optional[str], bool, Optional[str]]:
        """解析审校目标角色名。

        返回 ``(target_name, name_from_caller, err)``：

        - 宿主角色已知时，显式传入的角色名与宿主角色归一化不一致即拒绝，防止读其他角色 persona / 混审；
        - 宿主角色未知时才允许显式传入，结果标注「角色名来自调用方」；
        - 未传角色名时用宿主角色兜底；宿主未知且未显式传入则报错。
        """
        host_raw = self._raw_host_lanlan()
        host_norm = self._norm_lanlan(host_raw)
        explicit = character_name.strip() if isinstance(character_name, str) and character_name.strip() else None

        if explicit is not None:
            explicit_norm = self._norm_lanlan(explicit)
            if host_raw is not None:
                if explicit_norm != host_norm:
                    return None, False, "传入的角色名与当前宿主角色不一致，无法审校其他角色"
                return host_raw, False, None
            return explicit, True, None

        if host_raw is None:
            return None, False, "缺少 character_name：宿主上下文未注入角色，且未显式传入。"
        return host_raw, False, None

    async def _resolve_card(
        self, character_card: Any, target_name: Any
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """优先沿用调用方传入的角色卡；未传时按目标角色名自读本体 persona。

        ``character_card`` 仅接受 ``None``（未传）或 dict；字符串 / 数组等类型
        直接返回类型错误，不再静默当作未传而转自读。
        """
        if character_card is None:
            return await self._load_persona_card(target_name)
        if isinstance(character_card, dict):
            return character_card, None
        return None, "character_card 必须是对象（字典），不能是字符串 / 数组"

    @staticmethod
    def _role_label(role: Any) -> Optional[str]:
        """把宿主 / SDK 角色标签归一化为 user / character；其余返回 None。

        非字符串（list / dict / 数字等）直接跳过，避免不可哈希值触发
        ``TypeError``，入口返回结构化 Err 而非原生异常。
        """
        if not isinstance(role, str):
            return None
        if role in _ROLE_USER:
            return "user"
        if role in _ROLE_CHARACTER:
            return "character"
        return None

    @classmethod
    def _card_field_present(cls, card: Dict[str, Any], field: str) -> bool:
        """宽松匹配角色卡基线项；键名做中英文别名，任一非空值即视为存在。

        顶层键与嵌套一层 dict 内的别名都参与匹配（如 ``profile.persona``）。
        """
        aliases = BASELINE_ALIASES[field]

        def _hit(value: Any) -> bool:
            return (isinstance(value, str) and bool(value.strip())) or (
                isinstance(value, (list, dict)) and bool(value)
            )

        for key, value in card.items():
            if key in aliases and _hit(value):
                return True
            if isinstance(value, dict):
                for nested_key, nested_value in value.items():
                    if nested_key in aliases and _hit(nested_value):
                        return True
        return False

    def _review_baseline_gaps(self, card: Dict[str, Any]) -> List[str]:
        return [field for field in BASELINE_ALIASES if not self._card_field_present(card, field)]

    @classmethod
    def _review_turns(cls, dialogue: Any) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        """规整最近对话轮次；结构非法返回错误说明。

        先裁剪到轮次上限再逐项校验；宿主角色标签归一化为 user / character，
        未知角色与空文本轮次跳过，不导致整轮审校失败。
        """
        if not isinstance(dialogue, list):
            return None, "recent_dialogue 必须是数组"
        recent = dialogue[-REVIEW_MAX_TURNS:]
        turns: List[Dict[str, Any]] = []
        for i, turn in enumerate(recent):
            if not isinstance(turn, dict):
                return None, f"第 {len(dialogue) - len(recent) + i} 轮必须是对象"
            role = cls._role_label(turn.get("role"))
            if role is None:
                continue
            content = turn.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            raw_turn = turn.get("turn")
            # 轮次序号只接受整数 / 浮点（排除 bool）；其余类型一律置 None，
            # 避免大嵌套对象原样回显撑大返回内容。
            turn_no: Optional[float] = None
            if isinstance(raw_turn, (int, float)) and not isinstance(raw_turn, bool):
                turn_no = raw_turn
            turns.append({
                "role": role,
                "turn": turn_no,
                "content": content.strip()[:REVIEW_MAX_TEXT],
            })
        return turns, None

    @staticmethod
    def _rule_view(rid: str) -> Dict[str, Any]:
        """规则骨架视图：把规则元数据（标题 / 依据 / 检查点 / 信号 / 提示）一并透出，
        让调用方只看到规则号也能知道该规则查什么；语义结论仍由本体给出。"""
        meta = REVIEW_RULES[rid]
        return {
            "rule": rid,
            "group": meta["group"],
            "title": meta["title"],
            "basis": meta["basis"],
            "checkpoint": meta["checkpoint"],
            "signals": meta["signals"],
            "hint": meta["hint"],
        }

    def _review_findings(
        self, findings: Any
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """规整本体回填的逐条结论；非法项记入 issues，未覆盖规则补骨架。

        共情 / 真实需求 / 共同体判断由本体给出；插件不生成语义结论，只做规则
        匹配、状态校验、证据 / 提示非空检查与长度裁剪。
        """
        valid: List[Dict[str, Any]] = []
        issues: List[Dict[str, Any]] = []
        seen: set[str] = set()
        if findings is None or findings == []:
            # 未回填（含空数组）：返回全规则骨架，status 留空待本体判断。
            for rid in REVIEW_RULES:
                valid.append(self._rule_view(rid) | {"status": None, "evidence": "", "note": ""})
            return valid, issues

        if not isinstance(findings, list):
            return [], [{"index": -1, "reason": "findings 必须是数组"}]

        for idx, finding in enumerate(findings):
            if idx >= REVIEW_MAX_FINDINGS:
                issues.append({"index": idx, "reason": f"findings 条数超出上限（≤{REVIEW_MAX_FINDINGS}）"})
                continue
            if not isinstance(finding, dict):
                issues.append({"index": idx, "reason": "finding 必须是对象"})
                continue
            rid = finding.get("rule")
            if not isinstance(rid, str):
                issues.append({"index": idx, "reason": "rule 必须是 R1–R14 字符串"})
                continue
            if rid not in REVIEW_RULES:
                issues.append({"index": idx, "reason": f"未知规则 {rid!r}"})
                continue
            if rid in seen:
                issues.append({"index": idx, "reason": f"规则 {rid!r} 重复提交，只保留第一条"})
                continue
            status = finding.get("status")
            if status not in REVIEW_STATUS:
                issues.append({"index": idx, "reason": f"status 必须是 {REVIEW_STATUS}"})
                continue
            evidence = finding.get("evidence")
            note = finding.get("note")
            if not isinstance(evidence, str) or not evidence.strip():
                issues.append({"index": idx, "reason": "evidence 必须引用对话原文片段"})
                continue
            if not isinstance(note, str) or not note.strip():
                issues.append({"index": idx, "reason": "note 必须给出给本体的参考提示"})
                continue
            valid.append({
                **self._rule_view(rid),
                "status": status,
                "evidence": evidence.strip()[:REVIEW_MAX_TEXT],
                "note": note.strip()[:REVIEW_MAX_TEXT],
            })
            seen.add(rid)

        covered = {item["rule"] for item in valid}
        for rid in REVIEW_RULES:
            if rid not in covered:
                valid.append(self._rule_view(rid) | {"status": None, "evidence": "", "note": ""})
        return valid, issues

    @staticmethod
    def _review_summary(
        gaps: List[str], findings: List[Dict[str, Any]], focus: Any
    ) -> str:
        caution = sum(1 for f in findings if f["status"] == "caution")
        drift = sum(1 for f in findings if f["status"] == "drift")
        pending = sum(1 for f in findings if f["status"] is None)
        parts: List[str] = []
        if isinstance(focus, str) and focus.strip():
            parts.append(f"聚焦：{focus.strip()[:REVIEW_MAX_TEXT]}")
        if pending:
            parts.append(
                f"已判断 {len(findings) - pending} 条规则；存疑 {caution}、偏移 {drift}；"
                f"未判断 {pending} 条（待本体回填）。"
            )
        else:
            parts.append(f"已判断 {len(findings)} 条规则；存疑 {caution}、偏移 {drift}。")
        if gaps:
            parts.append(f"角色卡缺基线项：{', '.join(gaps)}（未代填，影响对应规则判断）。")
        return " ".join(parts)

    def _run_review(
        self,
        character_card: Any,
        dialogue: Any,
        findings: Any,
        focus: Any,
    ) -> "Ok[Dict[str, Any]] | Err[SdkError]":
        """角色卡 + 对话 → 结构化审校意见；两个审校入口共用同一套规则骨架。"""
        if not isinstance(character_card, dict):
            return Err(SdkError("character_card 必须是对象"))
        if len(character_card) > MAX_CARD_KEYS:
            return Err(SdkError(f"character_card 顶层键超出上限（≤{MAX_CARD_KEYS}）"))

        baseline_gaps = self._review_baseline_gaps(character_card)

        turns, err = self._review_turns(dialogue)
        if err:
            return Err(SdkError(err))

        findings_out, issues = self._review_findings(findings)

        summary = self._review_summary(baseline_gaps, findings_out, focus)
        return Ok({
            "summary": summary,
            "baseline_gaps": baseline_gaps,
            "dialogue": turns,
            "findings": findings_out,
            "issues": issues,
            "disclaimer": REVIEW_DISCLAIMER,
        })

    @plugin_entry(
        id="review_dialogue",
        name="角色表现审校",
        description=(
            "只读审校：对照角色卡与最近对话，按 R1–R14 检查守界（初心、边界、诉求、"
            "弧线）与共鸣（共同体、旧细节、情绪承接、勇气回音）。只输出参考意见，"
            "不回写角色卡、不回填记忆、不存对话副本、不改写回复；审校结论不进存储。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "character_card": {"type": "object", "description": "可选：本体角色卡（性格底色、核心诉求、出发点、偏好、边界、关系定位、既有轨迹）；不传时按 character_name 自读本体 private persona。"},
                "character_name": {"type": "string", "description": "可选：自读角色卡所用的角色名（lanlan_name）；未传 character_card 时必填。"},
                "recent_dialogue": {"type": "array", "items": {"type": "object"}, "description": "最近若干轮：{ role: user|character, turn: n, content }；仅本轮内存使用，不落盘。"},
                "findings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "rule": {"type": "string", "enum": list(REVIEW_RULES.keys())},
                            "status": {"type": "string", "enum": list(REVIEW_STATUS)},
                            "evidence": {"type": "string"},
                            "note": {"type": "string"},
                        },
                    },
                    "description": "可选：本体已判断的逐条结论 { rule, status, evidence, note }；不传则返回规则骨架。",
                },
                "focus": {"type": "string", "description": "可选：本次复盘聚焦点。"},
            },
            "required": ["recent_dialogue"],
        },
        llm_result_fields=["summary", "baseline_gaps", "dialogue", "findings", "issues", "disclaimer"],
    )
    async def review_dialogue(
        self,
        character_card: Any = None,
        recent_dialogue: Any = None,
        findings: Any = None,
        focus: Any = None,
        character_name: Any = None,
        **_,
    ):
        if character_name is not None and not isinstance(character_name, str):
            return Err(SdkError("character_name 必须是字符串"))
        target_name, name_from_caller, err = self._resolve_review_target(character_name)
        if err:
            return Err(SdkError(err))
        card, err = await self._resolve_card(character_card, target_name)
        if err:
            return Err(SdkError(err))
        result = self._run_review(card, recent_dialogue, findings, focus)
        if result.is_ok() and name_from_caller:
            result.value["issues"].append(
                {"index": -1, "reason": "角色名来自调用方（宿主上下文未注入角色）。"}
            )
        return result

    @plugin_entry(
        id="review_recent",
        name="审校最近对话",
        description=(
            "只读审校：直接读取宿主最近对话，对照角色卡按 R1–R14 检查守界与共鸣。"
            "读到的对话只在本轮内存使用，不回写角色卡、不回填记忆、不存对话副本、"
            "不改写回复；审校结论不进存储。宿主未提供会话读取能力时返回 Err，可退回 "
            "review_dialogue 由本体传入对话。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "character_card": {"type": "object", "description": "可选：本体角色卡（性格底色、核心诉求、出发点、偏好、边界、关系定位、既有轨迹）；不传时按 character_name 自读本体 private persona。"},
                "max_turns": {"type": "integer", "default": REVIEW_MAX_TURNS, "description": "最多保留的对话轮次（1–20）。"},
                "character_name": {"type": "string", "description": "可选：角色名（lanlan_name），既用于按记录过滤对话，也用于未传 character_card 时自读本体 persona；不传则不过滤且需传入角色卡。"},
                "findings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "rule": {"type": "string", "enum": list(REVIEW_RULES.keys())},
                            "status": {"type": "string", "enum": list(REVIEW_STATUS)},
                            "evidence": {"type": "string"},
                            "note": {"type": "string"},
                        },
                    },
                    "description": "可选：本体已判断的逐条结论 { rule, status, evidence, note }；不传则返回规则骨架。",
                },
                "focus": {"type": "string", "description": "可选：本次复盘聚焦点。"},
            },
            "required": [],
        },
        llm_result_fields=["summary", "baseline_gaps", "dialogue", "findings", "issues", "disclaimer"],
    )
    async def review_recent(
        self,
        character_card: Any = None,
        max_turns: Any = REVIEW_MAX_TURNS,
        character_name: Any = None,
        findings: Any = None,
        focus: Any = None,
        **_,
    ):
        ctx = getattr(self, "ctx", None)
        bus = getattr(ctx, "bus", None) if ctx is not None else None
        conversations = getattr(bus, "conversations", None) if bus is not None else None
        conversations_v2 = getattr(bus, "conversations_v2", None) if bus is not None else None
        if conversations is None and conversations_v2 is None:
            return Err(SdkError("当前宿主未提供会话读取能力，请改用 review_dialogue 传入对话"))
        try:
            max_turns = int(max_turns)
        except (TypeError, ValueError):
            return Err(SdkError("max_turns 必须是整数"))
        max_turns = max(1, min(max_turns, REVIEW_MAX_TURNS))

        if character_name is not None and not isinstance(character_name, str):
            return Err(SdkError("character_name 必须是字符串"))
        target_name, name_from_caller, err = self._resolve_review_target(character_name)
        if err:
            return Err(SdkError(err))

        # 角色卡：优先沿用调用方传入；未传时按目标角色名自读本体 private persona。
        card, card_err = await self._resolve_card(character_card, target_name)
        if card_err:
            return Err(SdkError(card_err))

        # 先多取一些再过滤：未知角色 / 空文本 / 其他角色会被丢弃，避免有效轮数
        # 明显少于请求值；最后仍截取最近 max_turns 轮。
        fetch_count = min(max_turns * 3, REVIEW_MAX_TURNS * 3)

        # 优先 v2 总线：服务端按 character 过滤 + 排序；不可用 / 报错回退旧面内存筛。
        records: List[Any] = []
        used_v2 = False
        if conversations_v2 is not None:
            try:
                v2_records = conversations_v2.get(
                    character=target_name, max_count=fetch_count, order="asc"
                )
                if inspect.isawaitable(v2_records):
                    v2_records = await v2_records
                records = list(v2_records)
                used_v2 = True
            except Exception:  # noqa: BLE001 - v2 不可用回退旧面
                records = []
        if not records and conversations is not None:
            try:
                records = conversations.get(max_count=fetch_count)
                if inspect.isawaitable(records):
                    records = await records
            except Exception as exc:  # noqa: BLE001 - 读取失败转明确 Err
                return Err(SdkError(f"读取最近对话失败: {exc}"))
        if isinstance(records, Ok):
            records = records.value
        if isinstance(records, Err):
            return Err(SdkError(f"读取最近对话失败: {records.error}"))
        records = list(records or [])

        target_norm = self._norm_lanlan(target_name)
        total_records = len(records)
        collected: List[Tuple[Optional[float], str, str]] = []
        for record in records:
            # 角色归属：v2 服务端已过滤，旧面 / 兜底仍按归一化角色名筛。
            record_name = getattr(record, "character", None) or getattr(record, "lanlan_name", None)
            if target_name is not None and (
                not isinstance(record_name, str) or self._norm_lanlan(record_name) != target_norm
            ):
                continue
            raw_role = (
                getattr(record, "role", None)
                or getattr(record, "turn_type", None)
                or getattr(record, "type", None)
            )
            role = self._role_label(raw_role)
            content = getattr(record, "text", None) or getattr(record, "content", None)
            if role is None or not isinstance(content, str) or not content.strip():
                continue
            raw_ts = getattr(record, "observed_at", None) or getattr(record, "timestamp", None)
            ts = raw_ts if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) else None
            collected.append((ts, role, content.strip()))

        # 下位替代：总线无排序参数，插件侧按时间戳正序（旧→新，缺时间戳排末尾），
        # 取最近 max_turns 轮。记录无真实序号，turn 恒为 null。
        collected.sort(
            key=lambda item: (item[0] is None, item[0] if item[0] is not None else float("-inf"))
        )
        recent = collected[-max_turns:]
        dialogue = [{"role": role, "turn": None, "content": content} for _, role, content in recent]
        result = self._run_review(card, dialogue, findings, focus)
        if result.is_ok():
            issues = result.value["issues"]
            if name_from_caller:
                issues.append({"index": -1, "reason": "角色名来自调用方（宿主上下文未注入角色）。"})
            if not recent:
                if total_records == 0:
                    reason = "总线当前无对话记录；可改用 review_dialogue 由本体传入对话。"
                else:
                    reason = f"{total_records} 条记录经角色名 / 角色标签 / 空文本过滤后，无可审校轮次。"
                issues.append({"index": -1, "reason": reason})
            elif not used_v2 and total_records > fetch_count:
                issues.append(
                    {"index": -1, "reason": "仅读取最近窗口记录，目标角色对话可能被其他角色挤出窗口；建议用 v2 总线按角色过滤或改用 review_dialogue。"}
                )
        return result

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
