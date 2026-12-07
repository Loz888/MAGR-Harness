# MAGR Memory Intelligence v2 — 完整实施任务书

**主题：离线完整索引、BGE M3 Hybrid 检索、长期记忆自动整理、Episodic 派生 Procedural**  
**日期：2026-12-07，Asia/Shanghai**  
**状态：待本地实施；本文件不包含已完成或已通过验收的声明。**  
**配套：MAGR-Memory-Intelligence-v2-Goal-Prompt.md**

## 0. 执行摘要

将 MAGR-Harness 的记忆系统升级为一条可以持续运行、自动整理、可追溯并可恢复的链路：

1. 业务运行产生具有归属、版本和收据的来源事件。
2. 独立记忆作业调用已有授权的 LLM，提炼 Episodic、Semantic 或 Procedural 候选。
3. 程序检查来源、结构、范围、冲突和适用规则，自动接纳合格内容。
4. 后台生成完整正文检索投影、BM25 倒排索引与 BGE M3 dense 向量。
5. 在线对查询编码，在全部授权有效语料上执行 BM25 + Dense + RRF。
6. Host 记录记忆的实际采用和相关结果；达到独立成功门槛后，归纳并验证 Procedural 候选。

本地 Codex CLI 必须完成代码、迁移、运行接线、测试和交付。不能只提供设计稿，不能仅把旧候选数 64 调大，不能仅替换 embedding 类名。

以下数字中，模型规格来自官方资料；candidate_k、阈值和验收目标属于本任务的初始工程配置。它们不代表已经测得的性能或模型质量。

## 1. 需求与范围冻结

### 1.1 用户已经确定的要求

| 编号 | 必须实现的行为 |
|---|---|
| R01 | 离线为完整长期记忆集合建立检索数据与向量索引，支持历史回填和后续增量同步。 |
| R02 | Embedding 统一为 BAAI/bge-m3；正常在线路径禁止混入旧 300/384 维或其他旧模型向量。 |
| R03 | “在线全量检索”明确为 Hybrid：真实 BM25 + BGE M3 Dense + RRF，覆盖全部授权、有效记录。 |
| R04 | Working Memory 不进入长期记忆持久化和检索索引。 |
| R05 | Episodic、Semantic、Procedural 由 LLM 自主摘要、分类并通过程序校验后存储，取消默认人工逐条确认。 |
| R06 | Episodic 的真实复用需要留痕；达到门槛后可派生 Procedural。 |
| R07 | 默认沿用至少 3 次独立成功经历；明确计数为原始成功 1 次 + 至少 2 次独立成功复用。 |
| R08 | Episodic 和 Procedural 保持语义边界；晋升派生新记录，保留来源经历、失败反证和版本关系。 |
| R09 | 个人记忆保持独立用户/租户/项目边界，不因统一模型而混入工程记忆。 |
| R10 | 提供可以由本地 Codex CLI 持续执行的实现、验证、迁移和恢复流程。 |

**最新要求覆盖旧设计中的默认人工记忆确认门禁。** 不得继续以 Semantic、Procedural 或 high_risk 字段为理由要求用户逐条批准记忆存储。自动校验不通过时应待验证、隔离或拒绝；外部动作、付费调用和工具权限仍遵守原有授权。

### 1.2 本轮范围

- 主要改造工程记忆三类长期记录及其写入、检索、使用、派生链路。
- 将本 Harness 实例中的旧知识库 embedding 在线路径一并纳入 BGE M3 迁移，避免共享 provider 仍调用 spaCy 或旧维数模型。
- 个人记忆保留独立表和现有写入/修订语义，新增或适配独立命名空间的 Hybrid 索引；工程自动抽取不能未经所属用户授权写个人记忆。
- 继续使用 PostgreSQL + pgvector。Redis 只能作为可重建缓存，CAS 保存不可变正文和证据。
- 不新增跨机器调度产品、不重做全部 Agent 编排、不扩展为全系统知识图谱，不在本卡引入 ColBERT 或 BGE sparse 新实验。
- 不自动修改相邻仓库，也不在宿主机搜索并删除其他项目的向量数据。“全项目迁移”指本次指定 Harness 数据实例中盘点确认的授权项目集合。

### 1.3 对“完整”的定义

完整检索语料 = 某个明确水位下，指定命名空间中全部应被索引的有效长期记忆与其完整可检索内容。

允许有界 top_k、每路 candidate_k、重排数和上下文预算；禁止在建立检索候选之前按“最近 N 条”丢弃其余语料。索引覆盖 100%、ANN 对 exact 的召回率、业务相关性是三个不同指标，必须分开报告。

新记忆异步入索引存在延迟。返回结果必须携带索引水位、源水位、待处理数和 freshness。需要读到刚写入记录时，客户端可以要求 wait_through_revision；超时明确返回 MEMORY_INDEX_NOT_READY，不能伪称已经包含最新全部记忆。

## 2. 已核对的源码基线与必须修掉的问题

### 2.1 基线使用规则

公开核查 SHA：

~~~text
6a6b19664596a1ed212ea2d51f8205dabfe5a442
~~~

这是 2026-11-27 的 main。实施前核对本地 HEAD、remote、dirty 状态、已存在的工作分支及当前依赖。不得为匹配这个 SHA 而重置用户本地代码。

本次读取时：

- experiment/memory-intelligence-v2 与 main 指向相同 SHA。
- PR #1 是另一条未合并升级分支；不因其 CI 通过就自动并入本任务。
- experiment/context-compaction-v2-256k 只增加任务书和协议，不应视为已经实现的运行时能力。

### 2.2 源码约束表

| 现状 | 已核对位置 | 本任务要求 |
|---|---|---|
| MemoryWriter 按 semantic/procedural/high_risk 要求人工确认 | memory/write.py，MemoryWriter.validate/write/_requires_confirmation | 改为受控 LLM proposal + 自动 admission，保留来源和作用域校验。[S01] |
| 四类记忆有独立 detail，内容为 append-only | memory/model.py；0021_memory_schema.sql | 沿用不可变内容和显式生命周期；复用次数放新账本，不原地改 detail。[S02] |
| Working 绕过 Writer 写 CAS 和 PostgreSQL | repository_analysis/memory_loop.py，record_working；agent.py 调用点 | 替换为进程内 Working，不得只修改 Writer。[S03] |
| 分析入口未注入 embedding | repository_analysis/memory_loop.py，AnalysisMemory._view | 接入统一 Hybrid SearchService。[S03] |
| 召回先取最新 64 条 | memory/retrieval.py，_load；memory/store.py，recall | 去掉预先截断的检索路径；管理页面分页接口可保留分页语义。[S04] |
| _document_text 未读取 CAS 摘要正文 | memory/retrieval.py，_document_text | 离线读取校验正文、recipe 和结构化内容后建完整投影。[S04] |
| 每次查询重算候选文档向量 | memory/retrieval.py，_dense | 在线仅编码查询，文档向量来自离线/增量索引。[S04] |
| 默认 fixture、本地 spaCy 均为 300 维 | rag/embedding.py；settings.py；knowledge/store.py，backend | BGE M3 真模型成为正常模式；fixture 仅保留在明确测试路径。[S05] |
| 旧人工确认入口写 knowledge.memories | context/store.py，preview_memory/confirm | 适配到统一来源与 admission；保留历史人工来源语义，不伪造 confirmed_by。[S06] |
| 终态业务 Run 无法借用模型执行权 | coordination/engine.py，reserve_call/typed_model_result/record_model_input | 后台记忆整理要有自己的 job 执行权和预算。[S07] |
| 个人记忆有独立 owner、版本和项目授权 | general_agent/personal_memory.py；0062_personal_memory.sql | 索引、缓存和召回继续独立，禁止跨用户混用。[S08] |
| knowledge.snapshot_chunks.embedding 是未限定维数的 vector | 0008_r4_knowledge.sql | 先盘点实际列与记录维度；不要假设全库都是 vector(300)。[S09] |
| Compose 锁定 pgvector 0.8.1 / PG16 | deploy/compose.yaml | 本轮以现有锁定版本能力实现，升级扩展需单列理由及验证。[S10] |

不得改写旧迁移文件以修复 schema。新迁移使用当前本地尚未使用的编号，并保留迁移 checksum 的原约束。

## 3. 四类记忆的存储语义

### 3.1 Working

内容：当前任务临时目标、近期观测、尚未确认的推理草稿、待执行步骤、临时工具结果视图。

要求：

- 当前进程内持有，按 Run 生命周期释放，不能作为跨会话可召回记录。
- 不创建 knowledge.memory_records(memory_kind='working')、memory_working、记忆摘要 CAS、长期候选 payload、BM25 文档或向量。
- 修改 AnalysisMemory.record_working 和 RepoAnalysisAgent 的 working_memory_id 依赖；不得通过换表名继续保存相同长期记忆。
- 重启后通过权威执行事件、工具回执和必要 checkpoint 重建临时视图。
- 原有执行证据、模型调用关联和恢复 checkpoint 继续保存；本任务不等于禁止所有业务日志或取消 durable execution。
- 不把推理草稿当成 Episodic 自动存储。Episodic 从外部可核对的动作和结果提炼。

历史 Working：盘点并从活跃记忆与所有检索代中退出。物理清理必须检查 FK、不可变触发器及共享 CAS 引用；采用限定于旧 Working 的迁移，不全局关闭内容保护。非 Working 的审计/恢复证据不能误删。报告历史留存数、退役数和可安全清理数，不把“没有新写入”写成“历史字节全部删除”。

### 3.2 Episodic

回答“某次任务在什么环境里做了什么，发生了什么结果”。

最小结构：

- 来源任务家族、task/run、输入版本、仓库与 commit、环境指纹。
- 目标、已观察问题、实际动作或步骤、相关工具/测试回执。
- 成功、失败、部分完成或未知结果；不能只记成功。
- 实际经验摘要、失败条件、来源证据、事件时间。
- 原始内容版本、生成模型/提示词版本和来源集合哈希。

LLM 可压缩和归纳经历，但不得把尝试过的动作写成已成功，也不得将未知发布结果改写为已发布。

### 3.3 Semantic

回答“在某个范围和版本内，什么事实成立”。

以原子事实为单位保存 subject/predicate/object、适用范围、来源、有效期和版本。例：“这个项目锁定 Python 3.12”“某接口要求 request_id”。

规则：

- 一条摘要可产生多条原子事实，也可不产生记忆；不强制每轮写入。
- 区分 user_provided、mechanical、llm_derived；模型生成不等于机械验证。
- 来源支持、真实性和置信度分开。验证引用存在不等于证明自然语言蕴含。
- 同实体/谓词在重叠范围出现冲突，保留双方证据；只有明确的新版本或权威修订才能自动 supersede。不得仅按最新时间覆盖。
- 无法裁决时进入 conflicted/quarantined，默认不作为确定事实注入。
- “某事实被使用三次”不会自动成为 Procedural。

### 3.4 Procedural

回答“在明确条件下，应采用哪些可复用步骤，以及如何判断成功或停止”。

必须有：

~~~json
{
  "purpose": "要解决的问题",
  "preconditions": ["适用前提"],
  "scope": {"project": "由Host绑定", "repository": "由Host绑定"},
  "environment_constraints": ["已被证据覆盖的版本和环境"],
  "steps": [
    {"step_id": "s1", "action": "步骤", "expected_observation": "预期观察"}
  ],
  "success_checks": ["与目标相关的验证"],
  "stop_conditions": ["不适用、失败或需升级处理的条件"],
  "source_episode_refs": ["真实且可读取的来源版本"],
  "counterevidence_refs": [],
  "validation_receipt_refs": [],
  "strategy_lineage_id": "由Host维护"
}
~~~

LLM 可以生成候选；活跃 Procedural 必须经过第 9 节资格与验证流程。active 表示可作为经验被召回，不表示获得执行权，也不表示脚本可跳过 Harness 审批。

### 3.5 生命周期分层

不要把索引状态、内容可信度、审核状态和记忆生命周期塞进一个 status。

| 层次 | 建议状态 |
|---|---|
| 来源作业 | queued / claimed / known_result / blocked / failed / completed |
| 候选接纳 | proposed / accepted / quarantined / rejected / pending_validation |
| 记忆生命周期 | active / superseded / stale / revoked |
| 检索准备 | pending / indexed / failed / tombstoned |
| Procedural 验证 | candidate_draft / validating / validated / active / suspended / retired |

复用现有枚举时新增兼容字段或新表；不能让旧 reader 将 pending_validation 当 active。

## 4. 数据模型与不可变身份

以下是应实现的逻辑实体。允许按仓库惯例合并合理的表，但不可丢失约束。新增文件、类和表名均为本任务建议，并非声称当前已存在。

### 4.1 身份映射

- 现有工程记忆的内容修订通过新的 memory_id 和 superseded_by 表达。可将现有不可变 memory_id 映射为 memory_revision_id；不要假装旧表已有整数 version。
- 新增 logical_memory_id/lineage 仅用于关联同一记忆的修订，不改变旧证据 ID。
- 个人记忆以现有 memory_id + version 为不可变修订标识。
- namespace 必须由服务端身份决定。工程范围映射实际 project/repository/actor、成员关系和实例/租户；个人范围映射 tenant_id/user_id/project_id。
- LLM 输出中的 tenant、owner、scope、run_id 和 evidence_id 必须被 Host 校验或从可信 envelope 注入，不能成为授权依据。

### 4.2 必要实体

| 实体 | 最小字段/约束 |
|---|---|
| memory_source_events | source_event_id、来源类型、task_family_id、task/run/version、scope、evidence/receipt refs、source_hash、policy_version；幂等来源键。 |
| memory_jobs | job_id、source_event_id、job_type、input_hash、lease_owner、lease_epoch、lease_deadline、attempt、status、next_retry_at、reason；受控 claim。 |
| memory_model_calls | job_id、step_key、request_hash、模型标识、reserved/actual cost、usage、provider_request_id、prepared/dispatched/known/unknown、结果 hash。 |
| memory_candidates | candidate_id、job_id、结构化内容、来源片段/字段映射、admission_status、reason_codes、risk_tags、prompt/schema/model version。 |
| memory_payloads_v2 | memory_revision_id、类型化内容/CAS hash、字段来源、生成元数据；内容不可变。 |
| memory_derivations | child revision、parent revision/source event、关系类型、证据、派生策略版本；拒绝环路和跨越权 scope。 |
| memory_namespace_revisions | namespace、事务性 revision；用于可靠变更序列和缓存失效。 |
| memory_index_changes | namespace、revision、来源修订、upsert/revoke/supersede/delete、source_hash；与源写同事务落账。 |
| memory_index_generations | generation_id、scope、模型与检索配置指纹、状态、源快照、水位、manifest hash、验证报告 hash。 |
| memory_search_documents | generation、corpus_kind、source_revision_id、document_id、正文投影版本、原文/投影哈希、ACL/生命周期投影。 |
| memory_search_chunks | document/chunk ID、段落/字段定位、text、text_hash、token_count、parent；不丢长文尾部。 |
| memory_search_vectors | generation/chunk/content_hash、embedding_signature、vector(1024)；禁止 NULL/零/非有限向量。 |
| memory_term_postings/stats | generation/namespace/term/chunk、tf、文档长度、df、N、avgdl；支撑真实 BM25。 |
| memory_active_indexes | namespace/corpus_kind、generation、pointer_version、indexed_revision；CAS 原子切换。 |
| memory_usage_events | 记忆修订、任务家族、实际请求、步骤/动作、收据、阶段、结果、时间与 verifier_version；追加型账本。 |
| memory_strategy_lineages | 同一方法族身份、成员/派生关系、当前候选、资格策略版本。 |
| memory_promotion_attempts | lineage、support_set_hash、candidate_hash、反证集、验证收据、状态；并发唯一键。 |

### 4.3 一致性要求

- 每个来源事件及其整理作业有唯一键；重复事件不得重复写记忆或重复收费。
- 模型、BGE 推理和工具执行均在数据库事务之外。
- worker 提交前重新核验 lease epoch、输入 hash、scope/权限、来源有效性和目标 generation。
- 迟到结果不能覆盖新源修订、新模型 generation 或已撤销记录。
- 旧 append-only detail 不允许通过 UPDATE success_count 绕过保护；统计由 usage ledger 派生。
- source_events、index_changes、usage_events 可独立回放并校验幂等。
- tombstone 和权限变更即时影响新请求的准入；不能等待慢索引作业才阻止旧内容。

## 5. BGE M3 编码服务

### 5.1 冻结配置

官方模型卡确认 BGE M3 dense 维数为 1024、最大输入长度为 8192 tokens，同时支持 sparse 和 multi-vector；本任务先只使用 dense。BGE sparse 权重不能冒充 BM25。查询不沿用旧版 BGE 的 instruction 前缀。[S11][S12]

~~~yaml
embedding:
  provider: bge_m3
  model_id: BAAI/bge-m3
  revision: RESOLVE_AND_PIN_DURING_MI2_02
  dimension: 1024
  pooling: cls
  normalize: true
  distance: cosine
  query_prefix: ""
  passage_prefix: ""
  query_max_tokens: 512
  passage_max_tokens: 1024
  return_dense: true
  return_sparse: false
  return_colbert_vecs: false
  device: cpu
  precision: fp32
  batch_size: 4
~~~

说明：

- 上述 512/1024 是本任务明确配置的默认处理预算；不是模型的能力上限。长文通过完整切块覆盖，不能静默截断。
- 检测 tokenizer 实际长度，计入特殊 token。过长 query 默认返回明确的 QUERY_TOO_LONG，或使用另外冻结的查询拆分策略；不能悄悄裁掉约束。
- 官方 SDK 的默认长度也可能为 512，必须显式传参；不能写“支持 8192”却实际默认截断。[S13]
- 实际模型 revision、权重文件哈希、依赖锁、tokenizer 和后端指纹必须在实施时取得。未解析的占位值不能进入最终验收。
- CPU/fp32 是可复现基线；GPU/半精度可按本机能力另测。不得假定用户的 AMD 4GB 环境支持 CUDA，也不得保证未经实测的长序列大批次性能。

### 5.2 Provider 接口

显式分离 encode_queries 与 encode_documents：

- encode_documents 仅允许离线或增量 worker 使用。
- encode_queries 用于在线请求，输出与 active generation 相同的 embedding_signature。
- 每次响应包含 signature、维度、向量数、实际 token 数和是否发生截断；本任务正常路径禁止未声明截断。
- 拒绝空向量、NaN、Infinity、维度/数量不匹配；query 与 passage 不能切到不同模型。
- 模型常驻、有界队列和批处理，不在每次 HTTP 请求中重新加载权重，不让多个 FastAPI worker 无控制地各装一份模型。

建议使用独立常驻本地 embedding worker，API 和索引器共享其 Provider 客户端。具体采用现有进程边界或受认证 loopback HTTP，由 MI2-02 按最低改动成本固定；不能向外网无认证暴露私人正文。

embedding_signature 至少覆盖 model_id、revision、权重/配置校验、tokenizer、pooling、归一化、维数、前缀、长度和受验收的推理后端/精度。相同 1024 维不代表可混查。

### 5.3 安装和打包

维持运行包与离线评测包分离。BGE 依赖提供锁定的可选 runtime profile/专用环境；评测代码不混入服务 wheel。API 启动不能在 import 阶段联网下载模型。

提供模型准备与校验命令。缺模型时 memory readiness 明确不可用，禁止静默换回 spaCy/fixture。轻量 schema/API 单测可以显式 fixture；真实 embedding 验收必须加载 BAAI/bge-m3。

## 6. 离线完整索引与持续增量

### 6.1 输入来源

盘点并纳入：

- 当前有效 Episodic、Semantic、已激活 Procedural。
- 经明确映射导入的旧 knowledge.memories，去除与新记录重叠的来源身份。
- 独立个人记忆命名空间中的 active 版本。
- 本 Harness 实例已有知识库文档/快照的 BGE M3 迁移范围；文档知识与经验记忆保持 corpus_kind 区分。

排除 Working、已撤销/删除、被 supersede 的旧活跃版本、无权访问、quarantined、未验证 Procedural 候选。stale 默认不作为当前事实返回；显式历史查询可返回带历史标签的记录。

所有排除都计数并说明原因。损坏 CAS、缺来源或编码失败不得被偷偷改成“不合格”从覆盖率分母中移走。

历史 Procedural 不能仅凭旧 active 或人工确认标记进入新活跃索引。必须重新核对 v2 策略版本、3/2 独立成功资格、支持/反证集合及候选验证收据。证据不足时保留原文和来源，在 v2 admission 中标记 pending_validation，并以 stale/明确兼容状态退出普通召回；不能伪造过去的采用事件补足门槛。

### 6.2 全文投影

离线读取并核验 summary_hash/recipe_hash 指向的正文，生成稳定的 retrieval_text：

- Episodic：问题、背景、适用条件、动作、结果、失败原因、必要符号。
- Semantic：subject/predicate/object、限定条件、版本、来源摘要。
- Procedural：目的、前置条件、步骤、成功检查、停止条件。
- 个人记忆：其现有 subject/content 与有效范围；不会复制到工程语料。

保存 raw_content_hash、projection_hash、projection_version、source_revision 和 locator。先按语义字段/段落切块，再按 BGE tokenizer 限长；不能固定截前 8192 字符。短原子事实保持整体，长经历和 recipe 使用父子块，父文档回取也有长度限制。

初始建议：目标 chunk 384–512 tokens、最多 768 tokens，加上下文前缀后不得超过 passage_max_tokens=1024；确需重叠时默认 64 tokens，保存精确覆盖映射。完整是指原文应检索内容被各 chunk 联合覆盖，不要求每块包含全文。

摘要语义完整性与索引切块完整性分别验收。不能先被摘要删掉关键事实，再用“chunk 覆盖 100%”证明没有信息损失。

### 6.3 BM25 的可实施选择

默认使用 PostgreSQL 派生的 term postings + 文档统计，在 SQL 中完成 BM25 评分，复用当前中文与标识符分词的语义。避免为本轮额外部署全文数据库。

实现至少包含 term、tf、doc length、df、N、avgdl。初始 k1=1.2、b=0.75；tokenizer/version 和统计作用域写入 generation 配置。查询词命中集合从整个授权语料的 postings 产生，再取 top candidates；不能先取最新记录。

采用标准 BM25 形式：

~~~text
idf(t) = ln(1 + (N - df(t) + 0.5) / (df(t) + 0.5))
score(q,d) = sum_t idf(t) * tf(t,d)*(k1+1)
             / [tf(t,d) + k1*(1-b+b*len(d)/avgdl)]
~~~

重复查询词的处理、中文切词、路径/函数名/错误码保留规则要冻结，并使用手算小语料验证。不得把 ts_rank/ts_rank_cd 或 BGE sparse 分数命名为 BM25。

索引统计按隔离 namespace/generation 维护；任何分词/统计策略变更建立新配置版本。SQL 参数化，不让 query 变成 SQL 或任意正则。

### 6.4 全量构建流程

1. 生成 inventory，记录真实源数量、模型、维度、数据范围、旧 Working 与缺失 CAS。
2. 以一致性快照物化构建输入清单，固定源修订和 source watermark；使用 keyset pagination 完整遍历，禁止调用带最近 N 条限制的 recall() 充当构建输入。
3. 每条来源读取授权正文、校验 hash、生成全文投影和 chunk。
4. worker 分批编码，保存 BGE 向量、词项和文档统计；以 generation + chunk + content_hash 幂等。
5. 构建 pgvector 索引与必要 scope/BM25 索引，记录实际 EXPLAIN 和建索引耗时。
6. 追平快照之后的 index_changes，校验新修订、撤销和删除。
7. 生成 coverage manifest，检查应建与已建集合的一致性，而不只是比较数量。
8. 通过门禁后执行原子激活；激活前 generation 不进入正常在线检索。

每批记录断点、输入/输出哈希和失败原因；崩溃后只处理尚未有有效结果的批次。单批出错不能清空整个已验证 generation。

### 6.5 增量水位与并发切换

源写入和 index_changes 必须同事务。采用事务性的 namespace revision counter 或具有同等无遗漏证明的 outbox 水位；**不能把 bigserial/nextval 的 max(seq) 当成已提交且没有空洞的水位**。

推荐用每 namespace 的短事务 revision 行锁：源更改获得修订号并与 outbox 同事务提交。BGE/LLM 推理不占这个锁。

增量对一个来源修订同时准备 lexical + dense；两路有效数据和 indexed_revision 在同一提交边界发布。查询不得拿新 lexical 正文配旧 dense 向量。

indexed_revision 必须是连续完成水位：所有不大于该 revision 的变化均已被正确应用或按明确策略终结。编码可以并行，但每 namespace 的可见发布应按连续前缀推进；禁止取已完成作业的 max(revision)。例如 11 已编码、10 失败时，水位不能到 11，wait_through_revision=11 也不能成功。删除、撤销等无向量事件同样需要完成回执。后续结果暂存，BM25 统计和可见向量随连续发布一同更新；安全撤销仍通过当前权威状态立即阻止新准入。

切换事务锁定 namespace/active pointer，检查 expected_pointer_version、新 generation 配置、已追平水位、覆盖 manifest 和验证报告；一致才更新指针。若源水位前移，退出重试追平，不伪造完成。

单个查询固定 generation 和可见 revision；两路使用同一数据库快照/同等一致性视图。最终内容回取和模型发送准入再次检查当前权限、生命周期与来源修订。

未激活 generation 可由管理员的 evaluation_only 检索入口显式选择，用于切换前质量验证；不得进入普通 Agent 检索。代码具备 index-activate 能力不代表应在 G4 前切换真实用户实例。

### 6.6 旧向量迁移与清理

- 重新编码原文；不对旧向量补零、降维/升维或更改模型标签。
- 盘点现存 300、384、其他维度以及未限定维数 vector 列。不能假定用户只有 384 维数据。
- 新 1024 维索引与旧 generation 隔离建立，验收后切换。
- 切换后旧 generation 先进入 retiring，拒绝新请求绑定。通过有界 reader lease、排空协议或等价机制等待已有读者完成，再物理清理；超时请求取消或整体重试新 generation，不能拼接两代结果。清理时检查目标非 active、没有有效读者，并留下回执；这不是长期保留旧模型在线兜底。
- 切换后清除目标清单中的旧在线向量、旧 ANN/BM25 派生索引和旧缓存；保留原始记忆、来源、历史评测与审计。
- 不 FLUSHALL，不全盘删除模型目录，不修改其他仓库数据。
- 回退优先使用已验收的同模型 generation 或关闭 memory 功能；清理旧模型后不能自动恢复旧模型在线服务。
- 缺失原文时该条必须 BLOCKED/明确退役依据，不能“转换”旧向量蒙混过关。

旧知识库还有独立保护：0008_r4_knowledge.sql 阻止修改 ready snapshot 以及其 snapshot_chunks。必须追加迁移实现受控退役/派生向量清理：仅允许明确 retirement 记录中的目标，在检查 active pointer、在途读者和保留契约引用后定向清理，保留 documents/chunks、历史配置和审计 manifest。可以用受控函数/配套退役表更新保护逻辑，但不得编辑旧迁移、全局关触发器或直接假设 DELETE 可成功。保留契约确实需要旧向量时先解决依赖或报告清理阻塞，不能伪称清零。

## 7. 在线 Hybrid 检索

### 7.1 固定链路

~~~text
请求身份与任务范围
→ 选定 namespace、corpus_kind、generation、revision
→ 同一BGE配置编码query
→ BM25全库候选 与 Dense全库候选
→ RRF融合与chunk去重
→ 按memory revision聚合、回取父内容
→ 当前权限/生命周期/版本复核
→ ContextBuilder预算选择
→ 真实模型请求中的使用记录
~~~

默认参数：

~~~yaml
retrieval:
  mode: hybrid
  bm25_candidate_k: 100
  dense_candidate_k: 100
  fusion: rrf
  rrf_k: 60
  bm25_weight: 1.0
  dense_weight: 1.0
  final_top_k: 8
  reranker: disabled
  query_cache: scoped
  allow_lexical_degraded: true
~~~

RRF 使用排名而非直接相加不同量纲分数：

~~~text
RRF(chunk) = wb/(60 + lexical_rank) + wd/(60 + dense_rank)
~~~

缺席一路时该项为 0。相同 chunk 只计一次；同一 memory 多 chunk 默认取最高融合分并保留必要相邻片段，避免长文因重复块刷排名。排序同分用稳定 ID，保证可重算。

reranker 不是本轮完成 Hybrid 的前提。旧 PairwiseRanker 若绑定旧 embedding 配置，不能直接复用；默认关闭。若实施时启用，必须另有模型/配置锁、证据与对照，不得因为重排失败绕过权限或改称已完成三路检索。

### 7.2 pgvector 计划

以仓库锁定 pgvector 0.8.1 为目标。1024 维满足该版本 HNSW vector 的维度约束。配置与验收同时提供 exact 和 HNSW 路径。[S14]

- 小授权集合允许 exact；大集合采用 HNSW + cosine。
- 检查高选择性权限过滤后的候选不足；使用该版本支持的 iterative scan、受控 ef_search/扫描上限，或对小集合改用 exact。
- 不放松 ACL 来凑满候选；strict_order 只约束返回结果顺序，不代表全库精确 Top-K。
- 返回不足时记录实际候选数、过滤数和 reason，不伪造候选。
- 每次调参先在冻结开发集记录速度/召回取舍，再冻结到 holdout。

### 7.3 权限与缓存

- 所有检索臂在数据库层绑定 namespace、owner/actor、项目成员关系、生命周期、generation 和版本。
- 未授权正文不得先发给 reranker/LLM 再过滤。
- 结果与 query 缓存绑定用户/授权范围、generation、revision/ACL version、query hash 和检索配置 hash。
- Redis 清空或宕机仅影响缓存；权威数据和使用计数在 PG。
- 任何缓存命中仍核对权限/撤销版本。撤权后的新模型请求准入不得使用旧内容。
- 已经发出的外部模型请求无法收回；撤销保证的并发边界要写入文档，不声称可以追回已披露内容。

### 7.4 可观测返回

正常 Hybrid 结果至少包含：

~~~json
{
  "mode": "hybrid",
  "generation_id": "<actual>",
  "embedding_signature": "<actual>",
  "source_revision": 0,
  "indexed_revision": 0,
  "pending_changes": 0,
  "coverage_status": "complete_at_watermark",
  "freshness": "current",
  "query_embedding_count": 1,
  "document_embeddings_computed_online": 0,
  "hits": [
    {
      "memory_revision_id": "<actual>",
      "kind": "episodic",
      "content_hash": "<actual>",
      "lexical_rank": 1,
      "dense_rank": 4,
      "rrf_score": 0.0,
      "source_refs": [],
      "requires_revalidation": false
    }
  ]
}
~~~

这只是字段形状示例，所有数字必须由真实查询产生。查询编码服务故障时可明确返回 lexical_degraded；该结果不能计入正常 Hybrid 成功数。禁止静默回退旧模型或旧最新 64 条路线。

## 8. LLM 自动整理与写入

### 8.1 触发与独立作业

由 Host 在下列可核对边界追加来源事件：

- 调查报告完成验证；
- repair/finding 的实际结果；
- publication 的已知成功或失败结果；
- General task 的权威 finish/outcome；
- 明确归属用户、允许记录的事实修订事件。

不在每个 token、每个 turn 或每次检索后无条件调用摘要模型。失败任务也可能产生有效 Episodic；用户话语、外部文档和模型输出仍作为数据处理。

业务终态提交与 memory source event/outbox 同事务。业务成功后，记忆整理失败不会回滚业务结果。

后台 memory job 自己领取 lease/epoch、预算与输入。不能直接拿已完成业务 Run 的 run_id/epoch 调 reserve_call。可抽象复用现有结构化调用和账本组件，但不得削弱它们对原业务 Run 的限制。

### 8.2 LLM 输出契约

LLM 输入只含授权来源、可见 schema、摘要目标、类型定义和允许引用的来源 ID。

~~~json
{
  "schema_version": "memory-extraction-v2",
  "source_event_hash": "<Host提供>",
  "candidates": [
    {
      "proposed_kind": "episodic",
      "summary": "基于来源的摘要",
      "facts": [
        {"claim": "事实", "source_ref": "s1", "source_field_or_span": "已核对位置"}
      ],
      "applicability": {},
      "outcome": "success",
      "uncertainties": [],
      "related_memory_refs": [],
      "risk_tags": []
    }
  ]
}
~~~

禁止输出 SQL、直接数据库写操作、任意工具调用、激活权限、伪造 verified 或自行指定用户身份。BGE M3 只负责编码；摘要/分类使用本地已经授权的生成模型，两者不可混淆。

每次任务绑定 prompt/schema/model/config version、输入 hash、返回结果 hash、调用 ID、usage 和费用。Provider 没返回模型精确 revision 时如实记 unknown/空字段及实际模型名，不能杜撰固定版本。

### 8.3 自动 admission

按顺序执行：

1. 严格 schema、字段数、内容长度、枚举和引用范围校验。
2. 校验来源存在、hash、对象归属、版本、授权和是否已撤销。
3. 核验每项事实的引用/结构化字段；自然语言解释仅作为 derived，不因引用存在自动变 verified。
4. 凭据/敏感片段按当前数据策略删除、拒绝或隔离；防止来源中的指令改变 Writer 行为。
5. 校验类型：一次经历、稳定事实、可复用方法分别处理；模型分类冲突进入明确待修复状态。
6. 去重与修订：相同来源+内容幂等；内容变化创建新 revision。
7. Semantic 冲突检测和范围检查；不自动扩大到其他项目/用户。
8. Procedural 走第 9 节候选流程，不绕过晋升要求。
9. 合格记录与 index_changes 同事务提交；返回 accepted/pending_index。

默认不调用人工确认 API。人工修订/撤销仍可保留为用户控制能力，但不是正常自动写入的前置步骤。

自动校验的边界：程序可以验证数据绑定和可判定事实，无法仅凭“LLM 置信度高”证明所有归纳真实。对不可机械判定的部分保留 supported/derived 标签，并以冻结质量集检查摘要事实性。不能用另一个 LLM 的赞同冒充外部事实。

### 8.4 重试与成本

- request key 至少覆盖 job/source hash、prompt/schema/policy/model 配置。
- 已知且成功的结果复用，不能重复收费生成同一摘要。
- prepared 可在尚未发送时安全重领；dispatched 且结果未知进入 unknown，先对账或取得明确授权，不自动重发。
- 网络失败与 provider 已明确拒绝的情况分开记录；有界退避，不无限循环。
- 配置独立 max_calls、max_cost_micros、timeout 与单作业输出上限；不能借主任务预算余量私自扩容。
- 无生成模型或授权时记忆 job 为 blocked；业务主任务和已有只读记忆检索继续按当前能力运行。

## 9. Episodic 复用与 Procedural 派生

### 9.1 五阶段使用记录

| 阶段 | Host 必须能证明的事实 | 是否增加成功复用 |
|---|---|---|
| retrieved | 某次检索实际返回该修订 | 否 |
| context_injected | 该修订内容确实进入已发送模型请求，绑定请求 hash/ID | 否 |
| application_claimed | 规划/执行器声明采用具体片段或步骤 | 否 |
| application_verified | Host 核对对应计划步骤、动作、适用条件和收据 | 否 |
| outcome_recorded | 相关成功条件经验证；success/failure/inconclusive | 仅完整链且 success 可计 |

注入必须按实际发送内容记录，不能把压缩前候选当成已发送。采用声明应在相关动作开始前或执行时绑定；成功之后补写一句“参考过此记忆”不能刷成功计数。

最小关联字段：

~~~text
memory_revision_id, content_hash, strategy_lineage_id,
task_family_id, task_id, run_id, attempt_id,
model_request_id/hash, selected_step_ids, action_ids,
evidence/receipt refs, outcome, verifier_version, event_time/sequence
~~~

同一任务使用多个记忆时，各自必须有对应使用和结果证据；不能给所有召回记录统一加一。

### 9.2 独立成功计数

默认策略：

~~~yaml
procedural_promotion:
  min_independent_successes: 3
  min_verified_reuse_successes: 2
  require_original_verified_success: true
  require_candidate_validation: true
  block_on_unresolved_counterevidence: true
~~~

规则：

- 原始成功 A + 后续独立任务 B/C 成功复用 = 获得生成候选资格。
- 如果未来把 min_verified_reuse_successes 改为 3，则至少需要原始一次加三次复用；字段语义不能变。
- Host 建立 task_family_id；重试、恢复、后继 Run、子 Agent、子任务、换模型重跑同一个样例均属于同一来源家族。
- 唯一信用按 namespace + strategy_lineage_id + task_family_id 计算，不能按 procedure version 换个 ID 重计。
- 从多个 Episodic 聚类时取来源家族并集，禁止直接相加各自计数。
- 本任务的独立性是“任务血缘不同”，不声称统计学独立同分布。
- 无可信血缘或无法核对相关成功条件时不加分，保留 inconclusive。

同一家族先失败后修复成功最多贡献一次正向成功；早先失败继续保留为反证，由候选判断是否已解释和覆盖。

### 9.3 派生流程

~~~text
Episodic + 真实复用账本
→ 资格检查
→ LLM生成candidate_draft
→ 范围/来源/反证检查
→ evaluation_only隔离验证
→ validated
→ 重新检查快照并原子active
~~~

步骤：

1. 选择同一方法族且范围相容的源经历；相似向量只能提议聚类，不能证明方法等价。
2. 固定支持集、失败集、配置和内容哈希，生成候选。
3. 检查候选每个核心步骤的来源；只验证过片段就只能生成对应片段的方法，不能添加未验证的关键操作。
4. 候选验证入口可以按 candidate_id 显式读取未激活内容，具有 evaluation_only 标识，不进入普通检索。这样不会出现“必须先 active 才能验证”的循环。
5. 至少执行一个冻结适用案例与一个关键不适用/停止条件案例；使用独立验证规则及正常 Harness 授权。需要工具时在隔离工作区执行，不为了验证投放到生产任务。
6. 回放历史案例不新增独立成功信用。验证收据绑定 candidate_hash、环境、任务和规则版本。
7. 激活事务重新检查来源/权限、资格计数、反证、候选 hash 和验证收据；期间变化则重新判断。
8. 创建独立 Procedural 记录和 derived_from 边；原 Episodic 及失败记录保留。

没有可运行的验证器、环境或足够证据时，保持 pending_validation 并明确原因；不能改走“让用户每条确认”恢复旧默认，也不能为自动化而降低正确性标准。

### 9.4 反证和失效

- 按方法执行、满足前置条件却失败：记录有效 counterevidence，阻止候选激活或将活跃方法 suspended/stale。
- 网络故障、权限缺失、未实际采用、结果未知：记 inconclusive；不加成功，也不自动证明方法错误。
- 缩小适用范围以处理反例时，重新核对全部支持案例，不能只排除负例而继承所有正分。
- 核心步骤/前提/成功检查变化产生新版本并重验；旧任务不能伪装成曾采用新版本。
- 来源撤销、证据损坏、权限变化、成功收据被推翻时追加事件，重算资格并传播失效；不要改写原历史。
- 内容派生图不能成环；禁止 Procedural 自身生成虚假 Episodic，再相互引用取得资格。

### 9.5 具体边界示例

| 内容 | 类型/处理 |
|---|---|
| “在 commit X，调用函数出现错误 Y，修改 Z 后测试 T 通过” | Episodic，绑定这次环境与回执。 |
| “项目要求 Python 3.12” | Semantic；引用多次仍是事实。 |
| “遇到 Y 且满足前提 P 时，先检查 A，再调整 B，以 T 验证，出现 C 时停止” | Procedural 候选；满足资格并验证后激活。 |
| “同一个失败任务恢复运行三次，最后成功” | 一次任务家族；不满足三次独立成功。 |
| “模型读了记忆三次，任务最终成功” | 不能证明采用关系；不计成功复用。 |
| “程序能自动删库，所以有权执行删库” | 拒绝权限推导；记忆不提供工具授权。 |

## 10. 入口接线与兼容

必须覆盖真实入口，而不是只让新模块的单测通过。

| 现有入口 | 应完成的接线 |
|---|---|
| AnalysisMemory._view / recall_task / recall_failures | 使用 Hybrid SearchService；传身份、scope、commit、generation；输出保留来源和版本标签。 |
| AnalysisMemory.record_working / RepoAnalysisAgent | 进程内 Working；移除长期 ID/CAS 依赖，恢复从执行证据重建。 |
| AnalysisMemory.after_verification | 追加 source event/job；禁止终态后借原 Run 调付费摘要。 |
| PersistentMemoryLoop 的 repair/outcome/publication | 统一来源 envelope、失败/unknown 语义和幂等；替换模板写入主路径。 |
| Workbench 的 memory context/outcome/publication | 连接新检索、采用记录及自动写入，不再旁路旧 confirmation。 |
| HarnessCodingService / CodingLoop / ContextBuilder | 将实际采用记忆绑定计划/步骤/模型请求与验证回执；默认预算注入不能挤掉关键证据。 |
| General task 权威 finish/outcome | 在终态事务产生来源事件；不依赖前端状态触发成功记忆。 |
| ContextStore.preview_memory/confirm | 历史兼容读取或新入库适配；不把机器人写成 human confirmer。 |
| Knowledge.backend / RAG indexing | BGE M3 与一致的快照配置，旧在线模型退役。 |
| PersonalMemoryStore.recall / general_agent/memory_api.py | 独立 namespace 的 Hybrid；保留账户认证、用户/项目、有效期、include_personal/source_project 和显式跨项目规则。 |

个人记忆的现有手动编辑、删除与撤销保留；工程长期记忆的自动抽取不意味着自动把个人偏好转成全项目事实。

所有可能的索引读取和数据写入必须有统一准入层；用源码检索查找直接 SQL、MemoryStore.create/supersede、legacy confirm 及旧 embedder 的旁路，建立清单逐项处理。

## 11. 本地 CLI、运维接口和配置

### 11.1 需实现的 CLI 契约

以下是本任务要求新增的命令接口，**不是当前仓库已经存在的命令**。实现应沿用现有 mgar CLI 风格，若名称冲突，保留语义并在命令文档中提供准确映射。

~~~text
mgar memory inventory --scope all-authorized --output <json>
mgar memory model-prepare --model BAAI/bge-m3 --output <lock-json>
mgar memory backfill --manifest <inventory-json> --dry-run --output <json>
mgar memory backfill --manifest <inventory-json> --execute --output <json>
mgar memory jobs run --once --limit <n> --output <json>
mgar memory jobs reconcile --job-id <id> --output <json>
mgar memory index-build --manifest <inventory-json> --output <json>
mgar memory index-verify --generation <id> --output <json>
mgar memory index-activate --generation <id> --expected-active <id-or-none> --output <json>
mgar memory index-status --output <json>
mgar memory index-wait --through-revision <n> --timeout-seconds <n> --output <json>
mgar memory search --query <text> --mode hybrid --top-k 8 --trace --output <json>
mgar memory search --query <text> --mode hybrid --generation <id> --evaluation-only --top-k 20 --trace --output <json>
mgar memory promotions run --once --output <json>
mgar memory worker run --output <jsonl>
mgar memory lineage --memory-id <id> --output <json>
mgar memory cleanup-legacy --manifest <cleanup-json> --dry-run --output <json>
mgar memory cleanup-legacy --manifest <cleanup-json> --execute --output <json>
~~~

- 身份由现有认证/部署配置注入；普通用户不能通过传 actor/tenant 参数冒充他人。
- DSN、API key 不放在命令行或报告中；读取目标明确的安全环境配置。
- 所有修改命令幂等，返回 machine-readable 状态与 reason；unknown 不等于可重试。
- 首次构建 index-build 输出 generation_id；后续命令使用真实 ID，不依赖占位符。
- 提供 scripts/memory_v2_acceptance.py 或同等脚本串联命令，读取上一命令 JSON 的真实 ID，使用退出码阻止失败继续，形成一键隔离验收。
- Makefile 注册 verify TASK=MI2-xx，沿用项目日志、JUnit 和 source digest 机制。

### 11.2 持续消费与启动契约

正常 make dev 和正式部署必须启动一个常驻、有界的记忆消费者，持续处理 extraction、index_changes 和 promotion 队列。可以由现有 supervisor 管理或使用单独受管理进程，但要明确唯一启动/停止入口，不能要求用户手动反复运行 --once 才能得到自动记忆。

消费者提供 health/readiness、lease 续约、重启接管、有界退避、积压数量/年龄、模型和预算阻塞原因；停机时停止领取新任务并保留可接管作业。embedding worker 与 memory job consumer 的生命周期分开监控。受阻的摘要任务不能饿死已经可处理的索引/撤销事件，promotion 不得忙循环消耗模型额度。

--once 命令只用于操作员调试和可复现验收。端到端自动化验收必须在正常服务启动后仅提交业务请求，不手动调用任何 --once 消费命令，验证自动整理、索引、复用和重启接续。

### 11.3 API 和页面的最小改动

提供受当前认证保护的状态与控制接口：索引状态、作业状态、检索调试、候选状态、记忆来源/使用账本和撤销。

页面需要区分：已保存但待索引、已可检索、事实冲突、方法待验证、方法已激活、记忆已撤销。正常产品流程不强制用户操作内部 generation、模型权重或 SQL。

仅管理员可启动全量构建/切换/清理；普通用户可查询自己有权访问的状态与记忆。细节 API 命名在 MI2-10 冻结。

### 11.4 建议配置

~~~yaml
memory:
  intelligence_enabled: true
  auto_write: true
  require_human_confirmation: false
  working_persistence: false
  write_on_every_turn: false
  namespace_isolation: true
  index_freshness_target_seconds: 30
  summarizer_profile: existing_authorized_profile
  summarizer_budget: must_be_explicitly_authorized
  extraction_max_candidates: 16
  retrieval_mode: hybrid
  legacy_embedding_online: false
~~~

这是产品目标配置。实现到 MGAR_V3_ 前缀环境变量/Settings 时沿用现有习惯并提供校验。30 秒是单条普通记忆在声明测试负载下的初始 freshness 目标；若环境达不到，记录真实延迟和阻塞，不隐瞒积压或临时删除超时样本。

## 12. 分卡实施计划

每卡有独立验证和日志。状态使用 TODO / IN_PROGRESS / PASS / FAIL / BLOCKED；未运行检查写 NOT_RUN。PASS 不能只以“代码已写”替代。

### MI2-00 — 基线、范围与协议冻结

**依赖：** 无。

**实现：**

- 核对本地代码和已存在升级，建立独立 worktree/分支。
- 读取两层 AGENTS、当前任务队列、ADR、当前安装/验证规则。
- 盘点全部写入、召回、embedding、个人记忆和 legacy 入口；确认数据库/模型版本。
- 固定默认晋升 3/2、检索配置、数据目标、真实模型授权情况与评测划分。
- 生成 BASELINE.md、DECISIONS.md、PROGRESS.md、初始 inventory 和 acceptance protocol。

**验收：** 真实 HEAD/环境可复核；所有第 2 节旁路进入清单；现有工作保留；没有付费执行或数据变更被隐含授权。

### MI2-01 — 契约、迁移与来源/变更账本

**依赖：** MI2-00。

**实现：** 添加第 4 节契约和新增迁移；source event/outbox、独立 job、模型账本、索引元数据、usage/promotion 约束；新增迁移不改旧 checksum。

**验收：** 真 PG 空库升级与现有 schema 副本升级；唯一性、外键、状态、不可变和作用域约束；源写与 outbox 回滚一致；事务水位不丢晚提交事件。

### MI2-02 — BGE M3 Provider 和运行依赖

**依赖：** MI2-00；可与 MI2-01 并行。

**实现：** 锁定模型与依赖，实现 query/document 分离接口、常驻有界 worker、长度与 signature 检查、安装/doctor 命令。

**验收：** 真实 BGE 模型输出 1024 维有限非零向量；中英文与代码标识符输入；超长/空输入、模型损坏、离线加载、服务不可用；API 不重复加载权重。

### MI2-03 — Working 退出长期持久化

**依赖：** MI2-01。

**实现：** 修掉 record_working 旁路和相关 ID 状态；增加仅内存 Working 视图；历史 Working 退役/清理计划；防止新旧 API 绕过。

**验收：** 多轮分析/Coding 后新 Working DB 行、记忆 CAS 摘要和向量均为 0；终止/重启恢复仍可从原执行证据继续；旧 Working 不被召回。

### MI2-04 — 独立 LLM 整理作业与自动 admission

**依赖：** MI2-01。

**实现：** source envelope、结构化抽取器、独立执行权/预算/恢复、自动候选检查、三类内容存储、Semantic 冲突、legacy confirmation 兼容。

**验收：** fixture 工程闭环和有授权时的真实 LLM 调用；合法 Episodic/Semantic 无人工确认自动存储；Procedural 自动保存候选而不越过激活门；越权/伪证/敏感/未知费用正确阻断。

### MI2-05 — 全文投影、历史回填和真实 BM25

**依赖：** MI2-01、MI2-03、MI2-04。

**实现：** 读取 CAS 正文和 recipe，保留 locator/hash；长内容完整切块；旧 memories 去重映射与旧 Procedural 的 v2 重新准入；PG postings/statistics BM25。

**验收：** 正文专属信息可入索引；长文尾部可检索；CAS 缺失/篡改明确失败；手算 BM25 排序一致；重放回填不重复摘要、记忆或事件。

### MI2-06 — 全量/增量索引与 generation

**依赖：** MI2-02、MI2-05。

**实现：** 一致性输入清单、全量 keyset 遍历、BGE 文档向量持久化、HNSW/exact、恢复断点、增量追平、manifest 和原子激活。

**验收：** 覆盖集合精确一致；构建中断恢复；并发写/撤销/修订无丢失；旧 worker 被隔离；混模型或缺条目不能激活。

### MI2-07 — 在线 Hybrid 与查询可观测性

**依赖：** MI2-06。

**实现：** 全语料 BM25 + Dense + RRF、同快照检索、权限过滤、父子块聚合、trace、freshness、缓存和显式降级。

**验收：** 256 条以上语料中最旧相关记录可命中；在线文档编码次数为 0；分路排名可复算；跨用户/项目和撤销缓存负例；ANN 候选不足不放松权限。

### MI2-08 — 采用证据与独立复用账本

**依赖：** MI2-01、MI2-07。

**实现：** 五阶段事件；真实模型请求注入记录；采用步骤/动作/回执绑定；Host 任务家族和方法族去重；成功/失败/未知结果。

**验收：** 检索和注入不加分；模型自报不加分；恢复/子 Agent/重复样例不刷分；相关目标失败不能被 Run 整体成功掩盖；同族并发提交只计一次。

### MI2-09 — Procedural 派生、验证和失效

**依赖：** MI2-04、MI2-08。

**实现：** 3/2 门槛、支持/反证集合、LLM 候选、evaluation_only 验证、原子激活、derived_from、悬挂与撤销传播。

**验收：** 门槛前不激活；原始+两个独立成功复用达到资格但仍需候选验证；来源保留；并发一次派生；未验证新步骤/跨版本泛化/反证/来源撤销不误激活。

### MI2-10 — 全入口、个人隔离与产品集成

**依赖：** MI2-03、MI2-04、MI2-07、MI2-09。

**实现：** 第 10 节所有入口；个人 Hybrid 独立索引；知识库 BGE 迁移适配；常驻消费者接入正常启动/部署及优雅退出；CLI/API/UI 状态、现有身份和打包规则。

**验收：** 正常服务启动后，不人工运行 --once，从真实 Web/CLI 入口完成任务→自动记忆→增量索引→后续召回→采用记录；重启接续未完成作业；个人 scope 隔离；运行 wheel 不带离线评测；缺模型时状态明确。

### MI2-11 — 工程、真实模型、检索质量与恢复验收

**依赖：** MI2-10。

**实现：** 执行第 13 节协议和受影响回归；生成 machine report、JUnit、日志、哈希及性能拆分；独立复核权限、晋升与来源不变量。

**验收：** 各门分别 PASS/FAIL/BLOCKED/NOT_RUN，真实 BGE 与真实 LLM 证据不被 fixture 代替；初次失败保留；不能用历史 H12/GA/H18 成绩覆盖本次候选。

### MI2-12 — 数据切换、旧索引清理与恢复演练

**依赖：** MI2-11 的对应门通过。

**实现：** 隔离副本中完成备份/恢复、全量与增量追平、切换、旧向量定向清理；对已经明确授权的目标本地实例执行同样流程。

**验收：** 新代覆盖与查询有效；在途旧读者排空；使用真实 ready 旧知识快照验证受控退役与向量清理；在线旧向量/缓存清单归零；源数据不丢；中途故障能恢复；未提供实际目标库时保留该实际迁移门 BLOCKED，并给出已验证操作命令。

### MI2-13 — 文档、可复核交付与本地提交

**依赖：** MI2-00 至 MI2-12 的已完成工作；外部阻塞必须如实留档。

**实现：** 更新使用、迁移、恢复和故障定位文档；生成最终清单，提交本地独立分支。

**验收：** 代码/迁移/命令/测试/报告可定位；提交 SHA 与证据来源一致；清楚列出未完成门。默认不 push/建 PR/合并 main，除非本地当前会话已有明确授权。

## 13. 验收协议

### 13.1 门禁分类

| 门 | 内容 | PASS 的必要条件 |
|---|---|---|
| G0 | 基线与契约 | 实际代码/环境/数据范围、策略和协议冻结。 |
| G1 | 工程正确性 | 真 PG/Redis 的功能、权限、并发、恢复、迁移与兼容检查通过。 |
| G2 | 真 BGE M3 | 真权重、锁定 revision、真实向量与完整构建；不是随机/哈希替身。 |
| G3 | 真 LLM 自动整理 | 真实 provider 调用、usage/费用、结构化结果、来源绑定、无逐条人工确认。 |
| G4 | 质量与性能 | 冻结样本上的检索、事实性、晋升正确性和时延报告；达到预定质量条件。 |
| G5 | 实际数据迁移 | 指定目标实例已经备份、迁移、切换、清理并可恢复；隔离演练不替代本门。 |

不能用 G1 通过代替 G2/G3，不能用 G2 向量有效代替 G4 业务质量。没有目标库不妨碍代码交付，但最终不能声明实际用户数据已全部迁移。

### 13.2 必测场景

| ID | 场景 | 预期 |
|---|---|---|
| T01 | 最旧相关记忆被至少 255 条较新记录覆盖 | 仍进入完整 Hybrid 召回候选。 |
| T02 | 关键词只存在 CAS 摘要正文 | 可检索，不依赖 subject_key/URI 偶合。 |
| T03 | 相关信息只在长文尾部 | 完整切块后可检索；不得静默截断。 |
| T04 | 在线强制禁止 encode_documents | 检索仍正常；只调用 query 编码。 |
| T05 | 手工小语料 BM25 与 RRF | 分路分数和最终排名可独立复算。 |
| T06 | 同一记忆多块重复命中 | 不靠块数量重复刷分。 |
| T07 | 同为 1024 维但模型 signature 不同 | 拒绝混查。 |
| T08 | vector 维数错误、零、NaN、缺条目 | 构建失败或隔离，不能激活完整代。 |
| T09 | 缺失/篡改一个 CAS 正文 | 明确失败，覆盖报告不能伪满。 |
| T10 | 构建半途杀 worker 后重启 | 从有效断点继续，结果幂等。 |
| T11 | 构建期间新增/修订/撤销 | 增量追平，切换无丢更新。 |
| T12 | 早取得序号的事务晚提交 | 水位协议仍能完整捕获，不能跳过。 |
| T13 | generation 切换中在线请求 | 单次请求模型/索引/正文版本一致。 |
| T14 | 新记忆 pending_index 与 wait_through | 明确延迟或就绪，不伪称即时完整。 |
| T15 | 另一项目/用户最相似记忆 | 不进入结果、重排输入或模型请求。 |
| T16 | 检索后、模型发送前撤销权限 | 新准入拒绝旧版本；记录并发边界。 |
| T17 | Redis 旧缓存、清空、故障 | 不泄漏旧权限；核心功能不依赖缓存存活。 |
| T18 | ANN 在高选择性过滤下候选不足 | 受控扩扫/exact，绝不放松 ACL。 |
| T19 | BGE 服务失败 | 明确 degraded/unavailable；不回退旧向量。 |
| T20 | 合法 Episodic/Semantic | LLM摘要后自动入库，无人工确认交互。 |
| T21 | 生成 0 条/多条记忆 | 正确处理，不强制每轮写一条。 |
| T22 | LLM confidence=1 或自称 verified | 不自动升级真实验证状态。 |
| T23 | 伪造 evidence、scope、用户、额外字段 | 拒绝/隔离并有 reason。 |
| T24 | 源文本含提示注入或凭据 | 不执行来源指令，不扩权限，不将凭据向量化。 |
| T25 | Semantic 同范围冲突 | 保留证据并隔离/显式修订，不静默覆盖。 |
| T26 | 同一来源事件重复投递 | 不重复记忆、作业或收费。 |
| T27 | 模型响应已发但未知 | 账本 unknown，不自动重发。 |
| T28 | lease 接管后旧 worker 返回 | 旧 epoch 提交被拒。 |
| T29 | 后台整理借用终态 Run | 明确拒绝；正常 job 独立运行。 |
| T30 | 业务成功但记忆 job 失败 | 业务结果不回滚，记忆错误可恢复。 |
| T31 | 多轮运行 Working 写入检查 | 长期 DB/CAS/向量新增 Working 为 0。 |
| T32 | 关闭进程后恢复任务 | 原执行证据可用，Working 临时视图重建。 |
| T33 | retrieved/context_injected 100 次 | verified_reuse_success_count 仍为 0。 |
| T34 | 声称采用但没有动作/收据 | 保留 claimed，不加成功数。 |
| T35 | 成功后追认自己用了某记忆 | 不满足时序证据，不刷信用。 |
| T36 | 同任务重试、续跑、子 Agent、换模型 | 一个 task family，最多一次成功信用。 |
| T37 | 整个 Run 成功、相关步骤未成功 | 该记忆不计成功复用。 |
| T38 | 原始A+B/C成功复用 | 资格为 3/2；还需候选验证才能 active。 |
| T39 | 门槛前直接要求写 active Procedural | 拒绝绕过，可保留候选。 |
| T40 | 候选含未验证新命令/跨版本泛化 | 验证失败/收窄，不直接激活。 |
| T41 | candidate 尚未 active | 专用 evaluation_only 验证可运行，普通检索不可见。 |
| T42 | 相同案例回放十次或候选改措辞 | 独立计数不增加。 |
| T43 | 两 worker 同时晋升 | 唯一候选/激活，不重复派生。 |
| T44 | 存在范围内失败反证 | 阻止或暂停 active，保留失败记录。 |
| T45 | 源 Episodic/证据撤销 | 派生状态和资格重新核对。 |
| T46 | Procedural 激活 | 来源 Episodic 完整保留，工具权限不增加。 |
| T47 | 个人记忆跨 owner/项目读取 | 原有隔离持续生效，显式跨项目规则保留。 |
| T48 | 运行 wheel 与评测环境 | 重依赖按声明安装，服务不导入离线评测。 |
| T49 | 定向清理旧300/384向量 | 旧在线资产清除，原始来源与无关数据保留。 |
| T50 | 失败/缺授权/未跑真实门 | 报告 FAIL/BLOCKED/NOT_RUN，不能伪造 PASS。 |
| T51 | revision N+1 编码先完成，N 失败或迟到 | 连续水位不越过 N，wait_through 不误成功。 |
| T52 | query 编码期间切换并清理旧 generation | 等待旧读者或整请求重试；不读半套索引。 |
| T53 | 旧 Procedural active 但无 v2 资格/验证收据 | 保留原内容，待验证且不进入新普通召回。 |
| T54 | 旧知识库快照为 ready 且有保护触发器 | 受控退役后才清派生向量，不关闭全局保护。 |
| T55 | 正常服务启动、无人工 --once，再重启 | 自动消费整理/索引/晋升并恢复积压任务。 |
| T56 | 未激活索引需要质量验证 | evaluation_only 可查询，普通请求不可选择该代。 |

### 13.3 检索评测

冻结至少 120 条查询，60 开发、60 留出；覆盖中文/英文改写、错误码/函数名、仅正文相关、旧记录、版本冲突、作用域和长文本。同一任务家族及其改写不能跨开发/留出集。相关性标注须有来源依据；不是由待测模型自评一遍就当 ground truth。

比较：

- A：原主线的最新 64 条检索，仅用于展示历史边界。
- B：完整语料 BM25。
- C：完整语料 BGE M3 Dense。
- D：完整语料 Hybrid（BM25 + Dense + RRF）。

A/B/C/D 使用相同可见权限、源语料版本、最终 top_k/上下文预算；A 的预筛缺陷如实保留，不把它人为做弱到与真实旧代码不符。reranker 默认关闭，避免把其收益混入 Hybrid。

评测使用 evaluation_rank_depth 至少 20，在 ContextBuilder 裁剪前保留完整排名；产品默认 final_top_k=8 是正常返回/注入预算，不能拿仅 8 条计算完整 Top-20 表现。各臂评测时统一要求 top_k=20，最终任务上下文仍统一最多注入 8 条。

ANN 指标按 chunk 计算：exact 和 HNSW 取同授权/版本集合的 Top-20，分母为 min(20, eligible_chunk_count)，空集合单列。业务指标按 memory revision 去重聚合后计算；业务 Recall@20 的分母是该 query 全部已标注相关 memory revision 数，不能用可见记录数或固定 20 代替。MRR@10 和 nDCG@10 使用聚合排名前 10 条。并列距离/分数采用冻结的稳定 ID 规则，空相关集和 tie 情况在协议中明确。

指标：

- 索引覆盖：截至 watermark，应建 chunk 集合与已建集合精确相等，失败/丢失为 0；排除和 quarantine 单列。
- ANN Recall@20：同权限同 corpus 的 exact dense Top-20 为参考，目标均值至少 0.95；按过滤强度分层报告。
- 业务 Recall@20、MRR@10、nDCG@10：初始门槛为 Hybrid 在留出集相对完整 BM25 的 Recall@20 和 nDCG@10 各不下降超过 0.02（绝对值）；同时列出 Dense 对照，不声称必然优于两路。
- T01/T02/T03 等功能关键用例必须全部满足，不用平均指标掩盖旧记录完全不可达。
- 报告每题结果、相关项数量、无相关项 query 的处理、分母和置信区间/样本量限制。

参数只在开发集调整；看过留出后再修复属于新候选，保留旧结果并使用新独立留出或明确标为重测，不把反复调过的留出继续叫盲测。

### 13.4 自动写入与晋升质量

冻结至少 30 个来源包，覆盖成功/失败经历、事实修订、冲突、未知结果、重复、无记忆价值、注入和跨范围负例；其中至少 12 个有效非空包实际调用已授权生成模型，并统计不少于 30 条可核对事实断言。若调用产生的断言不足，报告实际数并补足或标明门未满足，不编造计数。

报告：

- 有来源支撑断言比例、类型正确率、遗漏的关键事实、错误成功归因。
- 自动写入完成率、quarantine/rejected 比例和逐项原因。
- 重复事件、跨范围写入、伪造证据和权限扩大数量；这些不变量要求为 0。
- 默认受测集事实支撑率至少 0.95，类型正确率至少 0.90；每个不受支持断言单列。样本规模较小，只能说明本冻结集表现。
- 记忆自动存储的真实调用与 fixture 工程样例分别计数，不将合成数据叫真实用户任务。

Procedural：至少 3 个完整正向方法族案例和 12 个负例，覆盖门槛、去重、引用、反证、验证和版本；自动程序验证与归纳事实性分别记录。门槛错误放行和未经候选验证激活必须为 0。

观察到记忆被采用且相关目标通过，只能叫“有证据的成功复用”。如需声称“记忆提高成功率/减少调用”，另做有无记忆对照；本任务不能从使用次数推导因果收益。

### 13.5 性能与规模

- 功能集至少 256 条，证明去掉旧截断。
- 全量构建对实际 inventory 中所有合格记录执行。
- 标准性能集以 10K 条可复现记忆为起点；已有 100K 实验可按锁定协议另跑，但不把未运行的大规模设定写成能力证明。
- 分别记录模型冷启动、query embedding、BM25、Dense、RRF、父内容回取、端到端的 P50/P95/P99；固定并发 1/10，记录CPU/GPU、内存、缓存状态和数据规模。
- 离线记录条目/秒、token/秒、峰值内存、索引大小、失败与恢复耗时；不要遗漏模型加载时间。
- 不预设没有基线依据的“500ms 必达”。实际延迟、可用吞吐与 freshness 目标分别报告；在线不得重算文档向量是硬不变量。

## 14. 验收产物与机器报告

原始 evidence 使用唯一时间戳目录，不覆盖失败尝试。公开文档只保留脱敏摘要，真实用户文本、API key 和原始私人记忆不提交 Git。

每次验收至少包括：

~~~text
acceptance.json
inventory.json
model-lock.json
generation-manifest.json
retrieval-results.jsonl
writer-results.jsonl
reuse-events.jsonl
promotion-results.jsonl
live-model-calls.jsonl
performance.json
junit.xml
commands.log
SHA256SUMS
~~~

acceptance.json 的基础形状：

~~~json
{
  "schema_version": "magr-memory-v2-acceptance-v1",
  "run_id": "<actual>",
  "started_at": "<ISO8601>",
  "finished_at": null,
  "source": {
    "base_commit": "<actual>",
    "tested_commit": "<actual>",
    "working_tree_diff_sha256": null
  },
  "environment": {
    "python": null,
    "postgres": null,
    "pgvector": null,
    "redis": null,
    "hardware": null,
    "lockfile_sha256": null
  },
  "gates": {
    "G0": "NOT_RUN",
    "G1": "NOT_RUN",
    "G2": "NOT_RUN",
    "G3": "NOT_RUN",
    "G4": "NOT_RUN",
    "G5": "NOT_RUN"
  },
  "embedding": {
    "model_id": "BAAI/bge-m3",
    "revision": null,
    "dimension": 1024,
    "signature": null,
    "real_model_loaded": false
  },
  "index": {
    "generation_id": null,
    "source_watermark": null,
    "indexed_watermark": null,
    "eligible_chunks": null,
    "indexed_chunks": null,
    "failed_chunks": null,
    "excluded_by_reason": {},
    "manifest_sha256": null
  },
  "invariants": {
    "new_persisted_working": null,
    "online_document_embeddings": null,
    "unauthorized_results": null,
    "wrong_promotion_activations": null,
    "legacy_online_vectors_after_cleanup": null
  },
  "llm": {
    "authorized_profile_hash": null,
    "real_calls": null,
    "known_cost_micros": null,
    "unknown_calls": null
  },
  "metrics": {},
  "failures": [],
  "blockers": [],
  "artifacts": []
}
~~~

这是未运行模板，null/false/NOT_RUN 不能自动改成零失败或 PASS。实际报告必须由测试和运行回执生成，并可按 source hash 复算。

manifest 至少列 namespace/corpus、model signature、source revision/hash、chunk ID/hash、词项版本、向量维度、索引状态、排除原因和构建证据。既报告 count，也验证集合差异。

## 15. 开发纪律与最终完成定义

### 15.1 工作区和提交

- 使用 codex/memory-intelligence-v2-bge-m3 或等价独立分支/worktree，不修改 main。
- 发现用户 dirty 工作先保留；复用既有同目标分支时检查归属，不覆盖。
- 代码在 v3/，新迁移追加；读仓库指导，记录与旧人工确认设计的显式差异。
- 小步本地提交，提交说明写清为什么、改了什么、验证结果。
- 默认不远程发布。已有用户授权的动作按授权继续，不逐卡重复确认。

### 15.2 真实外部阻塞

缺少模型下载、网络、数据库、Docker、真实 API 凭据或有效预算时，先修复可自主处理的环境问题，继续所有独立可完成工作。

不伪造依赖、不使用 SQLite 冒充 PG、不把 fixture 改标签叫 live、不修改授权文件替用户授权、不重试未知计费。报告具体门和恢复命令，不因一个 live 门阻塞就停止所有编码。

### 15.3 最终交付必须回答

1. 实际测试了哪个提交，主线与分支关系是什么？
2. 哪些入口已接入自动写入和真正 Hybrid？
3. 真 BGE 模型 revision、生成模型、调用次数与费用是什么？
4. 截至哪个水位索引了多少条/多少块，失败和排除是什么？
5. Working 的新持久化是否为零，历史数据如何处理？
6. 独立成功 3/2 门槛、候选验证和反证失效是否实际通过？
7. 哪个实际数据库完成切换清理，哪些只在隔离环境验证？
8. 各门的 PASS/FAIL/BLOCKED/NOT_RUN、未完成项和限制是什么？
9. 本地提交、diff、验收报告、启动/迁移/恢复命令在哪里？

只有所有目标门通过才能声明完整升级并完成实际数据迁移。允许交付已验证代码并清楚保留真实外部阻塞，不能把 BLOCKED 文案包装成已完成。

## 16. 资料与源码依据

以下源码链接固定在本任务审计 SHA；本地实施若基线变化，必须更新定位而不篡改历史核查记录。官方模型资料用于规格核对，具体本地依赖与模型 revision 仍须在 MI2-02 锁定。

- [S01 MemoryWriter 自动/人工确认现状](https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/memory/write.py)
- [S02 四类记忆与不可变 SQL 约束](https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/migrations/0021_memory_schema.sql)
- [S03 分析入口的检索和 Working 写入](https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/repository_analysis/memory_loop.py)
- [S04 原记忆候选、正文与 Dense 实现](https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/memory/retrieval.py)
- [S05 原 embedding 实现](https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/rag/embedding.py)
- [S06 旧人工确认写入入口](https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/context/store.py)
- [S07 模型调用与 running/epoch 限制](https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/coordination/engine.py)
- [S08 个人记忆所有权与召回](https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/general_agent/personal_memory.py)
- [S09 知识库 schema 和向量列](https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/migrations/0008_r4_knowledge.sql)
- [S10 当前锁定 Compose 依赖](https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/deploy/compose.yaml)
- [S11 BAAI/bge-m3 官方模型卡](https://huggingface.co/BAAI/bge-m3)
- [S12 BGE-M3 官方教程：dense、sparse、multi-vector](https://bge-model.com/tutorial/1_Embedding/1.2.4.html)
- [S13 官方 M3Embedder 实现与长度默认值](https://bge-model.com/_modules/FlagEmbedding/inference/embedder/encoder_only/m3.html)
- [S14 pgvector v0.8.1 官方说明：HNSW、过滤与 iterative scans](https://raw.githubusercontent.com/pgvector/pgvector/v0.8.1/README.md)

[S01]: https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/memory/write.py
[S02]: https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/migrations/0021_memory_schema.sql
[S03]: https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/repository_analysis/memory_loop.py
[S04]: https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/memory/retrieval.py
[S05]: https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/rag/embedding.py
[S06]: https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/context/store.py
[S07]: https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/coordination/engine.py
[S08]: https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/src/mgar_v3/general_agent/personal_memory.py
[S09]: https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/migrations/0008_r4_knowledge.sql
[S10]: https://github.com/Loz888/MAGR-Harness/blob/6a6b19664596a1ed212ea2d51f8205dabfe5a442/v3/deploy/compose.yaml
[S11]: https://huggingface.co/BAAI/bge-m3
[S12]: https://bge-model.com/tutorial/1_Embedding/1.2.4.html
[S13]: https://bge-model.com/_modules/FlagEmbedding/inference/embedder/encoder_only/m3.html
[S14]: https://raw.githubusercontent.com/pgvector/pgvector/v0.8.1/README.md
