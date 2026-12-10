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

**写入边界（可核实部分）：**

1. **不写本体条目**：本插件只读写自己的 PluginStore（KV 存储），不调用本体
   fact / reflection / persona 的写入口，也不向本体条目挂附加字段。
2. **关联只存 id**：侧车记录与本体条目之间只存本体条目 id（`anchor_id`），
   不复制条目正文；条目的真实 id 格式以本体代码为准，插件不写死前缀。
3. **字段不撞名**：不新建 `feedback_state` / `confidence` / `anchor_links` 等
   内核字段；记录类型用 `record_kind`，避免与 SDK 适配层的 `kind` 同名不同义。

> 说明：本体条目构造时是否做字段白名单、未知键是静默丢弃还是拒绝，属于宿主侧
> 行为，本插件不依赖该行为做写入；需要在联调前对照当前本体代码核实。

## 二、目录结构

```
memory_guardrails/
├── plugin.toml          # 插件清单（SDK v2）
├── __init__.py          # 入口类 MemoryGuardrailsPlugin
├── README.md            # 本说明
├── pytest.ini            # pytest 配置（asyncio_mode=auto）
├── .gitignore
└── tests/
    └── test_guardrails.py   # 确定性单元测试
```

安装：把整个目录拷贝到本体仓库的 `plugin/plugins/memory_guardrails/`，
清单 `entry` 已对应为 `plugin.plugins.memory_guardrails:MemoryGuardrailsPlugin`。

## 三、对外入口（plugin_entry）

共 **6 个**业务入口，另注册 1 个定时器：

| 入口 id | 作用 |
| --- | --- |
| `record_trace` | 登记学习轨迹（卡点、尝试、教训、里程碑、情绪标注、TTL）。 |
| `record_gap` | 登记复述缺口（含糊 / 跳步 / 未表态），附触发片段；可选 TTL。 |
| `record_snapshot` | 登记新手态 / 成熟态快照；同锚点 + 同作用域 + 同阶段只留最新。 |
| `list_records` | 按锚点 / 类型 / 阶段筛选；作用域三字段必填、等值过滤；带分页与摘要投影，默认不含原话。 |
| `delete_record` | 按 record_id 删除单条侧车记录；需核对作用域，跨域拒绝。 |
| `purge_anchor` | 清空某锚点（anchor_kind + anchor_id + 作用域）名下侧车记录。 |

定时任务：`prune_expired`（默认 3600s）清理到 TTL 的 trace / gap / snapshot；
单条坏记录隔离，单条删除失败只记日志并继续，不中断整轮清理。定时器随插件
进程生命周期调度：插件被启动后自动运行，插件停止时随之停止。

生命周期：`startup`（启动兜底打开存储并计数）、`shutdown`。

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

### 作用域规则（隐私隔离）

- **写入必填**：`subject_kind` / `subject_id` / `scope` 三个平铺字段均为非空
  字符串，缺任一返回 `Err`。
- **查询必填、严格等值**：`list_records` 同样要求三字段，缺任一返回 `Err`，
  不再静默返回 `count: 0` 的空结果；三字段都按等值过滤，杜绝只传 `scope` 时
  私聊跨用户、群聊跨群返回。`full=True` 返回完整字段（含 `steps` / 原话），因此
  也必须带齐三字段。
- **删除 / 清理核对作用域**：`delete_record` 与 `purge_anchor` 都必须带三字段，
  记录作用域与传入不一致时拒绝跨作用域删除。
- **作用域来源**：当前 SDK 入口上下文不提供当前会话主体（用户 / 群 id），三字段
  由调用方（LLM 工具入参）传入，宿主侧不强制注入；若未来宿主提供会话主体，应改为
  插件注入而非让模型填。
- 锚点类型、阶段取值为示例，接入当前代码前按本体真实结构复核。

### 阶段快照去重

- 去重键：`anchor_kind + anchor_id + record_kind + stage + subject_kind +
  subject_id + scope`，同锚点不同作用域互不覆盖。
- 临界区内**先写新快照，成功后再删**同锚点 + 同作用域 + 同阶段的旧快照；避免
  先删后写在中间失败时连旧快照一起丢。

## 五、数据可靠性说明

- **读失败不清空**：列举 / 读取失败时入口返回 `Err`，不降级成空列表再覆盖
  写回；单条坏记录跳过且不回写。
- **读改写互斥**：各入口都跑在主命令循环上，写 / 读 / 删在 `asyncio.Lock` 临界区内
  完成。定时清理 `prune_expired` 在独立线程 / 独立事件循环执行，**不持这把锁**：
  每条记录独立存储键，prune 只删过期条目，与写入天然不冲突，以此避免跨循环共用
  `asyncio.Lock` 触发 "attached to a different loop"；不使用阻塞式线程锁，以免在
  含 `await` 的临界区阻塞事件循环。prune 基于列举结果逐条删除，不整表重写，避免
  后写覆盖先写。
- **TTL 规范化**：写入时校验 TTL；naive 时间按 UTC 处理，结尾 `Z` 按 UTC 解析，
  非法值返回 `Err`；prune 对坏 TTL 记录隔离处理。
- **查询分页**：`limit` 默认 50、上限 50；过滤后按 `created_at` 倒序再切片；
  `full=false` 时只返回摘要投影，不含 `steps` / `source` 原话；`full=true` 返回
  完整记录（含 `steps` / `source`），供受控场景调取。
- **字段长度限制**：锚点、作用域三字段、情绪标注、快照锚点引用、`steps` 键名与
  字符串值（含嵌套 list / dict）都受限长；数量仍按既有上限（steps ≤ 20、列表 ≤ 50）。
- **可序列化预检**：写入前递归校验记录符合 PluginStore 的 JSON 兼容规则
  （None / str / int / float / bool、list、dict 且键为 str）；不可序列化内容
  （如 set、自定义对象）在入口层即返回 `Err`，不落到存储。

## 六、接入前待在当前代码复核的项

以下未在当前主仓定位到对应常量 / 路由，落地联调前需重新核实：

- 证据强化封顶常量（名称、取值、读写位置）。
- 长期记忆同步导出白名单，`supersedes` / `superseded_by` / `covered_fact_ids` 等
  字段，以及同步导出允许的状态集合。
- 归档入口（archive_reflection 流程）与禁止就地写 `archived` 的约束。
- 内部写入口（`/scoped_facts` 或等价路由）实际接收字段白名单与 handler 拷贝逻辑。
- 反思抑制（`is_permanently_suppressed`）的排除调用点与读取新路径的过滤。
- 召回池 tier 的全部取值、本体条目 id 的真实格式与前缀。
- 本体是否提供按 id 查条目的通道（侧车锚点存在性校验目前未做）。

## 七、验证状态

- 入口 `__init__.py` 已通过 `python -m py_compile` 语法检查；仓库 `.venv` 内
  23 个确定性单元测试全部通过（含作用域三字段必填与隔离、并发写不丢、并发同阶段快照
  收敛、读失败不清空、跨域删除拒绝、TTL 解析、完整字段返回、锚点校验、字段长度裁剪、
  emotion 归一、retained 标记、过期清理、不可序列化内容拒绝、写入缺域拒绝、跨域快照
  互不覆盖、删旧失败保留新旧记录、坏 TTL 隔离等用例）；按宿主 CI 的 ruff 配置检查通过。
- 尚未在本体宿主内做端到端联调；锚点存在性校验、本体状态联动（条目被合并 / 归档 /
  抑制后侧车孤儿清理）留待接入通道后补充。
- 本版每条记录独立存储键；早期单 key `sidecar_records` 结构未做迁移，0.1.0
  未联调，如需兼容历史数据需在接入前补一次性迁移。
