# LightGraph 下一阶段开发交接与需求维护总纲（Clean Agent Handoff）

> **更新日期**：2026-11-30｜**代码基线**：`main` @ `7a0055e0`（叠加 P0-0 基线止血与全栈缺陷修复）
> **用途**：承接原 `需求与Bug清单.md` 的全部有效需求（`REQ-01`～`REQ-10`）与持续回归契约，供后续开发 Agent 在统一入口下掌握系统架构、工程红线、真实交付状态、P0-0 基线止血项及后续架构演进事项。
> **关联总纲**：完整方案设计见 [解决方案设计.md](解决方案设计.md)，阶段验证流水见 [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md)，部署与操作说明见 [README.md](README.md)。

---

## 一、系统定位与当前架构全景

**LightGraph（`data-graph`）** 是一个面向企业多源数据（本地 Excel/CSV 文件、Gauss/MySQL 数据库表及挂载知识说明文档）的**目标驱动自主知识图谱构建与语义子图检索平台**，旨在沉淀跨源数据语义关联、补充下游 Agent 运行时缺失的业务语义上下文，完全领域无关（不写死行业、表名或字段名）。

```mermaid
flowchart LR
  subgraph S["1. 授权接入层 (sources/ + documents/)"]
    DB["Gauss / MySQL 只读短快照"]
    FILE["Excel / CSV 内存解析"]
    DOC["Markdown 知识与标准文档"]
  end
  subgraph C["2. 自主构图与并行融合层 (construction/)"]
    H["DeepSeek Harness 抽取单元\n(vendor/deepseek-harness/)"]
    M["并行工作流合并引擎\n(merger / overlap_patterns / projection_proposals / relation_fusion)"]
    P["不可变 Parquet 快照发布\n(nodes.parquet + edges.parquet + manifest.yaml)"]
  end
  subgraph R["3. 索引与可交付语义子图检索层 (retrieval/)"]
    SYNC["可断点续跑向量化 + 增量复用\n(sync.py / vector_local.py)"]
    IDX["SQLite 拓扑/词法库 + LocalNumpyVectorStore\n(scope 前置权限过滤)"]
    SUB["mode='subgraph' 多锚点剪枝引擎\n(Top-K 候选 / narrative / filter_bindings / YAML & MD)"]
  end
  subgraph W["4. Web 服务与工作台 (web/ + src/workbench/)"]
    API["FastAPI 项目服务 & 后台任务"]
    UI["Vue 3 工作台\n(WorkflowEditor / GraphCanvas / NodeInspector / RetrievalPanel)"]
  end
  S --> H --> M --> P --> SYNC --> IDX --> SUB --> API --> UI
```

### 核心代码入口地图

| 子系统 | 关键路径 | 职责 |
| --- | --- | --- |
| **配置与 Schema** | `src/lightgraph/runtime/config.py`, `schemas/RunConfig.schema.json` | 项目运行配置、合并策略、向量服务、预算限额（改配置字段必须同步静态 Schema） |
| **数据源与文档接地** | `src/lightgraph/sources/{gauss,mysql,excel,csv,reconnect,budget}.py`<br>`src/lightgraph/documents/{core,identity_contract,identity_explanations}.py` | 只读短快照、批量目录读取、分层超时、有界 3 次重连；Markdown 标准引用表与中文身份解释核验 |
| **抽取与执行器** | `src/lightgraph/construction/{runner,harness,tools,executor,models,mcp_server}.py` | DeepSeek Harness 驱动、`build-graph` skill、YAML 草稿校验与物化、SSE MCP 心跳 |
| **并行工作流与融合** | `src/lightgraph/construction/{workflow,merger,fusion,overlap_patterns,overlap_review,projection_proposals,relation_fusion,inheritance,graph_storage}.py` | DAG 并行单元执行、重叠模式审查、同源/跨表验证、`relation_fusion_mode`、`cross_table_alignment_mode`、跨项目冻结继承、Parquet 原子发布 |
| **标准化与图分析** | `src/lightgraph/construction/{node_standardizer,graph_analytics,graph_export}.py` | `StandardNodeView`、离线社区/PageRank、Semantica JSON / GraphML 导出 |
| **检索与语义子图** | `src/lightgraph/retrieval/{sync,vector_local,store_sqlite,semantic_subgraph,query,agent_context,retriever,planned,direct_hierarchy}.py` | 断点续跑向量化、权限前置 SQLite + Numpy 检索、`mode="subgraph"` Top-K 最小可交付上下文、Agent 上下文序列化 |
| **Web 与前端工作台** | `src/lightgraph/web/{app,execution,construction_graph,graph_batches,retrieval_jobs,analytics_jobs,sql_preview}.py`<br>`src/workbench/src/{App,WorkflowEditor,GraphCanvas,NodeInspector,RetrievalPanel}.vue` | FastAPI 路由、图谱分批传输、异步向量化与图分析任务、SQL 草稿预览、Vue 3 交互工作台 |

---

## 二、不可违背的工程红线与持续回归契约（Hard Invariants & Regression Contracts）

### 2.1 六条工程红线
1. **领域无关（Zero Domain Hardcoding）**：禁止在代码、提示词、分词或合并逻辑中写死业务表名（如 `dm_fin.*`）、业务列名、指标编码、评测题号或客户行业专有名词；一切实体类型、关系语义和映射均由输入目录、文档和图谱定义动态驱动。
2. **数据留存与跨运行边界（US-04 与 Harness 轨迹分层）**：正式发布的图谱分片、检索索引（SQLite/向量库）及 `agent_context` 严禁嵌入原始业务事实行，且严禁将活库（Gauss/MySQL）查询样本做跨运行缓存复用；单次构图运行工作区内，Harness 会话轨迹与超长工具调用的分页材料（`result-materials/*.json`）按审计与单次会话分页读取需求在本地运行目录留存，不得宣传为“进程全周期源查询行零落盘”。
3. **权限与作用域前置隔离（Scope-First）**：所有检索（词法、向量、桥接遍历、层级展开）、图谱渲染、导出与 Agent 上下文构建，必须在排序和聚合**之前**按授权 `scopes` / `business_context` 过滤支持；禁止受限别名或边暗中影响公共查询排名，禁止将互斥 `business_context` 的边拼成伪连通路径。
4. **合并安全边界**：默认策略保持严格保守（`relation_fusion_mode="preserve"`、`cross_table_alignment_mode="strict_contract"`）；跨表/跨源绝不凭裸同码或裸同名自动硬合并；不同身份域、含税/不含税限定冲突、同名异码（如 `booking` vs `order`）、三方无传递依据的局部重叠及作用域不匹配的实体必须保持独立。
5. **原子发布与向前兼容**：发布图谱、合并摘要、候选清单及检索索引必须整批就绪后再原子切换指针；历史配置、旧格式图谱与既有 API 契约（如 `mode="auto"/"search"/"hierarchy"`）不得破坏性回归。
6. **工作区边界**：严禁修改、删除或提交未跟踪的 `outputs/` 目录及客户本地 `.env`/历史实验数据；开发机与真实数据测试机隔离，**本地合成测试通过不等同于真实业务数据验收通过**。

### 2.2 核心需求总表（迁移自原 `需求与Bug清单.md`）

| 编号 | 需求定义 | 当前状态与验收边界 | 完成条件 |
| --- | --- | --- | --- |
| **REQ-01** | 授权范围内冻结已发布图，只抽新增或变化数据并融合实体、属性与关系；已确认身份、口径和人工裁决按适用版本延续。 | 基础显式继承、检查点复用和部分人工裁决保留已落地；完整增量加表人工确认流程按优先级后置（见 P1-6）。 | 展示变更影响并由业务人员确认模型调整；核对稳定标识、属性来源、类型演进、有效判异、重放撤销及权限收窄裁剪。 |
| **REQ-02** | 抽取单元有独立预算和检查点；分支 Agent 处理单元内重叠，合并 Agent 按类型、表列映射与关系模式审查多子图并应用到成员。 | 已统一融合与项目模型配置，支持稳定绑定 ID、单卡修订、失败隔离与换库拒用旧检查点；真实 ICT 数据同输入增益仍待现场重验。 | 在同一批抽取产物上证明合并 Agent 实际增益，分别给出单元内/跨单元正确归并、漏合和误合，并与全量重建对账。 |
| **REQ-03** | Gauss 短快照与有界重连，按阶段记录耗时；原始查询行仅驻留内存（US-04）；目标规模下图加载与查询可用。 | 已实现短快照、批量目录比对、分段计时与超 10 万记录磁盘视图缓存；全图内存流式化与真实大表压测待推进（见 P1-5 / P1-8）。 | 实测冷读、热读、翻页、按 ID 查询和并行构图的耗时、峰值内存及排序规则一致性，核实原始行留存边界。 |
| **REQ-04** | 自然语言或长段文本作为检索主入口，识别实体、条件和路径，返回授权子图、业务解释与出处；真实向量服务按配置增加召回。 | 已落地 SQLite + 本地 Numpy/Qwen 向量检索与 `mode="subgraph"` 可交付上下文；正通过 P0-0～P0-2 完成契约收敛与现场验收。 | 已融合对象返回统一身份与互补属性依据；同名异码与同型口径差异可澄清；“仅通用知识”与访问权限贯穿全链路。 |
| **REQ-05** | 节点详情以名称、身份标识、业务属性、别名、上下游及实际来源表列为主，技术结构按需展开；画布使用轻量摘要。 | `StandardNodeView` 与 `NodeInspector` 已落地，子图拓扑与主视图一致性持续保持。 | 多表贡献字段可追溯各自物理来源；前端、检索与发布图显示同一对象和关系。 |
| **REQ-06** | 源码和依赖可以独立归档、校验与恢复。 | 已有版本化交付清单与运行基线采集工具（`run_baseline.py`）。 | 按版本文件摘要核对代码和前端资源，在独立目录验证恢复并记录实际运行版本。 |
| **REQ-07** | 融合适应无主外键宽表，支持异名类型、异构资料、属性互补和身份声明差异，业务表名、码段和标签保持数据化。 | 已支持同物理观察、Markdown 引用表、版本化字典与中文身份解释；正修复中文规范词误杀与同字面缩写阻断（P0-0）。 | 用未参与编规则的业务轴验证泛化；含税/不含税、独立目录同码、同名异码保持独立；资料不足列明具体缺项。 |
| **REQ-08** | 对同一业务事实的同义关系与明确反向关系进行融合，保留各分支原始支持；不同方向含义、层级、时间或口径分别表达。 | 已实现 `relation_fusion.py` 与投影元组凭证；正修复跨期环检测误判与定义变体提升不变量（P0-0）及普通关系 `__def_` 收敛（P0-3）。 | 核对原边去向、实际端点、限定条件与来源；查询返回统一业务事实且可展开全部可见依据。 |
| **REQ-09** | 组织多路并行实验，覆盖抽取、合并、发布、检索和工作台，测出真实业务效果。 | 已完成合成四分支生产工具对照与评分器；真实 ICT 四分支抽取、H 批样本及 15 题检索评测待测试机复验（P0-4）。 | 冻结来源、检查点、模型、策略和真值，分别报告抽取与合并收益、误合/漏合与关系对账，未知项独立分母。 |
| **REQ-10** | 对历次代码审查逐项修复，清理失效代码、测试和注释，持续维护有效的需求与实现说明。 | 本文件承接统一维护职责；双栈历史模块减债见 P2-10。 | 每个问题对应修复位置、回归用例和验证范围；文档真实反映已实现、已验证及待完成内容。 |

### 2.3 持续有效的 11 条业务回归红线（任何改动不得破坏）

| 回归场景 | 必须保持的正确行为 |
| --- | --- |
| 同批次有 `A1→B1`、`A2→B2` 两笔付款，两端都允许多值查找 | 正式关系只包含实际配对的两对，各自能回到同一条获准读取的明细。 |
| 同项目、同码的“销售额”分别以含税和不含税区分身份 | 保留两个对象及各自口径，自动对齐和模型提议均核验身份限定；检索候选不抹杀同类型口径差异。 |
| 两份材料声明各站独立编号，编码和名称恰好相同 | 保留独立身份，共同文档引用不能覆盖独立编号范围。 |
| 两张表有独立依据指向同一实体，普通服务关系不同 | 合并实体，保留两侧关系、互补属性和各自来源。 |
| 单元 A 的输入或环境 DSN 变更后只重试单元 B | 拒绝复用过期的 A；重试受影响单元后与相同输入的全量重建对账。 |
| 继承图或调整权限 | 身份定义、证据引用和仍有效的人工判异同步保留，返回内容严格遵守新权限。 |
| 发布摘要或候选清单写入失败 | 读者仍能取得同一旧版本的完整图及附属报告，全部就绪后再原子切换当前版本。 |
| ERP 和 CRM 各有一张短名为 `items` 的表 | 在项目目录判定文档适用表，再按单元授权使用。 |
| 显式选择“仅通用知识”，问句含具体项目名 | 检索和 Agent 上下文严格遵守显式通用范围。 |
| 工作簿中有日期时间、同字面的文本和错误单元格 | 身份保留值的原始类型，引用错误单元格时给出原因，显式文本保留原值。 |
| 离线评分读取图文件 | 仅对评估器支持且信息完整的图结构评分，格式缺项明确报错。 |

---

## 三、当前已交付基线（截至 `7a0055e0` + P0-0 止血修复）

- **自主构图与并行工作流**：DeepSeek Harness 抽取内核 + 多单元并行 DAG 编排 + 单元幂等重跑 + 跨项目显式授权继承 + 不可变 Parquet 分片发布（`nodes.parquet` / `edges.parquet`）。
- **合并收敛策略体系**：`relation_fusion_mode`（`preserve` / `coalesce_verified_hierarchy` / `coalesce_verified`）、`cross_table_alignment_mode`（`strict_contract` / `same_source_verified_names`）及混合多 `source_id` 重叠卡自动拆分。
- **可断点续跑的本地向量化**：支持 OpenAI-compatible 嵌入网关兼容回退（默认 `Qwen/Qwen3-Embedding-0.6B` 1024 维）、批次级持久化检查点与跨图谱构建去重文本向量复用。
- **`mode="subgraph"` 多锚点剪枝语义子图与最小可交付上下文**：抗 Hub 1–3 跳上下文一致桥接、分组层级有向下钻摘要（`hierarchy_expansions`）、Top-K 候选子图（支持跨类型与同类型口径消歧）、`include_data_bindings` 严格逻辑/物理隔离、精确 `列=值` `filter_bindings`、`yaml_context` / `markdown_context` 导出及 CLI `--mode subgraph` 支持。

---

## 四、当前架构待推进事项清单（按优先级排序）

### P0 · 高优先级（基线止血与核心交付能力）

#### 0. P0-0 · 基线正确性止血与跨子系统核心 Bug 修复（✅ 已完成代码止血与全量回归验证）
针对独立代码审计在 `7a0055e0` 上实测确认的新增与存量高危缺陷，已完成以下全部止血修复并固化回归用例（见 `test_semantic_subgraph_retrieval.py`、`test_semantic_merge_repair_regressions.py`、`workflowAndRetrieval.test.ts`）：
- **检索与上下文契约止血**：
  1. 修复 `semantic_subgraph.py` 中 `_node_filter_values` 复合主键 `zip` 顺序错配与无物理列时泄漏逻辑键名问题，严格依据观测 `source_identity` / `original_key_values` / `identity_key_names` 绑定物理列；修正 `single_table_sufficient` 判定，禁止在跨表外键端点缺少本表过滤绑定时伪报“单表可出数”；
  2. 修复 `include_data_bindings=False` 在 `difference_note`、返回节点/边及 `agent_context` 中泄露物理表名的问题；
  3. 修复 `expand_kind_from_anchors` 无视 `hierarchy_orientation` 将父节点误报为叶节点下属、以及多锚点查询被全局指标节点劫持/吞没第二锚点展开的问题；补齐桥接与展开阶段的 `business_context` 兼容性核验；
  4. 修复 Top-K 候选子图 `seen_sigs` 仅按 `clean_kind` 去重导致同类型不同实体（如含税 vs 不含税）备选子图被抹杀的问题；修复词法 `'contains'` vs `'substring'` 拼写死代码、`max_nodes`/`max_edges` 保连通预算截断、否定排除词过滤、向量超时降级词法、4～8 字残差词误切碎、`semantic_grounding.py` 漏调 `embed_queries()`、`definitions.py`/`store_sqlite.py` 选定 `business_context` 时丢失公开类型说明、`mentions.py` 虚词子串误杀专名解析、`agent_context.py` 五重冗余膨胀与 `selection`/`bridge_nodes` 缺失、`sql_preview.py` JSON 围栏与超时等待竞态、`local_embed_server.py` 微批限流与 Bearer 校验、以及 `cli.py` 漏注册 `--mode subgraph`。
- **构图、融合与文档接地止血**：
  5. 修复 `fusion.py:prepare_graph` 应用显式 `EntityFusionRule` 时漏同步 `identity_scope` 导致被拆回 `__def_` 变体 0 合并；
  6. 修复 `documents/identity_contract.py`（`_PROSE_RESTRICTION` 遇“过滤条件/是否有效/分别记录编码”及 `VARCHAR2` 误清空整节引用表）与 `documents/identity_explanations.py`（`_QUALIFIED` 误杀国标规范用语“必须/应当/遵循”及跨章节连坐）；
  7. 修复 `projection_proposals.py` / `overlap_patterns.py` 对独立名称列字面值等于编码（如 `SSD`/`ICT`）实体的误拒；修复 `relation_fusion.py` 环检测丢弃 `supports`/`business_context` 造成跨期伪环及提前提升类型名破坏变体不变量；修复 `harness.py` `watch` 守护线程异常防护与 `query/compiler.py` 派生别名大小写碰撞。
- **Web 服务与工作台前端止血**：
  8. 修复 `analytics_jobs.py` Windows `io_path` 匹配失效与 `status()` 配置错配、`graph_view_cache.py` 删除项目缓存清理联动、`execution.py` `retry_unit`/`resume` 凭据校验与锁保护、`app.py` `CORSMiddleware` 包裹顺序、`saved_connections.py` `edit_stamp` 锁保护；修复前端 `App.vue` `clearModelCredential` 会话初始化、`RetrievalPanel.vue` `'none'` 状态与子图 `:business-context` 透传、`WorkflowEditor.vue` 节点重命名重复 `edge_id` 与中文 `inherit_id` 转换失败。

#### 1. P0-1 · 检索数据落点补齐「目标表完整目录元数据」与「跨表 JOIN 建议」
- **现状与锚点**：`semantic_subgraph.py` 目前仅汇总已入图的 `key_columns` / `property_columns`；数仓宽表中未映射成图属性的金额/数量度量列、时间分区列及表/列物理注释位于 `physical_catalog.yaml` 中尚未进入检索索引，且 `single_table_sufficient=False` 时缺少显式 `join_hints`。
- **建议实现**：在 `retrieval/sync.py` 将授权表列元数据（不含业务行）写入 SQLite 辅助表 `kg_table_catalog`；在 `include_data_bindings=True` 时补充候选度量/时间列与注释，并仅依据已核实图谱实体映射键生成跨表 `join_hints`。

#### 2. P0-2 · 统一 `mode="auto"` 与 `mode="subgraph"` 路由，升级 `sql_preview` 并规划外部 Agent 运行时 MCP 接口
- **现状与锚点**：`query.py` 仍并行维护严格 `mode="auto"`（`planned.py`）与高召回 `mode="subgraph"`；`web/sql_preview.py` 尚未专门消费修复后的 `subgraphs[]`、`filter_bindings` 与 `gaps`，且外部运行态 Agent 尚缺少独立的 Retrieval MCP Server / Tool SDK。
- **建议实现**：在 `mode="auto"` 无模型解析器或缺同行见证退化时可控融合 `semantic_subgraph`；升级 `sql_preview.py` 消费精简可交付上下文并支持显式缺口声明；对外封装只读 Retrieval MCP 工具集支撑下游 Agent 动态查询。

#### 3. P0-3 · 合并层根治普通二元关系因描述措辞差异分裂为 `__def_<hash>`
- **现状与锚点**：`construction/fusion.py`（`mark_relation_meanings`）对普通二元关系的 `description` 文本做精确哈希，两路并行抽取措辞微差即在存储层分裂为两个 `__def_` 关系类型。
- **建议实现**：区分“同源同列、同端点结构契约的普通同义关系”与“真异义关系（如 `owns` vs `cites`）”，在合并层收敛冗余变体，同时保持 `test_definition_variant_retention.py` 真异义保护不回归。

#### 4. P0-4 · 测试机真实 ICT2 数据端到端复验
- **需核验指标**：在 P0-0 止血修复合入后，于测试机 ICT2（8,289 节点 / 13,491 边 / Qwen3-0.6B 索引）复验 15 道评测题（耗时、噪声槽拦截、分组有向下钻、同型/异型 Top-K 候选与精确过滤绑定）及 `merge_1` 混合来源拆卡收敛效果。

---

### P1 · 中优先级（架构扩展性与企业生产闭环）

#### 5. 突破全图内存天花板、消除切片向量冗余复制与生产级检索存储适配
- 评估基于 DuckDB / PyArrow 按 scope 流式读取过滤；将 `LocalNumpyVectorStore` 改造为“唯一卡片向量矩阵 + `(scope_ref, card_id)` 映射表”以消除多切片重复拷贝膨胀，并扩展可插拔 `pgvector` / Qdrant 后端与挂载 Markdown 文档段落级索引。

#### 6. 完整「增量加表与人工确认」业务闭环（REQ-01）
- 打通“新表/变更表引入 → 影响面 Diff 预览 → 人工确认/判异/撤销回放 → 原子发布新版本”端到端流程。

#### 7. 无外键宽表跨分支融合质量评测与跨异构源对齐闭环（REQ-07 / REQ-09）
- 在 P0-0 修复文档校验器正则误杀的基础上，补齐中文材料到 `identity_explanations` 的抽取引导提示词，评估受控证据下的跨异构 `source_id`（DB ↔ Excel/CSV）与已验证 `EndpointLookup` 边参与对齐，完成 H 批正反例基准收口。

#### 8. 真实 Gauss / MySQL 大规模现场压测与 Windows 实机验收（REQ-03）
- 实测亿级宽表投影、24 表并行工作流容量曲线、数据库排序规则与宽投影合并对账及 Windows 实机长路径验收。

---

### P2 · 长期规划与技术债清理

#### 9. 本体（Ontology）构建 Skill 与正式问数 Agent 应用扩展
- 扩展轻量类继承/逆关系公理支持与下游可执行问数 Agent 闭环。

#### 10. 双栈历史遗留模块解耦与仓库减债（REQ-10）
- 将 `sdk_transport`、`BudgetAllocator`、`token_estimation`、`_comment_quality`、`goal` 等通用基础组件从 `discovery/` 下沉至 `runtime/`，切断新栈对 `discovery/` 的反向导入；清理 16 个不可达死模块、`workbench_prototype/`、`pipeline.py` 历史死代码，迁移或清理失效 `examples/`，并将 `design/lightweight_graph/` 过程性流水文档归档至 `history/`。

---

## 五、标准开工检查与回归验证命令

```bash
# 1) 环境检查与工作区确认（切勿改动或提交 outputs/）
.venv/bin/python scripts/bootstrap_harness.py --check
git status --short

# 2) 检索与语义子图 + 合并融合核心回归
.venv/bin/python -m pytest -q \
  src/lightgraph/tests/test_semantic_subgraph_retrieval.py \
  src/lightgraph/tests/test_semantic_merge_repair_regressions.py \
  src/lightgraph/tests/test_definition_variant_retention.py \
  src/lightgraph/tests/test_projection_proposals.py \
  src/lightgraph/tests/test_batch_overlap_patterns.py \
  src/lightgraph/tests/test_agent_configuration.py \
  src/lightgraph/tests/test_*retrieval*.py

# 3) 完整后端回归
.venv/bin/python -m pytest -q

# 4) 前端测试 + 类型检查 + 生产构建
cd src/workbench && npm test && npm run build
```
