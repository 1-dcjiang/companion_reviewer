# 记忆护栏插件（memory_guardrails）

面向 N.E.K.O. 本体记忆内核的**侧车（sidecar）记录层**。参照官方 SDK v2 编写，
只承载三项本体未显式覆盖的增量：**学习轨迹（process_trace）**、**复述缺口
（remember_gap）**、**阶段双快照（stage_snapshot）**。

## 一、定位与边界（撞车规避）

本插件刻意**不重造**本体内核已覆盖的能力：

| 本插件不做 | 归属本体 |
| --- | --- |
| 三态反馈（确认 / 否定 / 模糊） | 本体反馈链路 |
| 证据 / 置信打分、衰减、封顶 | 本体 evidence 模型 |
| 精炼合并、归档、去重 | 本体反思 / 合成链路 |
| 召回分桶、来源标记 | 本体召回与持久化 |

**写入边界（主要路径已回读本体代码核实）：**

1. **不写本体条目**：本插件只读写自己的 PluginStore（SQLite KV），不调用本体
   fact / reflection / persona 的写入口，也不向本体条目挂附加字段。本体条目按
   显式字段白名单构造，未知附加键不进入条目结构。
2. **关联只存 id**：侧车记录与本体条目之间只存本体条目 id（`anchor_id`），不复制
   条目正文；条目的真实 id 格式以本体代码为准，插件不写死前缀。
3. **字段不撞名**：不新建 `feedback_state` / `confidence` / `anchor_links` 等
   内核字段；记录类型用 `record_kind`，避免与 SDK 适配层的 `kind` 同名不同义。
4. **只读参考**：需要参考本体记忆时只读 `bus.memory` 快照；不绕本体写入口去改
   本体存储。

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
| `record_trace` | 登记学习轨迹（卡点、尝试、教训、里程碑、情绪标注、TTL）。 |
| `record_gap` | 登记复述缺口（含糊 / 跳步 / 未表态），附触发片段；可选 TTL。 |
| `record_snapshot` | 登记新手态 / 成熟态快照；同锚点同阶段只留最新，早期态不被覆盖。 |
| `list_records` | 按锚点 / 类型 / 阶段 / **作用域**筛选；带分页与摘要投影，默认不含原话。 |
| `delete_record` | 按 record_id 删除单条侧车记录。 |
| `purge_anchor` | 清空某锚点（anchor_kind + anchor_id）名下全部侧车记录。 |

定时任务：`prune_expired`（默认 3600s）清理到 TTL 的 trace / gap / snapshot；
坏记录逐条隔离，不影响其余记录。

## 四、侧车记录 schema（存于插件自有存储）

每条记录一个 key（`rec:<record_id>`），不做整表重写：

```json
{
  "record_id": "由插件生成的短 id",
  "anchor_kind": "自由标签，不写死枚举",
  "anchor_id": "本体条目 id（格式以本体为准）",
  "record_kind": "trace | gap | snapshot",
  "subject_kind": "作用域主体类型（私聊 / 群聊 / 主题）",
  "subject_id": "作用域主体 id",
  "scope": "作用域标签",
  "process_trace": {
    "milestone": false,
    "emotion": null,
    "steps": [],
    "summary": "",
    "ttl_until": null,
    "retained": true
  },
  "remember_gap": {
    "gap_flag": true,
    "note": "哪一步含糊 / 跳步 / 未表态",
    "source": "触发判断的原话或上下文片段",
    "detected_at": "ISO 8601",
    "ttl_until": null
  },
  "stage_snapshot": {
    "stage": "novice | expert",
    "summary": "该阶段认知表征",
    "snapshot_at": "ISO 8601",
    "anchors": [],
    "ttl_until": null
  },
  "created_at": "ISO 8601",
  "updated_at": "ISO 8601"
}
```

**作用域（S5）**：写入时带上 `subject_kind` / `subject_id` / `scope` 三个平铺
字段；`list_records` 必须按作用域过滤，避免群聊里写下的缺口和原话在私聊被查出
返给 LLM。锚点类型、阶段取值为示例，接入当前代码前按本体真实结构复核。

## 五、数据可靠性说明

- **读失败不清空（S1）**：列举 / 读取失败时入口返回 `Err`，不降级成空列表再覆盖
  写回；单条坏记录跳过且不回写。
- **读改写互斥（S2）**：写入口与列举在 `asyncio.Lock` 临界区内完成；每条记录独立
  存储键，prune 基于列举结果逐条删除，不整表重写，避免后写覆盖先写。
- **TTL 规范化（S6）**：写入时校验 TTL，naive 时间按 UTC 处理，非法值返回 `Err`；
  prune 对坏 TTL 记录隔离处理。
- **查询分页（S8）**：`limit` 默认 50、上限 50；`full=false` 时只返回摘要投影，
  不含 `steps` / `source` 原话。

## 六、接入前待在当前代码复核的项

以下来自本体撞车 / 深审清单，未在当前主仓定位到对应常量 / 路由，落地联调前需
重新核实：

- 证据强化封顶常量（名称、取值、读写位置）。
- 长期记忆同步导出白名单，`supersedes` / `superseded_by` / `covered_fact_ids` 等
  字段，以及同步导出允许的状态集合。
- 归档入口（archive_reflection 流程）与禁止就地写 `archived` 的约束。
- 内部写入口（`/scoped_facts` 或等价路由）实际接收字段白名单与 handler 拷贝逻辑。
- 反思抑制（`is_permanently_suppressed`）的排除调用点与读取新路径的过滤。
- 召回池 tier 的全部取值、本体条目 id 的真实格式与前缀。
- 本体是否提供按 id 查条目的通道（侧车锚点存在性校验目前未做）。

## 七、验证状态

- 入口 `__init__.py` 已通过 `python -m py_compile` 语法检查，并在仓库 `.venv`
  完成真实导入：类加载、装饰器注册无误（2 生命周期、7 入口、1 定时器）。
- 尚未在本体宿主内做端到端联调；锚点存在性校验、本体状态联动（条目被合并 / 归档 /
  抑制后侧车孤儿清理）留待接入通道后补充。
