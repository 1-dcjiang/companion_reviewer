# 记忆护栏插件（memory_guardrails）

面向 N.E.K.O. 本体记忆内核的**侧车（sidecar）记录层**。参照官方 SDK v2 编写，
只承载三项本体未显式覆盖的增量：**学习轨迹（process_trace）**、**复述缺口（gap）**、
**阶段双快照（stage_snapshot）**。

## 一、定位与边界（撞车规避）

本插件刻意**不重造**本体内核已覆盖的能力，避免字段与流程撞车：

| 本插件不做 | 归属本体 |
| --- | --- |
| 三态反馈（确认 / 否定 / 模糊） | 本体反馈链路 |
| 证据 / 置信打分、衰减、封顶 | 本体 evidence 模型 |
| 精炼合并、归档、去重 | 本体反思 / 合成链路 |
| 作用域（私聊 / 群聊 / 主题）隔离 | 本体 scopes |
| 召回分桶、来源标记 | 本体召回与持久化 |

**写入边界（已回读本体代码核实）：**

1. **不写本体条目**：本插件只读写自己的 PluginStore（SQLite KV），不调用本体
   fact / reflection / persona 的写入口，也不向本体条目挂附加字段。本体条目按
   **显式字段白名单**构造，未知附加键会被**静默丢弃**（不抛错、不拒绝），挂上去
   也留不住。
2. **关联只存 id**：侧车记录与本体条目之间只存本体条目 id（`anchor_id`），不复制
   条目正文；条目的真实 id 格式以本体代码为准，插件不写死前缀。
3. **字段不撞名**：不新建 `feedback_state` / `confidence` / `anchor_links` 等
   内核字段。
4. **只读参考**：需要参考本体记忆时只读 `bus.memory` 快照；旧的高层 MemoryClient
   与 `ctx.query_memory` 已废弃，不要使用。

## 二、目录结构

```
memory_guardrails/
├── plugin.toml      # 插件清单（SDK v2）
├── __init__.py      # 入口类 MemoryGuardrailsPlugin
└── README.md        # 本说明
```

安装：把整个目录拷贝到本体仓库的 `plugin/plugins/memory_guardrails/`，
清单 `entry` 已对应为 `plugin.plugins.memory_guardrails:MemoryGuardrailsPlugin`。

## 三、对外入口（plugin_entry）

| 入口 id | 作用 |
| --- | --- |
| `record_trace` | 登记一条学习轨迹（卡点、尝试、教训、总结、里程碑、情绪、TTL）。 |
| `record_gap` | 登记一条复述缺口（含糊 / 跳步 / 未表态），附触发证据。 |
| `record_snapshot` | 登记新手态 / 成熟态快照；同锚点同阶段只留最新，早期态不被覆盖。 |
| `list_records` | 按 `anchor_id` / `kind` / `stage` 筛选侧车记录。 |

定时任务：`prune_expired`（默认 3600s）清理已过 TTL 且未保留全轨迹的过程记录；
快照与缺口不自动过期。

## 四、侧车记录 schema（存于插件自有存储）

```json
{
  "record_id": "由插件生成的短 id",
  "anchor_kind": "fact | reflection | persona_entry",
  "anchor_id": "本体条目 id（格式以本体为准）",
  "kind": "trace | gap | snapshot",
  "process_trace": {
    "milestone": false,
    "emotion": null,
    "steps": [],
    "summary": "",
    "ttl_until": null,
    "retained": true
  },
  "gap": {
    "gap_flag": true,
    "gap_note": "哪一步含糊 / 跳步 / 未表态",
    "evidence": "触发判断的原话或上下文片段",
    "detected_at": "ISO 8601"
  },
  "stage_snapshot": {
    "stage": "novice | expert",
    "summary": "该阶段认知表征",
    "snapshot_at": "ISO 8601",
    "anchors": []
  },
  "created_at": "ISO 8601",
  "updated_at": "ISO 8601"
}
```

> `anchor_kind`、`stage` 取值为示例；接入当前代码前需按本体真实存储结构复核，
> 不在插件代码里写死枚举或 id 前缀。

## 五、接入前待在当前代码复核的项

以下来自本体撞车判定表，未在当前主仓定位到对应常量 / 路由，落地联调前需重新核实：

- 证据强化封顶常量（名称、取值、读写位置）。
- 长期记忆同步导出白名单，`supersedes` / `superseded_by` / `covered_fact_ids` 等
  字段，以及同步导出允许的状态集合。
- 归档入口（archive_reflection 流程）与禁止就地写 `archived` 的约束。
- 内部写入口（`/scoped_facts` 或等价路由）实际接收字段白名单与 handler 拷贝逻辑。
- 反思抑制（`is_permanently_suppressed`）的排除调用点与读取新路径的过滤。
- 召回池 tier 的全部取值、本体条目 id 的真实格式与前缀。

## 六、验证状态

- 入口 `__init__.py` 已通过 `python -m py_compile` 语法检查。
- 尚未在本体宿主内做端到端联调；入口签名、存储键与生命周期以 SDK v2 指南和
  `plugin/sdk` 导出为准。
