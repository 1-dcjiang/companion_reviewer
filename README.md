# 陪伴角色审校插件（companion_reviewer）

面向 N.E.K.O. 本体的双模块插件：

- **A. 记忆护栏侧车记录**：学习轨迹（`process_trace`）、复述缺口
  （`remember_gap`）、阶段双快照（`stage_snapshot`），只读写插件自有
  PluginStore，不写本体记忆条目、不重造本体记忆内核。
- **B. 只读审校层**：读取本体角色卡与最近对话，按 R1–R14 做守界（R1–R8）
  / 共鸣（R9–R14）审校，只输出参考意见。**不回写角色卡、不回填 / 修正记忆、
  不存对话副本、不改写回复**；审校结论不进插件存储。

## 一、定位与边界（撞车规避）

### 护栏模块不做（归属本体）

| 本插件不做 | 归属本体 |
| --- | --- |
| 三态反馈（确认 / 否定 / 模糊） | 本体反馈链路 |
| 证据 / 置信打分、衰减、封顶 | 本体 evidence 模型 |
| 精炼合并、归档、去重 | 本体反思 / 合成链路 |
| 召回分桶、来源标记 | 本体召回与持久化 |

**写入边界（可核实部分）：**

1. **不写本体条目**：护栏模块只读写自己的 PluginStore（KV 存储），不调用本体
   fact / reflection / persona 的写入口，也不向本体条目挂附加字段。
2. **关联只存 id**：侧车记录与本体条目之间只存本体条目 id（`anchor_id`），
   不复制条目正文；条目的真实 id 格式以本体代码为准，插件不写死前缀。
3. **字段不撞名**：不新建 `feedback_state` / `confidence` / `anchor_links` 等
   内核字段；记录类型用 `record_kind`，避免与 SDK 适配层的 `kind` 同名不同义。

### 审校模块红线

- **只读角色卡与对话**：审校结论不持久化、不写日志、不落盘；对话原文与引用
  证据仅本轮返回。
- **不回写角色卡**：不生成可直接写回角色卡的字段值；缺基线项只标注「缺哪一项、
  影响哪条规则」，补齐方式由本体自定。
- **不回填、不代填记忆**：审校推断不沉淀为长期事实；记忆的补齐、订正与人格
  修正始终由本体决定。
- **不改写回复**：只给问题提示与方向，不替本体组织最终台词。
- **不替本体下语义结论**：共情判断、真实需求推断、共同体站位判断由本体在调用
  时给出；插件只固化规则骨架、校验入参、结构化组织与边界兜底。

> 说明：本体条目构造时是否做字段白名单、未知键是静默丢弃还是拒绝，属于宿主侧
> 行为，本插件不依赖该行为做写入；需要在联调前对照当前本体代码核实。

## 二、目录结构

```
companion_reviewer/
├── plugin.toml          # 插件清单（SDK v2）
├── __init__.py         # 入口类 CompanionReviewerPlugin（护栏 + 审校）
├── README.md            # 本说明
├── pytest.ini           # pytest 配置（asyncio_mode=auto）
├── .gitignore
└── tests/
    ├── test_guardrails.py   # 护栏 + 审校确定性单元测试
    └── test_smoke.py         # 清单冒烟测试
```

安装：把整个目录拷贝到本体仓库的 `plugin/plugins/companion_reviewer/`，
清单 `entry` 已对应为 `plugin.plugins.companion_reviewer:CompanionReviewerPlugin`。

## 三、对外入口（plugin_entry）

### A. 护栏侧车记录（6 个）+ 1 个定时器

| 入口 id | 作用 |
| --- | --- |
| `record_trace` | 登记学习轨迹（卡点、尝试、教训、里程碑、情绪标注、TTL）。 |
| `record_gap` | 登记复述缺口（含糊 / 跳步 / 未表态），只记位置与哪一步含糊，**不粘贴对话原话**；可选 TTL。 |
| `record_snapshot` | 登记新手态 / 成熟态快照；同锚点 + 同作用域 + 同阶段只留最新。 |
| `list_records` | 按锚点 / 类型 / 阶段筛选；作用域三字段必填、等值过滤；带分页与摘要投影；坏记录计数在 `skipped` 透传。 |
| `delete_record` | 按 record_id 删除单条侧车记录；需核对作用域，跨域拒绝；未找到 / 存储故障 / 跨域三类错误分别返回；读取失败的坏记录随 `skipped` 透出。**`metadata={"agent_hidden": True}`**：对 Agent（喵能力、使魔）隐藏，面板与其他插件仍可调。 |
| `purge_anchor` | 清空某锚点（anchor_kind + anchor_id + 作用域）名下侧车记录；读失败的坏记录计入 `skipped` 透传，既不静默删除也不丢弃不报。**`metadata={"agent_hidden": True}`**：对 Agent 隐藏，面板与其他插件仍可调。 |

定时任务：`prune_expired`（默认 3600s）清理到 TTL 的 trace / gap / snapshot；
`retained=True`（里程碑 / 长期保留）的记录即使带过期 TTL 也不删；单条坏记录隔离，
单条删除失败只记日志并继续，不中断整轮清理。`skipped` 只统计坏 TTL / 删除失败 /
异常记录，**不含**被保留的 retained 记录。

### B. 只读审校层（2 个）

| 入口 id | 作用 |
| --- | --- |
| `review_dialogue` | 对照角色卡与最近对话（由本体传入），按 R1–R14 输出逐条审校意见（状态 / 证据 / 提示）+ 总体印象；不写存储。 |
| `review_recent` | 尝试经宿主总线直读最近对话后复用同一套审校；默认按宿主角色过滤对话，宿主角色已知时传入不一致的 `character_name` 会被拒绝；未传角色名时用宿主角色兜底，宿主未知才允许显式传入并在结果标注「角色名来自调用方」。角色卡可由本体传入，也可缺省由插件经 `MemoryClient.get_persona` 自读（见第五节、第七节）；宿主未提供会话读取能力时返回 `Err`，退回 `review_dialogue` 传入路径。 |

**触发时机**：本体按需主动召唤定向复盘，或攒若干轮后批量复盘；不挂每轮回复
链路，不增加单轮延迟。纯客观知识问答、任务执行型对话、无角色关系承载的写作
与攻略场景不调用。

## 四、护栏记录 schema（存于插件自有存储）

每条记录一个 key（`rec:<record_kind>:<record_id>`），不做整表重写：

```json
{
  "record_id": "由插件生成的短 id",
  "anchor_kind": "自由标签，不写死枚举",
  "anchor_id": "本体条目 id（格式以本体为准）",
  "record_kind": "trace | gap | snapshot",
  "subject_kind": "作用域主体类型（private 私聊 / group 群聊 / topic 主题，外部渠道预留枚举，当前本体暂无对应场景）",
  "subject_id": "作用域主体 id（外部渠道接入后由宿主提供；当前无外部用户/群 id）",
  "scope": "作用域标签",
  "lanlan_name": "隔离角色名；由宿主入口上下文注入（ctx.current_lanlan），不靠模型自报；取不到时写入入口拒绝落桶，不进任何角色视图",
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
    "note": "哪一步含糊 / 跳步 / 未表态（位置描述，不含对话原话）",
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

> **`retained` 语义**：`retained = milestone` 或未设 TTL。里程碑记录视为长期
> 保留，prune 不按 TTL 删除；即带 TTL 的里程碑，TTL 对其不生效，到期也不被清理。

### 作用域规则（隐私隔离）

- **写入必填**：`subject_kind` / `subject_id` / `scope` 三个平铺字段均为非空
  字符串，缺任一返回 `Err`。
- **查询必填、严格等值**：`list_records` 同样要求三字段，缺任一返回 `Err`；
  三字段都按等值过滤，杜绝只传 `scope` 时跨主体返回（外部渠道接入后即跨用户 / 跨群）。`full=True`
  返回完整字段（含 `steps` 等结构化轨迹），因此也必须带齐三字段；缺口记录本身
  不存对话原话。
- **删除 / 清理核对作用域**：`delete_record` 与 `purge_anchor` 都必须带三字段，
  记录作用域与传入不一致时拒绝跨作用域删除。
- **角色隔离键**：本体可同时加载多个角色，而插件只有一份共用的 PluginStore；
  `subject_id` 由模型填写、两个角色都填「user」会串记录，因此记录另落一个
  `lanlan_name` 隔离键：
  - 写入时从宿主入口上下文取角色名（`ctx.current_lanlan`，宿主在入口 scope 内
    注入），**不读模型入参**；取不到（空 / 非字符串）时写入入口直接返回 `Err`，
    不落任何角色桶。
  - 角色名比较做归一化（去空白 + 小写），落键仍存原始值；`list_records` /
    `delete_record` / `purge_anchor` 都按当前角色名归属过滤，只看 / 只删本角色
    名下记录；跨角色与跨作用域同样返回「未找到记录」。
  - **legacy 历史记录**：早期记录没有 `lanlan_name` 字段，启动时统一迁移到
    `__legacy__` 桶；这类记录不进入任何角色视图（list 看不到），仅允许
    `delete_record` / `purge_anchor` 在作用域三字段一致时做隐私兜底清理；
    删除 / 清理入口继续 `agent_hidden`，不让 Agent 自行清理。
  - `prune_expired` 是后台定时器，不在入口角色 scope 内、没有当前角色可绑，
    按记录自身归属做全局 TTL 回收，只回计数、不返回记录内容；角色间可见 / 可删
    隔离由上述三个入口保证。
- **作用域来源**：当前本体没有多用户 / 多群概念，入口上下文只有角色名
  `ctx.current_lanlan`（对话记录里有时带 `conversation_id`），不提供外部用户 / 群
  id。三字段暂由调用方（LLM 工具入参）传入，插件做必填 + 严格等值校验；本体为每个
  角色独立会话，记录已按角色（`lanlan_name`）落隔离键，角色名另用于审校对话过滤与
  persona 自读。外部渠道接入后，再由宿主注入可信主体、改为插件填充，不再让模型填；
  宿主侧暂不需为此改动。
- 锚点类型、阶段取值为示例，接入当前代码前按本体真实结构复核。

### 阶段快照去重

- 去重键：`anchor_kind + anchor_id + record_kind + stage + subject_kind +
  subject_id + scope + lanlan_name`，同锚点不同作用域 / 不同角色互不覆盖。
- 临界区内**先写新快照，成功后再删**同锚点 + 同作用域 + 同阶段的旧快照；避免
  先删后写在中间失败时连旧快照一起丢。

## 五、审校输入 / 输出结构

### 输入（只读）

```yaml
review_input:
  character_card: <本体角色卡：性格底色、核心诉求、出发点、偏好、边界、关系定位、既有轨迹>
  recent_dialogue:            # 仅本轮内存使用，不入日志、不持久化；SDK 取不到时由本体传入
    - { role: user | character, turn: n, content: "..." }
  findings:                   # 可选：本体已判断的逐条结论；不传 / 空数组则返回规则骨架
    - { rule: R3, status: drift, evidence: "对话原文片段", note: "给本体的参考提示" }
  focus: "可选：本次复盘聚焦点"
```

`review_recent` 入参：`character_card`（可选；不传时按目标角色名自读本体
private persona）、`max_turns`（可选，默认 20）、`character_name`（可选，按
角色名过滤对话并作为自读角色卡的角色名）、`findings`、`focus`；不再传
`recent_dialogue`，对话由插件经宿主总线读取。

**审校角色隔离**：目标角色名优先取宿主入口上下文注入的角色：
- 宿主角色已知时，显式传入的 `character_name` 与宿主角色归一化（去空白 + 小写）
  不一致即返回 `Err`，防止读到其他角色的 private persona 或把多角色对话混在一起审；
- 未传 `character_name` 时用宿主角色兜底；宿主上下文未注入角色、又未显式传入时
  返回 `Err`；宿主未知时允许显式传入，并在 `issues` 标注「角色名来自调用方」。
- 对话过滤优先走新总线 `conversations_v2.get(character=...)` 服务端按角色裁剪；
  旧面 `bus.conversations` 不可用时回退插件侧内存筛（按归一化角色名比对）。仅读取
  最近窗口记录时，目标角色对话可能被其他角色挤出窗口，该情况在 `issues` 注明。

**角色卡自读**：未传 `character_card` 时，插件用 `MemoryClient(self.ctx).get_persona(target=MemoryTarget.private(角色名))`
拉取本角色 private persona 快照，按 `entity` 投影为角色卡（条目文本拼接），另聚合一份
全量条目文本到 `persona` 键。自读仍是只读：不回写、不回填、不落盘，persona 文本仅本轮
返回。scoped 目标本体不支持，返回 `CAPABILITY_UNAVAILABLE`；读不到条目或传输失败转
结构化 `Err`，不抛原生异常。

**角色标签归一化**：`user_message` 归为 `user`；
`assistant` / `assistant_message` / `reply` / `proactive_reply` 归为 `character`；
`instruction`（宿主给角色的主动发言指令）既非用户也非角色回复，归为未知轮次跳过；
非字符串角色（list / dict / 数字）直接跳过；未知角色或空文本轮次跳过，不导致整轮审校失败。

### 输出（参考意见，不落地）

```yaml
review_result:
  summary: <总体印象：规则检查数、存疑 / 偏移数量、缺基线项提示>
  baseline_gaps: [<角色卡缺的基线字段，未代填>]
  dialogue: [<规整后的最近轮次，超上限只留最近 20 轮；仅本轮内存使用>]
  findings:                     # 上限 14 条，超出或重复的规则记入 issues
    - rule: R3
      group: guard | resonance
      title: <规则标题>
      basis: <规则依据>
      checkpoint: <检查点>
      signals: <问题信号>
      hint: <给本体的参考提示>
      status: pass | caution | drift   # 骨架项为 null，待本体判断
      evidence: "<引用对话原文片段>"
      note: <给本体的参考提示>
  issues: [<回填结论中非法项 / 超限项 / 重复规则的原因：未知规则 / 状态非法 / 缺证据 / 缺提示 / 超限 / 重复提交；读不到可审校轮次时也在此注明>]
  disclaimer: 本意见仅供本体参考，最终回应以及记忆、设定调整均由本体决定。
```

### 规则清单（R1–R14）

**守界组（guard，R1–R8）**：初心可追溯、成功标准含关系状态、手段不异化 persona、
区分表层诉求与真实需求、经营未来生活想象、成长弧线连续、不替关系下结论、不刻意
堆悲剧张力。

**共鸣组（resonance，R9–R14）**：站成「我们」、承接历史铺垫形成闭环、保留情绪
许可空间、情绪同频共振、映照处境托住勇气、承认共同经历不贬值。

## 六、数据可靠性说明

- **读失败不清空**：列举 / 读取失败时入口返回 `Err`，不降级成空列表再覆盖
  写回；单条坏记录跳过且不回写。
- **读改写互斥**：护栏各入口都跑在主命令循环上，写 / 读 / 删在 `asyncio.Lock`
  临界区内完成。定时清理 `prune_expired` 在独立线程 / 独立事件循环执行，**不持
  这把锁**：每条记录独立存储键，prune 只删过期条目，与写入天然不冲突，以此避免
  跨循环共用 `asyncio.Lock` 触发 "attached to a different loop"；不使用阻塞式
  线程锁，以免在含 `await` 的临界区阻塞事件循环。
- **TTL 规范化**：写入时校验 TTL；naive 时间按 UTC 处理，结尾 `Z` 按 UTC 解析，
  非法值返回 `Err`；prune 对坏 TTL 记录隔离处理。
- **查询分页**：`limit` 默认 50、上限 50；过滤后按 `created_at` 倒序再切片；
  `full=false` 时只返回摘要投影，不含 `steps`；`full=true` 返回完整记录
  （含 `steps`），供受控场景调取。
- **字段与结构上限**：锚点、作用域三字段、情绪标注、快照锚点引用、`steps` 键名
  与字符串值（含嵌套 list / dict）都受限长；缺口 `note` 上限 200 字；审校结论
  evidence / note 上限 1000 字，对话轮次上限 20 轮，回填 findings 上限 14 条、
  同一规则只保留第一条，角色卡顶层键上限 40 个；`steps` 嵌套深度上限 4、
  单步骤键数上限 12，超深节点降级为标注字符串，防递归异常。布尔真值兼容
  `on` / `enabled` / `是` / `对`。
- **「不存原话」的约束边界**：缺口 `note`、轨迹 `summary`、`steps` 仍是调用方
  传入的自由文本，插件靠 schema 描述与长度上限约束其不粘贴对话原话，**并非代码
  强制剥离原文**；若调用方贴入长文本，会受对应字段长度上限裁剪或拒绝。
- **可序列化预检**：护栏写入前递归校验记录符合 PluginStore 的 JSON 兼容规则；
  审校模块不写存储，返回值均为原生 JSON 类型。

## 七、接入前待在当前代码复核的项

以下未在当前主仓定位到对应常量 / 路由，落地联调前需重新核实：

- 证据强化封顶常量（名称、取值、读写位置）。
- 长期记忆同步导出白名单，`supersedes` / `superseded_by` / `covered_fact_ids`
  字段，以及同步导出允许的状态集合。
- 归档入口（archive_reflection 流程）与禁止就地写 `archived` 的约束。
- 内部写入口（`/scoped_facts` 或等价路由）实际接收字段白名单与 handler 拷贝逻辑。
- 反思抑制（`is_permanently_suppressed`）的排除调用点与读取新路径的过滤。
- 召回池 tier 的全部取值、本体条目 id 的真实格式与前缀。
- 本体是否提供按 id 查条目的通道（侧车锚点存在性校验目前未做）。
- `bus.conversations` 直读最近对话：上游新总线 `conversations_v2.get(character=,
  role=, kind=, order=, since_ts=, max_count=)` 已支持服务端角色 / 标签过滤与排序；
  插件优先走 v2 按 `character` 下推裁剪，旧面 `bus.conversations.get(...)` 仅作
  不可用回退（无 `character` / `order` 等过滤参数，角色名过滤在插件侧按记录
  `lanlan_name` 内存比对）。该取数路径尚未在宿主内联调；取不到时由本体经
  `review_dialogue` 传入，对话原文不落盘。对应权限
  `plugin_sdk.main_agent.conversations:read` 已在清单 `[permissions.ask]` 声明并写
  reason。注意：上游当前版本 `bus.conversations.*` 走消息面，暂不在权限闸门检查范围
  （无审计条目）；被检查的对话读取仅 `conversations_v2.get_reply` / `get_interaction`，
  消息面读取的拒绝（`CAPABILITY_NOT_GRANTED`）是后续阶段规划，尚未实现。
- persona 读取：上游最新 SDK 导出 `MemoryClient`，经
  `MemoryClient(self.ctx).get_persona(target=MemoryTarget.private(角色名))` 调用，
  归属 `memory:read` 权限；私有目标可用，scoped 目标返回 `CAPABILITY_UNAVAILABLE`。
  本插件已接入自读：未传角色卡时按角色名拉取 private persona 并投影为角色卡；
  `memory:read` 已在清单 `[permissions.ask]` 声明并写 reason。真实 persona RPC 需在
  本体插件进程内授权环境联调；本地脚本未注入插件进程队列时，该路径正确转结构化 `Err`。

### 受限能力处置（SDK 接口缺口）

原则：默认保留下位替代（代码可执行的务实降级，SDK 具备原生能力后升级为原生参数）；
只有确定该降级在当前 / 可预见 SDK 下无意义或会误导时，才**转标注**——代码不做兜底，
仅在本节登记，等 SDK 能力到位后再补充。

#### A. 保留下位替代（代码当前兜底）

| 受限能力 | SDK 现状 | 下位替代（当前实现） | 仍做不到 / 待升级 |
| --- | --- | --- | --- |
| 按角色名过滤 | v2 总线 `get(character=...)` 支持服务端角色过滤；旧面 `conversations.get` 无角色参数 | 优先 v2 服务端按角色裁剪；旧面 / 回退时插件侧逐条比对记录自带的 `lanlan_name`（归一化） | v2 不可用时才多取再筛；旧面无角色参数，无法在总线层提前裁剪 |
| 按时间排序 | v2 总线 `get(order=, since_ts=)` 支持排序；旧面无 `order` / 排序参数 | 优先 v2 排序；回退旧面时插件侧按记录 `timestamp` / `observed_at` 正序（旧→新），缺时间戳排末尾，再截最近 N 轮 | 旧面无时间戳记录只能保相对顺序；无法按其他字段排序 |
| 列举范围收紧 | `store.keys` 只接单前缀 `LIKE prefix%`，无正则 / 多前缀 | 本插件只写三类型段 key（`rec:trace:` / `rec:gap:` / `rec:snapshot:`），列举按这三个类型前缀各扫一次、合并去重；无旧版无类型段存量，不做公共前缀兜底 | 仍需逐条 `get` 后在内存按类型 / 作用域 / 阶段过滤；按作用域索引或前缀下沉属后续优化（见已知限制） |
| 角色卡读取 | 上游 SDK 导出 `MemoryClient`（经 `MemoryClient(self.ctx).get_persona(target=...)` 调用，私有目标可用、scoped 目标返 `CAPABILITY_UNAVAILABLE`） | 未传角色卡时按角色名自读 private persona 并投影；本体传入角色卡时优先沿用传入值，不调 memory 自读 | 仅 private 目标可用；persona 条目按 `entity` 宽松投影，基线别名未命中时仍记缺口，不代填 |
| 读对话权限 | 上游新 SDK 权限目录已登记 `plugin_sdk.main_agent.conversations:read`（高敏感）；当前 `bus.conversations.*` 走消息面、暂不在闸门检查范围 | 清单 `[permissions.ask]` 声明该权限并写 reason，用于隐私披露与未来闸门落地对齐；插件不自行判权 | 消息面读取的拒绝（`CAPABILITY_NOT_GRANTED`）尚未实现；被拒操作的异常类型转换见下表 B |
| 作用域三字段注入 | 本体无多用户/多群概念，入口上下文只有角色名 `lanlan_name`，无外部用户/群 id | 三字段由调用方传入，插件做必填 + 严格等值校验；记录另落宿主注入的 `lanlan_name` 角色隔离键（见第四节） | 外部渠道接入后，由宿主注入可信主体并改为插件填充；宿主侧暂不改 |

#### B. 转标注待补充（当前不做代码兜底）

| 受限能力 | 放弃下位替代的原因 | 重新补充的触发条件 |
| --- | --- | --- |
| 轮次真实编号 | 记录无本体序号，本地自造序号会冒充真实轮次，误导本体；`turn` 恒为 `null`，定位靠返回列表位置 | SDK 对话记录携带真实轮次序号后，再回填 `turn` |
| 旧数据一次性迁移 | 启动时已把缺 `lanlan_name` 的历史记录归到 `__legacy__` 桶；本插件从未写过旧单 key 格式，无存量可迁 | 确需接入更早的旧格式数据时，先人工核对旧结构，再补一次性迁移脚本与归属规则 |
| 插件清理面板（hosted-ui） | 删除 / 清理入口对 Agent 隐藏后，插件自身无面板 / UI，用户没有一手清理入口；SDK 虽有 `[plugin.ui.panel]` hosted-ui 机制，但需写 `.tsx` 前端面板并随宿主前端构建，属独立前端工程，本轮不做 | 后续补前端面板；在那之前可手动经入口调用清理（入口 id、入参同第三节，非 Agent 通道需带 `lanlan_name` 与作用域三字段） |
| 权限异常类型转换 | SDK 已有 `PermissionDeniedError` / `CAPABILITY_UNAVAILABLE`；插件不自行判权，运行时拦截归宿主闸门，只把传输 / 能力失败归一为结构化 `Err` | 宿主闸门对消息面 `conversations.*`、memory 读取补齐拒绝审计后，再细化错误码与降级提示 |
| 总线返回顺序联调 | 缺时间戳记录的排序方向依赖总线实际返回顺序（新到旧还是旧到新），本地旧 SDK 无法联调；当前按时间戳正序、缺时间戳排末尾 | 宿主联调确认总线顺序后，再决定缺时间戳记录是保原序还是排末尾 |

### 已知取舍与未宿主验证项

- **作用域字段来源（M4）**：当前本体无多用户 / 多群概念，入口上下文只有角色名
  `lanlan_name`，不提供外部用户 / 群 id；`subject_kind` / `subject_id` / `scope`
  由调用方（LLM 工具入参）传入，宿主侧不强制注入。当前按角色隔离，宿主暂不改；外部
  渠道接入后再由宿主注入可信主体、改为插件填充。
- **存储启用兜底（L7）**：启动时先读 `plugin.store.enabled` 显式配置；显式
  关闭（`false`）则尊重、不强制打开，未显式配置或配置读取不到时才兜底启用，避免
  启动显示 0 条、写入却报错。配置读取的宿主就绪时序尚未在宿主内联调验证。
- **定时器跨循环（L10）**：定时清理在独立线程 / 独立事件循环执行，不持主命令循环
  的 `asyncio.Lock`；PluginStore 使用线程局部连接与连接锁、关闭跨线程检查，该
  跨循环写法尚未在宿主内验证。
- 对话取数能否直读、意见口吻、存疑 / 偏移阈值，留待联调时与本体核对。
- **列举性能（后续优化）**：当前每条记录独立 key，列举需逐条 `get` 后在内存按
  类型 / 作用域 / 阶段过滤，写与删在读写锁内；记录量增大后可把 `subject` 段下沉进
  key 前缀，或维护按作用域的索引。当前侧车条数有限，暂不做 schema 调整。
- **代码组织（后续优化）**：规则表、护栏记录、只读审校目前集中在单文件；后续可拆
  `rules.py` / `guardrails.py` / `review.py`，入口类保持可从 `__init__` 导出。
- **自由文本边界（设计取舍）**：轨迹 / 快照 `summary`、`steps`、缺口 `note` 仍为
  自由文本，代码不强制剥离对话原话，仅靠长度 / 条数上限与 schema 描述约束；是否
  再默认加 TTL 留待联调时与本体确认。

## 八、验证状态

- 入口 `__init__.py` 已通过 `python -m py_compile` 语法检查；仓库 `.venv` 内
  共 **89** 个确定性单元测试全部通过：护栏 49 个（作用域三字段必填与隔离、角色名
  隔离写入 / 按角色 list / 删除与清理跨角色拒绝、缺角色名写入拒绝不落桶、legacy
  记录不进视图且作用域一致可兜底清理 / 跨作用域仍拒绝、启动迁移归 legacy 桶、
  角色名大小写与空白归一归属、host_ctx 生产路径取角色名、并发写
  不丢、并发同阶段快照收敛、读失败不清空、跨域删除拒绝、TTL 解析、完整字段返回、
  锚点校验、summary 与 anchors 元素校验、字段长度裁剪、emotion 归一、retained
  标记与里程碑豁免、过期清理、不可序列化内容拒绝、写入缺域拒绝、跨域快照互不覆盖、
  删旧失败保留新旧记录、坏 TTL 隔离、坏记录 skipped 透传、删除错误分类、缺口 note
  长度约束、快照删旧列举失败保留新记录、显式关闭跳过扫描、删除作用域不符统一报
  未找到、生命周期启动计数 / 启动读失败 Err / 显式关闭尊重与未指定兜底 / 关闭
  返回 Ok 等），
  审校 36 个（规则骨架全覆盖并透出 title / basis / checkpoint / signals / hint、
  合法结论补 group 与元数据、非法 / 不可哈希 rule 进 issues、结构非法拒绝、
  基线缺项标注、长文本裁剪、对话超上限截断、角色标签归一化与非字符串跳过、
  turn 非数字归一为 null、findings 上限与同规则去重、嵌套卡片别名、summary 未判断
  规则标注、review_recent 能力探测、总线归一化、角色名过滤、非字符串角色名拒绝、
  Ok 包装结果解包、总线读取异常转结构化 Err、空总线 / 全过滤 issues 提示、
  按时间戳排序与缺时间戳排末尾；角色隔离：宿主已知传入不一致拒绝、宿主未知显式
  传入标注「角色名来自调用方」、跨角色对话不混入、大小写变体归一放行、非 dict
  卡片类型拒绝、v2 总线角色过滤优先；persona 自读 7 条：投影单元、对话审校自读
  全基线命中、空 persona 返 Err、缺角色名返 Err、读取失败返 Err、recent 无卡自读、
  显式传入卡片优先不调 memory），
  另 4 个清单冒烟测试（清单 id / entry、`conversations:read` 权限声明与 reason、
  `memory:read` 权限声明与 reason、删除 / 清理入口 `agent_hidden=True` 可见性断言，
  其余入口默认对 Agent 可见）；按宿主 CI 的 ruff 配置检查通过。
- 本体实例化联调已跑通：用真实 `PluginContext` + 真实 SDK 基类实例化插件，
  `on_startup` Ok、`record_trace` 写入真实 PluginStore、`list_records` 读回一致、
  `review_dialogue` 输出 14 条 findings、`review_recent` 经总线取到记录；
  persona / conversations 真实 RPC 需在本体插件进程内授权环境验证，本地脚本未注入
  进程队列时，对应路径正确转结构化 `Err`、入口不崩。锚点存在性校验、本体状态联动
  （条目被合并 / 归档 / 抑制后侧车孤儿清理）留待接入通道后补充。
- 本版每条记录独立存储键；早期单 key `sidecar_records` 结构未做迁移（见上表 B），
  当前无存量历史数据；缺 `lanlan_name` 的老记录启动时归到 `__legacy__` 桶，不进任何
  角色视图，仅允许删除 / 清理入口在作用域一致时兜底清理；确需接入更早旧格式数据时
  再补一次性迁移脚本与归属规则。
