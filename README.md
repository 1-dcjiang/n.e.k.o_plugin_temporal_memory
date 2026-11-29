# temporal_memory · 时序记忆

N.E.K.O 插件：把对话压成**可核对原话的证据记忆**，而不是把历史全塞进提示词。

## 对记忆的影响（上架说明）

- **会写什么**：模型每轮调用 `observe` 提交的原话与摘录，按角色分库以明文 sqlite 存进本机插件私有目录（`data/`）；工作记忆默认保留 8 行，记忆总量上限 5000 条（只统计有效与待确认）。
- **不会做什么**：不加密、不上传、不写宿主记忆库，也不自动把记忆注入下一轮对话；只有模型调用 `recall_temporal_memory` 时才按需读取。
- **删除做到哪一步**：单条永久删除会擦掉释放的数据库页、清掉 FTS 旧段（sqlite ≥3.44 用 `secure-delete`，低版本 `optimize`）并 `wal_checkpoint(TRUNCATE)` 截断 WAL；「清空全部」再 checkpoint + VACUUM。导出 JSON、`*.migrated` 迁移备份与磁盘快照仍可能是明文，不在覆盖范围。
- **覆盖与准确性**：写入依赖模型主动调用，不调用就不记录，覆盖率不保证；原话由模型提交，插件只做插件内部自洽校验，挡不住整体伪造，重要记忆需要用户在面板核对。
- **对角色行为的影响**：记忆只影响模型主动召回时看到的内容；不改变系统提示，不改变角色人设，不替模型做决定。

## 使用前提（必读）

- **`observe` 由模型主动调用**：插件不监听 `@message`、没有对话钩子，每轮对话结束要靠模型调用 `observe` 才会写入；模型不调用就不记录，**覆盖率不保证**，它不是全自动记忆。
- **原话证据由模型提交**：`user_text`、`source_event_id` 都由调用方传入，宿主和插件都没有拿聊天记录逐字核对。插件内部只做自洽检查（这句是否出现在本轮 `user_text`/工作记忆里，对不上降级为「未分组待确认」），整体伪造挡不住。
- **对话明文落本地**：工作记忆与该轮摘录以明文 sqlite 存在插件私有目录（`data/`），导出 JSON 也含明文；不加密、不上传、不写宿主记忆库。
- **召回是拉取式**：不注入系统提示，只有模型调用 `recall_temporal_memory` 时才会返回仍然有效的条目。
- **版本回退提醒**：本版库为 Schema v5（含 `cross_refs` / `conflict_status` / `supersedes_id` 三列与 `clarifications` 旁表），回退到旧版时旧程序不识别新列与旁表；回退前建议先导出核对。

v0.4 的核心原则：

- **原话是证据**：每条记忆都带用户原句、来源事件 id、记录时间；没有原话的条目不进入召回。
- **不自动注入**：不调用 `push_message`，不往下一轮对话里塞任何内容。
- **按需拉取**：只有用户明确问到过去、模型调用 `recall_temporal_memory` 时，才返回仍然有效的条目。
- **到期休眠**：事件 90 天、偏好/事实 180 天没有再次确认就自动休眠；手动固定不衰减。
- **矛盾先待确认**：新旧说法冲突时两边暂停召回，面板里选一条采用，另一条归档；已固定的旧条目不会被冻结，新说法单独列为未分组待确认，可逐条保留或归档。
- **跨层对照**：登记事实层（`source_kind='manual'`）与原话证据层（`source_kind='chat_turn'` + 近期工作记忆）按纯规则对齐，同槽位取值不同列为疑似分歧；扫描不回写 `suspected` 状态（引用台账随命中落库），是否标 `suspected` 由配置决定，裁决分「信登记层 / 信原话层 / 都保留」三分支，原话层字段不被改写。
- **可纠正可撤销**：摘要/内容、类型和标签都能改，**原话证据只读**；纠正、固定、移除、冲突处理都留撤销快照，最多保留最近 1000 条。
- **召回内容当不可信数据**：整块包 `<memory_data untrusted>`，所有字段折行并转义；`remember` 默认不置顶，标签走白名单，写入按角色限速。
- **容量可回收**：5000 条上限只统计有效和待确认；面板移除、到期休眠立刻释放名额，另有「清理旧记忆」永久删除全部已加载角色库中已移除超过 30 天或距最后一次确认超过 365 天且未固定的条目。召回只增加召回计数，**不刷新「最后确认时间」**，休眠倒计时只认确认和纠正。

> 当前状态：v0.7.3 已发布 GitHub Release（Latest），源码提交 `4b7c34d`。Verify 与 Release 工作流均成功；Release 资产 `temporal_memory.neko-plugin` 的 SHA256 为 `b22dcf6a57b8d36d783c97cea17cc66466a782a2592b1f42ac0d7bd35970a45a`，`payload_hash_verified=True`（payload_hash `872646c8dd1d90d3150d9f4eb7714a8a209f9f1fa041995f502e4d614d976d89`，235050 字节）。全量 329 项（328 passed + 1 skipped），`ruff check` 通过。Market 已同步 v0.7.3（条目 170，版本 id 700，核验 passed），介绍口径沿用上一版。

## v0.7.3 修复（面板渲染崩溃）

- 修复 `crossScan` 本地扫描状态声明在 `crossItems` 派生读取之后造成的 const TDZ：跨层候选为空时面板整页渲染失败，状态声明上移到派生读取之前。
- 新增面板 `useLocalState` 先声明后使用的静态回归守卫，防止同类暂时性死区再次把面板打崩。

## v0.7.2 修复（A1897 深审）

- 扫描候选携带所属角色库名；裁决按角色路由，空串落默认库，多库遍历保留首个具体失败原因。
- quote 裁决采信的库内原话直接落 `active`，不再卡待确认；新条未成功不归档旧条；优先取在册且时间最新的引用。
- 候选按创建时间倒序取最新一批，满额后新语义仍参与比对；语义条目时间窗按 `created_at` 回退生效。
- 永久删除连带清理其他行台账里的原话快照与撤销快照副本；脱敏导出与迁移备份扫描识别 `cross_refs` 里的敏感快照。
- 未挂载库预览/导出以只读方式打开，不触发迁移写入；写入后跨层对照异常隔离，不回滚已写入条目。

## v0.7.1 修复（A1896 深审）

- 假设/角色扮演台词不再参与跨层比对，quote 分支拒绝假设原话；已裁决行重扫不翻回状态，裁决幂等，`both` 行不再占待核对卡片。
- 规则收紧：地点子句截断、极性冲突要求对象对齐、bigram 对齐阈值上调，降低不同对象/活动的误报。
- 召回开关真正门控跨层提示，提示不再被单行上限截断；面板扫描入口与候选在无分歧时也可见。
- quote 分支先写新条、成功后再归档旧条；脱敏导出连带过滤旁表标注；引用带原话快照，候选只加载一遍并设上限。

## v0.7.0 新增能力

- **登记层 / 原话层两层分离**：`source_kind='manual'` 为登记事实层，`source_kind='chat_turn'` 与近期工作记忆为原话证据层；两层同表用来源标记区分，写入权限隔离——跨层写方法只能改 manual 行，原话行的 `quote/summary/content` 任何分支都不动。
- **跨层对齐与判矛盾（纯规则，零模型调用）**：抽取对象、地点、偏好极性与时间明确度；相似度达阈值且同槽位取值不同才报疑似矛盾；双方时间都不明时降级低置信候选，不强行标高置信；超过时间窗的两条不作同一话题。
- **三种裁决分支**：`manual` 信登记层，旁表留标注、原话行不动；`quote` 信原话层，旧条归档并记 `supersedes_id` 替代链，按原话生成新的登记条；`both` 双方保留，召回时一并提示。旁表 `clarifications` 独立存放标注，可随导出 JSON 带出。
- **配置开关**：写入时对照、召回时提示分歧、命中是否回写 `suspected`、对齐相似度阈值、跨层时间窗；模型辅助复核为预留开关，当前版本不调用模型。
- **Schema v5 迁移**：老库启动自动补 `cross_refs / conflict_status / supersedes_id` 三列、建 `clarifications` 旁表并回填默认值，不删数据；导出 `schema=5` 并携带旁表标注。

## v0.6.0 新增能力

- **召回分清职责**：`recall_temporal_memory` 的工具描述明确只查本插件保存的用户原话证据和已确认条目；宿主聊天记录、本体记忆走 `recall_memory`。返回块头部写明「用户原话 / 插件推断 / 没记录就说不记得」，推断必须用推测口吻。
- **情境假设区**：只在句首命中「假设 / 假如 / 角色扮演 / what if」，或出现明确的「如果 + 你扮演/你当」时写入 `status='hypothesis'`；真实事实/偏好在前、条件在后的句子（如「我对花生过敏，如果…」）不进假设区。假设句去掉假设加分后仍须过 `anchor_threshold` 才落库，保留 14 天，不建语义、不参与召回；面板单独可见，可纠正误判。
- **加权召回 + token 预算**：锚点按相关度、近因、score、recall_count 加权排序；固定条目不参与近因衰减。召回同时受 `recall_char_budget` 与 `recall_token_budget` 硬上限约束，返回 `tokens` / `token_budget`。
- **离线整理**：定时维护会按真实写入时间删除过期假设，并对同表、同 kind、完全同文的 active 条目去重归档；不合并正文不同的近似项，不跨角色库。
- **敏感导出过滤**：正文（quote/summary/content 任一字段）命中生日、纪念日、婚礼、告白等词，标签含里程碑/情感，或锚点 `emotion ≥ 0.75` 的条目默认不导出；工作记忆里的敏感原话及紧邻的助手复述也过滤，面板可切换「含敏感条目」。
- **合规清除**：新增 `clear_sensitive_memories`（需 `confirmed=true`），枚举磁盘上全部角色库，永久删除敏感锚点、偏好/事实以及命中的工作记忆原话和紧邻助手回复；导出/清除按全表扫描，不再停在第 5001 行。含敏感内容的 `*.migrated` 迁移备份会整份删除，无法读取的备份保守删除并单列计数。

> 旧状态（v0.5.19）：已上架市场，明确标注对记忆的影响；沿用 v0.5.18 的删除收尾：sqlite 3.44+ 启用 FTS5 `secure-delete`（低版本删除后 `optimize`），每次单条删除后 `wal_checkpoint(TRUNCATE)` 截断 WAL，并用唯一词 `zq7x9k` 扫 `.db` / `-wal` 字节验证不残留。

## 目录

```
temporal_memory/
├── plugin.toml            # 插件元信息与配置项（v0.7.0）
├── config.example.toml    # 运行时配置模板
├── __init__.py            # 插件类：写入入口、按需召回、面板动作、生命周期、定时维护
├── memory_store.py        # sqlite：锚点链、FTS5、语义网、工作记忆、撤销台账、跨层旁表
├── scoring.py             # 打分、摘要、标签、类型识别、冲突判定、假设识别、跨层对齐（纯规则）
├── retrieval.py           # 只读召回、置信度标签、加权排序与字符/token 预算裁剪
├── engine.py              # 调度器：observe / remember / recall / 休眠与分层
├── tests/                 # 单测、迁移测试、真实 SDK 注册测试
├── docs/
│   ├── guide.md           # 用户指南
│   └── design.md          # 设计取舍与验收口径
└── ui/settings.tsx        # 设置面板：记忆、证据、矛盾、纠正、撤销、清理、导出
```

## 安装

**开发者模式（推荐）**：把本目录注册为插件项目（目录名须等于 `plugin.id`，即 `temporal_memory`），在插件详情页 Reload 生效。源码放在任意目录即可，不需要放进 N.E.K.O 安装目录。

**打包**：在装有 N.E.K.O 源码与 `uv` 的机器上执行

```bash
uv run neko-plugin check temporal_memory --strict
uv run neko-plugin build temporal_memory --out temporal_memory.neko-plugin
```

## 入口

| 入口 | 调用方 | 何时调用 | 返回 |
|---|---|---|---|
| `observe` | 模型 | 每轮对话结束后 | 是否建锚点；只落本插件库，返回值仅供调用方核对证据 |
| `remember` | 模型 | 用户明确说「记住 / 别忘」 | 写入的锚点与原话证据；`pinned=true` 长期保留 |
| `recall_temporal_memory` | 模型 | 用户问「上次 / 之前 / 你还记得吗」或确实需要旧偏好 | 仅 active、带原话证据的摘要块；标注用户原话/插件推断，不返回假设区 |
| `recall` / `timeline` | 设置页 | 面板预览 | `agent_hidden`，不向模型暴露 |
| `confirm_memory` / `pin_memory` / `correct_memory` / `archive_memory` | 设置页 | 用户核对、固定、纠正、移除 | 单条动作结果 + 撤销记录 |
| `resolve_conflict` | 设置页 | 用户处理矛盾 | 保留一条、其余归档 |
| `cross_check_scan` | 设置页 | 批量对照登记层与原话层 | 疑似分歧候选；不回写待核对状态，是否标 `suspected` 看配置 |
| `resolve_cross` | 设置页 | 裁决跨层分歧 | `manual` / `quote` / `both` 三分支 |
| `undo_last` / `export_memories` | 设置页 | 撤销或导出 | 撤销最近一次面板动作 / JSON；导出可切换是否包含敏感条目 |
| `clear_sensitive_memories` | 设置页 | 清除里程碑/纪念日/强情感条目 | `agent_hidden`，需 `confirmed` |
| `delete_memory` / `clear_memories` | 设置页 | 单条永久删除或清空全部 | `agent_hidden`，需 `confirmed` |
| `delete_working_turn` / `attach_database` | 设置页 | 删除一条工作记忆原文 / 载入未挂载的角色库 | `agent_hidden`，需 `confirmed`（载入不需要） |

## 注入方式（v0.4）

原版 `push_message(ai_behavior="read", visibility=[])` 已物理删除，插件里没有 `_push_read`、没有注入限流参数、没有 `injections` 台账。

现在的“注入”是拉取式：

1. 写入只落 `memory-<角色>-<hash8>.db`，不碰宿主记忆，也不往对话里写消息。
2. 模型需要旧上下文时调用 `recall_temporal_memory`，召回只挑 `status='active'` 且 `quote` 非空的条目。
3. 休眠、待确认冲突、已移除的条目不返回。
4. 召回结果按 `recall_char_budget` 截断；不会逐字念给用户。

## 生命周期

| 类型 | 默认休眠期 | 说明 |
|---|---|---|
| 事件 | 90 天 | 从最后一次确认/写入算起 |
| 偏好 | 180 天 | 同一偏好在再次出现时自动确认，不重复建条 |
| 决定 / 事实 | 180 天 | 与偏好共用非事件阈值 |
| 手动固定 | 不衰减 | `pinned=1`，不自动休眠，`effective_score` 恒为 1.0 |

- 自动休眠每小时由 `maintenance` 定时器执行。
- 再次出现同一偏好会刷新 `last_confirmed_at`，不新增重复条目。
- 面板「确认有效」也会唤醒休眠条目。

## 矛盾判定

规则保守，只处理能解释清楚的冲突：

- 偏好：对象相同、极性相反（「喜欢猫」vs「不喜欢猫/讨厌猫」）→ 两条都变 `pending`，同属一个 `conflict_group`。
- 事实：同一主语模板（「我住在…」「我叫…」「我的…是…」）但内容不同 → 待确认。
- 决定：同一前缀（决定/计划/打算/准备/约好）但目标不同（「决定去北京」vs「决定去上海」）→ 待确认。
- 其它：高度相似且否定词相反 → 待确认。

`pending` 条目不能直接确认或固定，必须在面板里选一条采用；另一条归档。处理动作可撤销。

### 跨层分歧（v0.7.0）

- 对照双方：登记事实层 manual 行 vs 原话证据层 chat_turn 行 + 近期工作记忆用户发言。
- 命中条件：文本/对象对齐达阈值，且同一槽位（地点、偏好极性、状态、对象取值）不同；对象与地点都不重叠的两条不判矛盾。
- 低置信：双方时间都不明（无具体日期）时只列低置信候选，不强行标高置信；开启「命中即标待核对」才把登记行标为 `suspected`。
- 裁决：`manual` 只在旁表留标注；`quote` 归档旧条、按原话重建登记条并记替代链；`both` 双方保留。原话证据层行在任何分支都不改写字段。

## 面板

- 记忆列表：类型、状态、分数、角色、剩余休眠天数。
- 展开原话：`quote`、`source_kind`、`source_event_id`。
- 每条可确认、固定/取消、纠正（摘要/内容、类型、标签；原话只读）、移除。
- 矛盾组单独置顶，逐条「采用这条」。
- 「撤销上一步」只撤销最近一次动作，不会把别的角色库一起回滚。
- 「导出 JSON」包含 `anchors`、`semantics`、跨层标注 `clarifications` 与最近 `working_window` 行 `working_memory`（默认 8 行），含原话和状态；单表最多 10000 条、合计 20000 条，超限会返回 `truncated` 与提示。
- 工作记忆卡片直接展示每个角色最近 `working_window` 行用户/助手原文（默认 8 行，两行约一轮，8 行≈4 轮对话；窗口调大后多出来的行同样可见、可逐条永久删除），并提示明文存储与模型传入。
- 单条可「永久删除」，不必等 30 天清理；「清空全部记忆」两次确认后清空数据目录里的所有角色库，包括当前没加载的库。
- 已移除条目单独列出，最多最近 120 条，可直接永久删除；总开关关闭后写入和召回都停用。
- 「未加载的角色库」只读列出磁盘上没挂载的库（角色名、条数、待确认、工作记忆行数、最后写入时间），点「载入这个库」才把该库挂进列表；启动时不会全量挂载。
- 删掉一条记忆后，若工作记忆里还留着同一句原话，会再问一次「要不要一起删」，弹窗先列出待删行的角色、时间和原文预览（最多 8 行）——工作记忆按文本相似匹配，可能命中相近但不是同一条的行，删前自己看一眼；不选就原样保留。
- 状态栏显示待确认条数，超过 7 天没处理会额外提醒（含最早一条等了多久）。
- 面板文案全部走 `i18n/`，跟随宿主 locale（`zh-CN` / `en` 各 247 键，含数值插值），代码里不写死中文；单个库维护失败只跳过它并记日志，启动与其他库维护照跑，总开关关闭时启动也不做沉降。

## 数据模型

| 表 | 作用 | 关键字段 |
|---|---|---|
| `anchors` | 时间线节点 | `ts, summary, quote, source_event_id, kind, status, score, last_confirmed_at, pinned, prev_id, next_id, cross_refs, conflict_status, supersedes_id` |
| `anchors_fts` | 锚点全文索引 | FTS5，`trigram` 优先、回落 `unicode61`；短查询走 `LIKE` |
| `semantics` | 偏好/事实/决定 | `content, quote, kind, status, score, last_confirmed_at, conflict_group, attach_anchor_id, cross_refs, conflict_status, supersedes_id` |
| `topics_edges` | 语义邻接 | `src, dst, weight`，按共享标签的 Jaccard 建边 |
| `wm` | 工作记忆环形窗口 | `ts, role, content`，默认保留 8 行（用户/助手各一行，约 4 轮） |
| `revisions` | 撤销台账 | `action, before_json, after_json, undone` |
| `clarifications` | 跨层标注旁表 | `ref_table, ref_id, quote_layer_table, quote_layer_id, note, decided_by, revision_id, clarified_at` |
| `meta` | 链表头尾指针 + 轮次计数 | `head` / `tail` / `turn_no` |

存储位置：插件私有数据目录，按角色分库为 `memory-<角色>-<sha256前8位>.db`；取不到角色名时沿用唯一已有的角色库，没有才用 `memory.db`，WAL 模式。老库启动时自动补列、回填 `quote=summary`，不会删数据；0.4.9 的 `memory-<角色>.db` 会在首次访问时迁到新哈希名。连接统一开 `PRAGMA secure_delete=ON`，删除时释放的数据库页被擦拭为零；FTS 表在 sqlite 3.44 及以上启用 FTS5 的 `secure-delete`，删除时直接抹掉旧段里的词条，低版本退回删除后 `optimize` 合并段；每次单条删除后再跑 `wal_checkpoint(TRUNCATE)` 截断 WAL 旧帧。单条删除不需要 VACUUM；只有「清空全部」会 checkpoint + VACUUM 回收文件。这个保证只到数据库页：导出 JSON、`*.migrated` 迁移备份、磁盘快照仍可能是明文。

## 配置

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关，关闭后写入与召回一起停用（不建新库） |
| `working_window` | `8` | 工作记忆保留行数（两行约一轮，0 表示不保留） |
| `anchor_threshold` | `0.3` | 建锚点阈值，越高越稀疏 |
| `max_anchor_summary_chars` | `140` | 摘要上限；原话证据不受此限 |
| `hot_recall_window_days` | `7` | hot 判定的召回观察窗 |
| `cold_after_days` | `60` | 多久未召回降到 cold |
| `dormancy_event_days` | `90` | 事件自动休眠天数 |
| `dormancy_preference_days` | `180` | 偏好/事实/决定自动休眠天数 |
| `max_recall_anchors` | `6` | 单次召回锚点上限 |
| `max_recall_semantics` | `12` | 单次召回偏好/事实上限 |
| `recall_char_budget` | `1200` | 按需召回字符预算 |
| `cross_check_on_write` | `true` | 写入新登记条目时对照原话证据与近期发言 |
| `cross_check_on_recall` | `true` | 召回时给待核对/分歧条目附提示 |
| `cross_check_mark_suspected` | `false` | 扫描命中是否回写 `suspected`；false 只报候选 |
| `cross_check_model_assist` | `false` | 预留：模型辅助复核，当前版本不调用模型 |
| `cross_check_align_sim` | `0.5` | 跨层对齐相似度阈值（0.2~1） |
| `cross_check_window_days` | `180` | 跨层时间窗（天），超出不作同一话题对照 |

## 打分规则

写入路径零模型调用，只认五类信号：

| 信号 | 权重 | 例子 |
|---|---|---|
| 显式记忆 | 0.45 | 「记住」「别忘」「很重要」 |
| 情绪波动 | 0.30 | 「焦虑」「崩溃」「特别开心」，强情绪额外 +0.15 |
| 首次知识 | 0.30 | 「第一次配置」「报错」「不兼容」 |
| 决策计划 | 0.25 | 「决定」「报名」「截止」「下周」 |
| 任务动作 | 0.10 | 「帮我排查」「提交」 |

疑问句、寒暄、极短句归零，只进工作记忆、不占时间线。偏好/事实片段不受锚点阈值限制，会单独留证据。

## 验收口径

1. 100 轮日常对话产出 3–8 个锚点。
2. 随机删除 20 个锚点后，链表无断点、无悬空指针。
3. 固定锚点不参与降级；事件 90 天、偏好 180 天后自动休眠。
4. 矛盾未处理前两边都不召回；处理后只有保留的一条 active。
5. 面板纠正、固定、移除、冲突处理都能撤销。

## 许可

MIT，见根目录 `LICENSE`。
