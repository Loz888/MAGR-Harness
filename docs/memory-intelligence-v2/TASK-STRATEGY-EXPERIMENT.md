# 四种记忆策略的离线任务对照

开发集和持出集各有 20 个不同组件的 Coding 任务，覆盖 inspect、bugfix、feature、refactor，每类各 5 项。每套另有 1 项 GeneralTask 引文核验作为入口对照。冻结文件为 `v3/eval/memory-task-paired/freeze.json`，初次冻结提交为 `87837d7`。每个任务按固定种子排列四臂，各执行一次。单次返回中的模型调用和工具调用逐项计量。

## 正式候选结果

`ef42813608eb599f203bdab67f539c7899af5b6b` 的独立归档在相同的 42 项任务上完成 168 个策略单元。开发与持出各有 20 项 Coding、1 项 GeneralTask，各臂均通过 21/21。下面列出每套的真实预算计量与引用采用。任务 P95 使用各自 21 项墙钟测量的近秩，单位为秒，包含本机四臂并发负载。

| 策略 | 模型调用 | 工具预算使用 | 带引用的实际请求 | 确认采用的任务 | 开发 P95 | 持出 P95 |
|---|---:|---:|---:|---:|---:|---:|
| 无记忆 | 90 | 100 | 0 | 0 | 95.86 | 90.33 |
| 抽取摘要 | 77 | 87 | 77 | 13 | 94.22 | 89.49 |
| 既有 MAGR 检索适配 | 70 | 80 | 70 | 20 | 91.53 | 87.79 |
| v2 Hybrid | 84 | 94 | 84 | 6 | 96.17 | 89.69 |

同一套 21 项任务中，v2 相对无记忆少 6 次受控模型调用及 6 次工具预算使用；既有 MAGR 适配臂分别少 20 次。四臂在此导航夹具上的成功率持平。所有策略的错误采用均为 0。实际发送的 642 个模型请求都通过规范化载荷哈希核对，722 个工具预算单位均可溯至唯一收据。供应商输入、输出与缓存 token 无原始计量，费用为零。没有据此计算 token 或真实业务成本降幅。复验复用了首轮的任务与语料，独立样本仍为 42 项。首例、按组区间、运行时指纹和原始文件哈希见[正式候选对照记录](evidence/paired-task-strategies-ef42813.json)。

```sh
MI2_PAIRED_SOURCE_SHA=ef42813608eb599f203bdab67f539c7899af5b6b eval/memory-task-paired/run_frozen.sh paired-candidate-recheck
```

## 四种策略

| 臂 | 实际行为 |
|---|---|
| none | 普通任务说明，模型从当前仓库的目录查找目标。 |
| summary | 将相同 40 条历史导航观察按固定历史顺序逆序摘取，在 512 个估算 token 内加入项目上下文。 |
| original_magr | 直接载入 `6a6b196` 的 `MemoryRetriever.search_memory`，使用其无额外 embedder 的 BM25、版本和来源评分。评测适配器将前八条命中对应的原文摘录按相同预算提供给 Coding。原版的 recall、分词和 BM25 函数体经语法树对比与本轮依赖相同。 |
| v2 | 调用生产 `memory.coding.references`、索引与投递校验。使用 1024 维 BGE-M3 和 Hybrid 查询，实际模型请求与工程记忆投递账本均被记录。 |

每个组件的一条历史观察仅说明模块路径。语料在任务前建立，索引完整性检查通过后切换 generation。过程中没有启动恢复或索引消费，每次读到同一代语料。持出任务的修复答案与隐藏算例留在评测器，模型只能访问同一个受限工作区、公开任务与工具返回。每次任务拥有单独的 Run、工具日志和副本。

固定模型是本地确定性工具适配器。它可以从实际请求中的历史导航观察选择路径，也可读当前仓库目录。它按公开目标和刚读取的源码生成受限修改，所有文件读取、增量编辑和测试均经过原 Harness。写任务需项目夹具显式授权。正式结果同时检查 Harness 终态、允许的修改路径、容器单元测试和三组评测器保留的输入。inspect 检查产出中是否包含真实路径和原始表达式。GeneralTask 的两条任务通过生产验证计划、引文回执和发布入口，不消费工程记忆。主矩阵中的通用入口用于引文核验。run_app 的 HTTP 就绪与清理使用单独的两项任务和八个 Run。

`selected_reference_used` 要求适配器确实从本次实际请求的历史引文选择了路径，且同一 Run 的已登记读取工具操作使用了该路径。它是夹具任务中的观测统计。生产 Procedural 资格仍以独立任务、执行前绑定、源和验收回执为准。四臂对同一 case 并行，按每臂实际墙钟计时。这些延迟含该机并发负载。受控适配器没有供应商用量，输入、输出与缓存命中 token 保留 null，外部模型费用为零。

## 复验

从实验分支的 `v3/` 运行，指定尚不存在的本地证据目录名。命令会为本轮创建隔离 PostgreSQL 测试库，并核验锁定模型与容器环境。脚本从当前提交归档业务源码、配置、迁移及测试，用独立 Engine 执行。结果、JUnit 和日志保存在仓库根 `docs/memory-intelligence-v2/evidence/.local/`。

```sh
eval/memory-task-paired/run_frozen.sh paired-recheck
```

`tasks.jsonl` 保存逐任务原始结果，`manifest.json` 记录语料、模型、sandbox 与 generation，`completion.json` 给出执行前后的源码摘要。`summary.json` 按 split/arm 汇总，并按相同任务报告成功率和工具调用的配对差异。真实生成模型任务收益单独列为 NOT_RUN。

## 旧候选首轮

`2c6086e260ecad3f3597705a2465cfdabf7bae37` 的 168 个任务策略单元完成。开发集和持出集的各臂均通过 21/21。其中每套的 20 项 Coding 任务实际调用受控模型，1 项为通用引文核验。两套的分臂计数恰好一致。

| 每套 21 项 | 受控模型调用 | 工具预算使用 | 确认从历史选择正确路径的任务 |
|---|---:|---:|---:|
| 无记忆 | 90 | 100 | 0 |
| 抽取摘要 | 77 | 87 | 13 |
| 既有 MAGR 检索适配 | 70 | 80 | 20 |
| v2 Hybrid | 84 | 94 | 6 |

160 个 Coding Run 共 642 次受控模型调用、722 次工具预算使用。逐请求引用字节数、注入请求数与逐任务费用账本的对账差异为零。工具预算包括 482 次工具操作、120 次 baseline 和 120 次 application 检查。全部通过的任务均可用仓库目录完成。在这个夹具上，旧检索适配器对精确组件名最有效。四组成功率相同，模型/工具计数差异反映目录查找步骤。语料仅 40 条，任务共用五种算术模板，不能估计真实生成模型在开放式任务中的效果。详表、首例、逐任务延迟、配对计数和原始文件哈希见 [首轮对照记录](evidence/paired-task-strategies-2c6086e.json)。

首轮 JUnit 记录 1 个控制器用例通过。pytest 对共享旧临时目录清理发出 12 条警告。运行期间包装脚本的更新使其在 pytest 完成后读取尾部时报错；使用冻结的汇总程序从已封存的 168 行结果单独生成了报告。程序执行前后业务源码哈希相同。`operation-budget-receipts.jsonl` 为只读导出的请求/工具收据，`request_hash` 是预留的幂等键，`dispatched_hash` 是送出请求内容的哈希，逐请求与完整 intent 的哈希另作校验。

run_app 单独的冻结协议为 `v3/eval/memory-task-paired/run_app_freeze.json`。入口使用 GeneralTask 的 Coding 能力绑定、独立的 fixture 执行预算和服务计划，在隔离容器内分别访问开发服务的 `/healthz` 与持出服务的 `/ready`，检验同树服务回执、就绪和清理，由独立验证器完成发布。各四臂共享同一开发或持出任务和权限。

## run_app 补充结果

在生产候选 `ef42813608eb599f203bdab67f539c7899af5b6b` 上，两套各四臂共 8 个独立 Run 全部完成。每个 Run 都经过真实的 GeneralTask 能力领取、CodingLoop、容器启动和独立 GA05 验证发布。8 个生命周期回执分别证明所声明端口的服务进程、预期路径 HTTP 200、进程退出、端口释放和容器删除，孤儿进程数均为零。该部分使用隔离 PostgreSQL、真实 Docker 和 BGE-M3、受控模型，共 22 次模型调用、38 次工具预算使用，外部生成费用为零。

每套的既有 MAGR 检索适配器从实际历史引用选中入口，使用 2 次模型和 4 次工具。其他三臂各使用 3 次模型和 5 次工具，通过仓库目录找到入口。摘要和 v2 在请求中提供了引用，本夹具的路径选择器未从中采用服务入口。首轮开发负例保存在原始目录；样例服务的启动日志不符合已有 Ready 行契约。修复夹具后重新冻结，再首次执行持出集。两个样例只说明固定配置下的服务生命周期与实际计量。详见[逐 Run 结果和证据索引](evidence/paired-service-lifecycle.json)。

复验时从 `v3/` 运行以下命令，另选未使用过的输出目录名。

```sh
MI2_PAIRED_SOURCE_SHA=ef42813608eb599f203bdab67f539c7899af5b6b eval/memory-task-paired/run_frozen.sh service-recheck --run-app
```

独立证据目录中的 `manifest-at-execution.json` 保留运行时的原始 manifest 字节。归档后的 `manifest.json` 增加复验命令、配置哈希和两份原始文件的校验值。`raw.jsonl` 与 `tasks.jsonl` 共享同一份只读结果；`cases.jsonl`、`metrics.json`、`failures.md`、`acceptance.json`、`report.md` 分别给出冻结任务、区间与分母、失败、分拆门和复现说明。

## 固定产品 47b64b8 的服务复验

原服务题集 SHA-256 为 `ca15eb89561f40385542f9e4d559056deac4e8d37c6e7c38f01645de8780d3a6`。执行前后对照 377 个产品文件的 Git blob。开发与持出各四臂全部成功，8 个独立 Run、16 条原生服务回执、22 次受控模型调用、38 个工具预算单位。逐一核对 HTTP 状态、端口、进程退出、容器移除、Verifier 发布和 60 条预算回执。外部调用与费用均为零。完整实测分臂延迟、实际采用以及原始哈希见[本轮审计结果](evidence/paired-service-lifecycle-47b64b8.json)。

```sh
cd v3
MI2_PAIRED_SOURCE_SHA=47b64b8ee9385a8663659aba4446f8078dacaabb eval/memory-task-paired/run_frozen.sh new-service-check --run-app
python ../docs/memory-intelligence-v2/evidence/audit_service_tasks.py ../docs/memory-intelligence-v2/evidence/.local/new-service-check eval/memory-task-paired/run_app_freeze.json
```


## 固定产品 47b64b8 的四策略复验

42 道题共 168 个策略单元。每臂开发 21/21、持出 21/21，160 个 Coding Run 的模型/工具预算与实际请求逐项对账。8 个 GeneralTask 单元使用其自身的确定性验证和发布回执。641 次受控模型调用、721 个工具预算单位，共 1,362 条独立操作收据，实际供应商费用 0，供应商 Token 无观测。四个策略的任务成功率持平。42 分 22 秒为四臂成组并行的实测墙钟时间，期间同机有另一个全仓回归。[本次配对审计](evidence/paired-task-strategies-47b64b8.json)

| 划分与策略 | 完成 | 受控调用 | 工具单位 | 观察到采用 | 错误采用 | P50 / P95 秒 |
|---|---:|---:|---:|---:|---:|---:|
| dev/none | 21/21 | 90 | 100 | 0 | 0 | 78.48 / 94.82 |
| dev/summary | 21/21 | 77 | 87 | 13 | 0 | 75.60 / 90.42 |
| dev/original_magr | 21/21 | 70 | 80 | 20 | 0 | 75.49 / 91.28 |
| dev/v2 | 21/21 | 84 | 94 | 6 | 0 | 79.80 / 95.78 |
| holdout/none | 21/21 | 90 | 100 | 0 | 0 | 51.54 / 88.63 |
| holdout/summary | 21/21 | 77 | 87 | 13 | 0 | 51.21 / 84.57 |
| holdout/original_magr | 21/21 | 70 | 80 | 20 | 0 | 50.50 / 82.66 |
| holdout/v2 | 21/21 | 83 | 93 | 7 | 0 | 53.00 / 84.22 |

逐单元比较上一次完整受控实验，调用数和工具单位的变化来自持出题 `pepper` 的 v2 臂。本次实际采用了模型请求中的路径，随后 4 次受控调用、5 个工具单位完成；此前为 5 次调用、6 个工具单位。该题两次均成功。其余 167 个单元的成功状态、调用数、工具单位与采用判据均一致。
