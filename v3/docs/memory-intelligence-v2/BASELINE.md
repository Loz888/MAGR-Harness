# MI2 实施基线

2026-12-07 在 WSL2 中从 Loz888/MAGR-Harness 的 6a6b19664596a1ed212ea2d51f8205dabfe5a442 建立独立 worktree。git ls-remote 核对 main 和 experiment/memory-intelligence-v2 均为此 SHA。本地 tracking origin/main 同 SHA，旧本地 main 为 d703fc7。原 narrative checkout 有三份未跟踪架构审查材料。HU 与 context-compaction 的独立实验分支保留。~/magr-harness 的 remote 是 MAGR-v3，未在那里开发。任务书 SHA256 为 c613941408da6fd902ff78602f188999d3035220a1f91ccc7ab98eec9e76bb82。

## 环境和范围

应用基线迁移到 0063。锁文件 uv.lock 的基线 SHA256 为 56579416e1652e02a17706e72be15ee5d24762c45d6e27b25618312eddbb6583。Python 3.12.16、PostgreSQL 16.12、pgvector 0.8.1、Redis 7.4.7。任务专属 Compose project 为 magr-mi2-20261207，数据库和缓存分别绑定 loopback 57541、57542。冻结依赖安装在 v3/.local/evaluation-venv。目标仅含隔离 mgar_v3、mi2_restore 和各测试进程生成的数据库。

原始盘点与备份位于 v3/evidence/.local，v3/.local/evidence-path 指向本次目录。历史结构演练包含一条合成 Working，带原 Run 和摘要引用。备份已在另一隔离库恢复，查得 1 条 active Working。未指定真实数据实例、租户或项目清单。未找到指向 MI2 整理的生成模型费用授权。

## 源码定位

|入口或资产|基线行为|
|---|---|
|repository_analysis/memory_loop.py、agent.py|record_working 先产生 CAS，再由 MemoryStore 写 SQL。graph state 传播长期 ID。after_verification 使用模板。|
|memory/write.py、store.py、0021|确认门、append-only detail、生命周期与当前记录。Store.create/supersede 允许 Working。|
|memory/retrieval.py|_load 先选最新 64；正文投影缺摘要正文；在线 _dense 重新编码文档。|
|memory/loop.py、workbench|repair、outcome、publication 经 PersistentMemoryLoop 写入；recall 影响任务上下文。|
|repository_analysis/agent.py|按 Run 缓存 advisories，最终 ContextBuilder 裁剪后才产生模型 payload。|
|rag/embedding.py、knowledge/store.py、0008|300 维 fixture/local、config_hash/快照、无固定维度 snapshot_chunks.embedding。|
|general_agent/personal_memory.py、memory_api.py、0062|手动写入与版本、owner/tenant/project 授权，显式跨项目规则。|
|context/store.py|旧 preview/confirm 写 knowledge.memories，以真人确认记录溯源。|
|coordination/engine.py、general_agent、harness|权威终态、业务费用与 epoch、工具执行及验证回执。|
|api.py、Makefile、scripts/verify.py|lifespan 监督消费者，runtime wheel 与单独评测环境。|

## 本次验收环境与产物边界

测试按进程创建随机 PostgreSQL 数据库。基线恢复演练从 0063 向前迁移到 0074。256 与 10K 生成语料使用专用 mi2_eval 库及 CAS，不含真实用户资料。Redis 缓存以任务专属 Compose 服务隔离。原始日志、恢复备份、模型调用账本和机器清单在 evidence/.local/，机器上的权重和运行环境在 .local/。Git 中只跟踪源码、锁、冻结样本生成器和脱敏汇总。

独立推理依赖锁在 config/bge-runtime/uv.lock，权重、tokenizer、图和推理配置在同目录的 model-lock.json。服务默认本地知识检索使用 BGE。显式 fixture 使用独立签名的 1024 维测试模型。历史 300/384 维样本仅在隔离迁移验收中构造，已移除 spaCy 的可执行嵌入器。离线 R4 排序器训练也已实际用 BGE 跑过 16 个样本对。工程索引和个人索引可由权威表及 CAS 重建。
