# 四种记忆策略的离线任务对照

开发集和持出集各有 20 个不同组件的 Coding 任务，覆盖 inspect、bugfix、feature、refactor，每类各 5 项。每套另有 1 项 GeneralTask 引文核验作为入口对照。冻结文件为 `v3/eval/memory-task-paired/freeze.json`，初次冻结提交为 `87837d7`。每个任务按固定种子排列四臂，各执行一次。单次返回中的模型调用和工具调用逐项计量。

| 臂 | 实际行为 |
|---|---|
| none | 普通任务说明，模型从当前仓库的目录查找目标。 |
| summary | 将相同 40 条历史导航观察按固定历史顺序逆序摘取，在 512 个估算 token 内加入项目上下文。 |
| original_magr | 直接载入 `6a6b196` 的 `MemoryRetriever.search_memory`，使用其无额外 embedder 的 BM25、版本和来源评分。评测适配器将前八条命中对应的原文摘录按相同预算提供给 Coding。原版的 recall、分词和 BM25 函数体经语法树对比与本轮依赖相同。 |
| v2 | 调用生产 `memory.coding.references`、索引与投递校验。使用 1024 维 BGE-M3 和 Hybrid 查询，实际模型请求与工程记忆投递账本均被记录。 |

每个组件的一条历史观察仅说明模块路径。语料在任务前建立，索引完整性检查通过后切换 generation。过程中没有启动恢复或索引消费，每次读到同一代语料。持出任务的修复答案与隐藏算例留在评测器，模型只能访问同一个受限工作区、公开任务与工具返回。每次任务拥有单独的 Run、工具日志和副本。

固定模型是本地确定性工具适配器。它可以从实际请求中的历史导航观察选择路径，也可读当前仓库目录。它按公开目标和刚读取的源码生成受限修改，所有文件读取、增量编辑和测试均经过原 Harness。写任务需项目夹具显式授权。正式结果同时检查 Harness 终态、允许的修改路径、容器单元测试和三组评测器保留的输入。inspect 检查产出中是否包含真实路径和原始表达式。GeneralTask 的两条任务通过生产验证计划、引文回执和发布入口，不消费工程记忆。未测产品 run_app 的配方效果。

`selected_reference_used` 要求适配器确实从本次实际请求的历史引文选择了路径，且同一 Run 的已登记读取工具操作使用了该路径。它是夹具任务中的观测统计。生产 Procedural 资格仍以独立任务、执行前绑定、源和验收回执为准。四臂对同一 case 并行，按每臂实际墙钟计时。这些延迟含该机并发负载。受控适配器没有供应商用量，输入、输出与缓存命中 token 保留 null，外部模型费用为零。

## 复验

从实验分支的 `v3/` 运行，指定尚不存在的本地证据目录名。命令会为本轮创建隔离 PostgreSQL 测试库，并核验锁定模型与容器环境。脚本从当前提交归档业务源码、配置、迁移及测试，用独立 Engine 执行。结果、JUnit 和日志保存在仓库根 `docs/memory-intelligence-v2/evidence/.local/`。

```sh
eval/memory-task-paired/run_frozen.sh paired-recheck
```

`tasks.jsonl` 保存逐任务原始结果，`manifest.json` 记录语料、模型、sandbox 与 generation，`completion.json` 给出执行前后的源码摘要。`summary.json` 按 split/arm 汇总，并按相同任务报告成功率和工具调用的配对差异。真实生成模型任务收益单独列为 NOT_RUN。
