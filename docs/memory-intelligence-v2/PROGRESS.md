# Memory Intelligence v2 实验进度

## 2026-12-08 · MI2-00 基线

本轮以 [完整任务书](IMPLEMENTATION_TASKBOOK.md) 为唯一验收契约。初次检索只找到上一轮任务书，记录了文件缺项。用户提供确切路径后再次读取，获得 716 行原件，SHA-256 为 `ae8906984478b828ddd21889febf70fe65a52137cb1bb3e1df65331ccf14d416`。这解决了规格阻塞。

| 项目 | 本轮核对结果 |
|---|---|
| 源码 | `Loz888/MAGR-Harness` 的远端 `experiment/memory-intelligence-v2` 和远端 `main` 均为 `6a6b19664596a1ed212ea2d51f8205dabfe5a442`。从现有目标远端分支建立独立工作树和同名本地跟踪分支。 |
| 原有工作 | 上轮本地分支 `codex/memory-intelligence-v2-bge-m3` 为 `38a78d1e1625f42b508d37331a0b8ff4c794acc1`，工作树干净，比远端目标多 27 个提交，涉及 101 个文件和迁移 0064–0074。已在新分支快进复用该代码以适配新契约，原分支保留。下方基线测试针对快进前的远端目标源码。 |
| 工程约束 | 已阅读两级 AGENTS、V3.1 队列和 ADR 0001。目标源码最新迁移为 0063。本地 `main` 指针为 `d703fc71f0feeaa4e45b997eecf4081d38f73d30`。 |
| 工作树 | 入场时干净。本阶段跟踪变更限于本进度和脱敏机器记录。隔离环境配置与完整日志保存在 Git 忽略目录或文件中。 |

### 入口核对

| 位置（相对 v3/src/mgar_v3） | 基线观察 |
|---|---|
| `memory/retrieval.py`、`memory/store.py` | 通用检索从按作用域读取的至多 64 条候选开始打分。 |
| `memory/write.py` | `MemoryWriter` 按类型或 high_risk 决定是否要求确认。读取该函数无法证明真实 Owner 与精确候选版本绑定。 |
| `repository_analysis/memory_loop.py` | `AnalysisMemory.record_working` 写摘要 artifact，并构造 Working 的持久化草稿。 |
| `context/builder.py` | `MemoryNote.from_hit` 携带 ID、subject、版本状态、可信度和来源引用。该结构没有记忆正文字段。 |
| `harness/coding_loop.py`、`coordination/engine.py` | CodingLoop 有执行与验证回执。Engine 通过 PostgreSQL advisory lock 获得写者身份并装配服务。新链路的预绑定、实际采用与回执归因待验。 |
| `general_agent/personal_memory.py`、`general_agent/verification_store.py` | 已有个人存储与验证服务。迁移 0062 独立保存 tenant、用户、项目、记忆及版本。 |

### 本轮实测

全新隔离 Compose 项目 `magr-mi2-experiment-baseline` 使用 PostgreSQL 16.12、pgvector 0.8.1、Redis 7.4.7。使用目标工作树的 `uv.lock`、Python 3.12.16 和 fixture 模式，测试在独立生成的 PostgreSQL 测试库中运行。

| 检查 | 实际结果 |
|---|---|
| `make lint`、`make typecheck` | PASS。Ruff 通过，mypy 检查 341 个源码文件。 |
| 定向基线回归 | 首轮 61 项中 10 项通过，51 项因新环境缺少 `local_token` 在设置阶段报错。补齐隔离服务令牌后重跑相同的 61 项，61 通过，0 失败、错误或跳过，用时约 84 秒。 |
| 本地 BGE 依赖探测 | 实际加载上一轮工作树的锁定编码器和本机快照，在 CPU 上编码一条 query 和一条 passage。两条均为 1024 维，L2 范数与 1 的偏差小于 0.00001。权重和 tokenizer 四个文件哈希匹配。加载含校验 20.54 秒，两条分别 0.072 秒和 0.083 秒。此项仅检查依赖可用性。 |
| 本轮真实生成模型 | 0 次调用，费用 0 美元。本轮禁止真实生成模型，真实任务效果实验为 NOT_RUN。 |

原始 stdout、首轮与复验 JUnit、依赖探测回执均在 `evidence/.local/mi2-00-6a6b196/`。下列机器记录包含源码 SHA、模型 revision、权重 SHA-256、用例范围和日志哈希。[基线机器记录](evidence/mi2-00-baseline.json)

在同一隔离工作区的 `v3/` 下可复验基线。所需服务配置通过当前工作区的本地 `.env` 读取。

```sh
make deps-up COMPOSE_PROJECT=magr-mi2-experiment-baseline
make setup-evaluation
make lint
make typecheck
.local/evaluation-venv/bin/python -m pytest -q \
  tests/test_v33_memory_schema.py tests/test_v33_memory_write.py \
  tests/test_v33_memory_retrieval.py tests/test_v33_memory_agent.py \
  tests/test_v33_context_compaction.py tests/test_general_agent_ga10.py
```

### 卡片与验收状态

| 范围 | 状态 | 依据和下一步 |
|---|---|---|
| MI2-00 | PASS | 已核对分支、基线、已有工作、权威原件及三项冻结设计。见 ADR。 |
| MI2-01 至 MI2-10 | NOT_RUN（验收） | 正在适配精确审批、真实配方绑定、公平索引、四路检索、实际入口及维护。 |
| MI2-11 至 MI2-13 | NOT_RUN | 待本轮候选的集成、实验和交付记录。 |
| v2 工程验收、四路检索质量矩阵、四组任务效果 | NOT_RUN | 本轮结果限于基线和 BGE 依赖探测。 |
| 数据操作范围 | 仅隔离测试库 | 本阶段没有操作用户实际业务库。 |

本轮设计决定见 [实施 ADR](../../v3/docs/adr/0019-memory-intelligence-owner-review.md)。

## 2026-12-08 · 候选、配方和索引阶段

治理提交 `fbb1481` 增加迁移 0075、候选/审批 API 和浏览器审阅页。隔离服务的真实浏览器操作能够读取证据与前驱，通过登录会话与 CSRF 提交精确候选审批。该次测试使用专用测试账户。配方由 Repository Analysis 的任务创建事务预绑定，使用与验证分开留痕。专项实测的 4 个验证 Run 得到 1、2、2、3 个独立成功，随后批准版本用于第 5 个普通任务。撤销一条支持后降为 2，活跃集合移除该版本。首次 SQL 列歧义及 Git commit 与文件 blob 标识混淆均已修复。原始失败与通过回执在 `evidence/.local/governed/recipe-{1..5}.log`。组合回归和浏览器证据在 `evidence/.local/candidate-governance/`。

| 卡 | 当前验收状态 | 本轮证据和未完成工作 |
|---|---|---|
| 01–04、10 | NOT_RUN（整卡） | 候选幂等、风险、版本和浏览器测试已执行；等待汇总最终迁移演练、CLI 及完整候选回归。 |
| 05 | NOT_RUN（整卡） | 独立绑定、同目标去重、Owner 与撤销的单条端到端场景已通过，其他入口单列核查。 |
| 06–07 | NOT_RUN（整卡） | 已锁定本地真实 BGE 和交叉编码器。早期测量库的 0075、0076 校验和变化，保留诊断；最终数据用冻结迁移新建。 |
| 08–09、11 | FAIL（首轮入口回归） | 源码已接入请求与持久补偿。第二次入口回归 11 项中 4 通过、7 失败，涉及历史数据准备、来源正文和配置。正在复验。 |
| 12 | NOT_RUN（最终检索和任务效果） | 开发集用于选参。持出尚未用于本轮通过声明。真实生成模型调用 0，费用 0。 |
| 13 | NOT_RUN | 当前独立工作树有未提交的实现，尚未发布。 |

## 2026-12-08 · 真实入口复验

治理与采纳来源冻结于 `80988aa`。治理组合 51 项实际通过，浏览器回执单独保存。索引与检索冻结于 `8e0e270`，21 项索引契约复验通过。100K 的首轮 BM25 查询超时；SQL 执行计划显示每个倒排命中重复计算完整语料的长度统计。调整后同一问题在开发库耗时 0.853 秒，待正式规模矩阵。

| 回执 | 本轮结果 |
|---|---|
| `governed/entry-regression-4.log` | 14 项中 12 项通过。续办任务查询缺少同线程父任务词，人工检索接口无 commit 时排除了 commit 作用域，已分别修复。 |
| `governed/entry-regression-5.log` | 6 项中 4 项通过。测试客户端未绑定回环地址，另一个测试将调用 ID 当作请求对象；修复测试客户端与观测器。 |
| `governed/entry-regression-6.xml` | 11 项通过，零跳过。覆盖在线补偿、重启、实际 Coding 请求、发出前撤销及 Repository Analysis 召回。 |
| `governed/recovery-1.log` | 2 项通过，真实 PG 租约接管后旧 worker 无法提交，受控 Coding 任务通过时可记录失败的具体采用步骤。 |
| `governed/recipe-6.log` | 2 项通过，包含精确通过审批后在普通检索中显现的配方，以及不能事后绑定已完成 Run。 |

上述路径位于本目录的 `evidence/.local/`。重复执行的节点保留每次尝试，不累加为独立测试数。全仓诊断已按文件分片启动，共收集 3266 个不同节点。本轮尚无生成模型供应商用量，真实业务效果保持 NOT_RUN。

## 2026-12-08 · 冻结验收和检索复核

注册门首次在干净的 `2bbcd3b` 独立检出中实际执行 164 项，163 通过、1 失败，零跳过。失败用例没有启用 v2 便要求它产生拦截记录。保留原断言，显式打开自动接入开关，复跑该节点和迁移合同共 3 项通过；其中包含故障迁移的 PostgreSQL DDL 与账本原子回滚。首轮原始材料已复制到 `evidence/.local/registered/20261208T054852Z-98ceba0b/`，复验见 `governed/gate-repair.xml`。

发出前撤销专项扩展到 Repository Analysis 的预算预约窗口。捕获的实际传输体与持久化请求体逐字段相同，撤销后没有记忆正文，原目标、权限及待审批保持。该组 22 项通过。配方专项又增加了错误 digest、运行中旧 epoch、Run 总体成功而配方自身失败，以及同一终态二次投递；复验一项组合场景通过。材料见 `governed/dispatch-final.xml` 与 `governed/recipe-failure-2.xml`。

`efc6658` 的隔离迁移已从 0063 恢复到 0080 并验证两代切换；`6d726c5` 的 runtime 和 full 发布包按冻结提交实际构建，分别核对 1089、1611 个文件。运行包没有 eval/tests，本轮契约、测试和两类实验入口均进入 full 包。`evidence/.local/release-6d726c5/packaging.json` 保存归档 SHA。

`fe54f24` 的 1K 主质量实验已经独立复算 640 行。重排臂通过预定门，BM25、Dense 和普通 Hybrid 各自未达到全部指标。另有独立的 Top-10 真实运行。原始语料、来源及 unknown 显示字段的限制见[独立复核](RETRIEVAL-REVIEW.md)。100K 实测发现积压计数查询成本过高，新查询的实测与性能复验单列，以最终检索候选的回执结算。

## 2026-12-08 · 修复复验及冻结检索结果

在 `6d726c5` 的独立检出复跑完整注册工程门，167/167 通过，0 跳过，666.197 秒，前后源码指纹相同。见 `evidence/.local/registered/20261208T060457Z-7578ec94/result.json`。后续纳入真实 cross-encoder、语义近似建议、旧 runner 和续办整体注入预算的注册门在 `d8a6bfc` 冻结检出中单独执行。该检出的 lint 通过，mypy 通过 368 个源码文件。

| 卡片 | 本轮改动与实测 |
|---|---|
| MI2-04、MI2-10 | `1257dee` 提供显式只读的同范围近似建议。对候选的正文和来源保持不可变。真实 BGE/PG 在单独检出和浏览器中均通过，见[治理回执](evidence/candidate-governance.json)。 |
| MI2-07、MI2-08 | `e3e27ea` 及 `dcd6ebe` 修复续办请求中重复提示绕过预算。旧逻辑在 364 Token 配额下实测使用 585；修复后仍保留带证据的正文，辅助提示按剩余空间加入。库分析与恢复组合 9 项通过。 |
| MI2-07 | 故障和操作纳入 Episodic、Procedural，架构事实用 Semantic，续办保留当前 Run 投影并选 Episodic。四种检索方案的 160 个冻结问题和任务实验的 40 个 Coding 目标在新旧规划器的 query、类型、Top-K、候选和上下文预算逐项相同。 |
| MI2-09、MI2-11 | 历史 runner 允许缺少 Git commit，旧记忆桥接在业务 finish 触发 KeyError。`dcd6ebe` 修复后同一 Run 可幂等结束，且没有缺少身份的 Coding 来源。原失败与恢复专项 3/3，再跑四路检索、分析、Coding 和旧 runner 共 21/21。 |
| MI2-12 | 在最终检索快照 `3896dbb` 从原始有序 ID 独立复算四臂 640 个 Top-5 请求。2361 个命中均有公开版本/复验标记，682 次 unknown 均需要复验。1K 持出仅 Hybrid+Reranker 达到全套预定目标。详见[独立复核](RETRIEVAL-REVIEW.md)。 |

专项回执分别为 `governed/injection-budget-{1,2,3}.{log,xml}`、`governed/legacy-runner-1.xml` 与 `governed/planner-wire-1.xml`。旧 runner 的原失败位于 `full-regression/group-diagnosis-01.xml`。冻结的 1K、10K、100K、1M 规模统计、四策略运行及全仓失败重放继续分开汇总。真实生成模型调用仍为 0。

## 2026-12-08 · 个人数据恢复与旧设备回归

隔离源库中预置两个账号、两个租户和 3 条个人偏好。将 0063 备份恢复至随机数据库，前向迁移并用真实 BGE 构建工程与个人代。恢复后分别从各账号读取并对照原始内容 SHA，4 次错误身份读取均拒绝；工程索引中的个人 ID 为 0。删除一个账号的记忆后立即无法召回，消费索引变更后对应分块消失，另一账号仍能读取。最终冻结于 `b737b7d`，恢复库内操作未改变源库。[迁移回执](evidence/migration-rehearsal.json)

长路径独立检出首轮在 model-doctor 得到 BGE_UNAVAILABLE。Linux Unix socket 的路径上限为 107 字节，本次原地址为 113 字节。修复按原临时目录和锁定模型隔离工作进程并缩短地址；真实 BGE 和重排专项 6/6。后续个人清理演练曾因脚本将 actor 数组传成 tuple，被 PostgreSQL 拒绝。改为配置合同定义的 list 后完整备份、恢复、切换和清理重跑通过。失败见 `governed/personal-migration-{2,3}.log`，通过记录见 `governed/personal-migration-4.log`。

`d8a6bfc` 扩大注册工程门首轮 189 项，187 通过、2 失败、0 跳过。Python 和 Go 的设备回执显示非特权容器无法读取临时测试工作区。该次启动测试进程时使用了 0077 umask。保留私有证据目录权限，按 runner 原有 0022 文件创建模式在同一冻结源码复验，两项均通过。原始 CAS 诊断和 JUnit 在 `registered/20261208T062926Z-5642ebe9/` 与 `governed/runner-umask-repair.xml`。完整目标在后续冻结检出中重跑。

## 2026-12-08 · 候选工程门及双规模复核

`ef42813` 在独立检出通过 189/189 个去重注册测试，0 跳过，命令历时 777.417 秒，前后源码指纹均为 `4b3462e4384f5a9ba148ab17f66382f662c0d0d63b9c9d7efabb1d9ce51e087a`。JUnit 与命令日志为 `registered/20261208T064421Z-bdf9be88/`。该检出重跑 1K 与 10K 各 640 个四臂请求，其命中、逐条分数、版本标志、规划器和理由与检索开发冻结快照逐行一致。[双规模结果](RETRIEVAL-REVIEW.md)

MI2-07/08 的最终派发检查在 `e73797b` 改为按请求批量读取权限、版本和来源。实际 PostgreSQL 对 1 条和 4 条记忆均使用 2 次读取，能识别同一回执夹带改写正文、错误账号和合法重复引用。查询时记录本次实际模式及注入预算。库分析、审批工作台与相邻专项 16/16，Coding 定向检查 3/3；两组有重叠。原建树过程中另有 pytest 旧临时目录清理警告，业务断言均通过。完整注册目标在新的独立检出重跑，当前结果尚未计入。

百万规模物理建库耗时 3571.427 秒。1,000,000 条来源中 999,964 条合格，1,001,277 个分块，9,965 个不同向量。版本扩展沿用相同正文的固定向量；结果包括物理 PostgreSQL/pgvector 容量压力，独特正文规模另报。真实生成模型调用 0。

## 2026-12-08 · 最终注册门与产品包

`e73797b` 的 189 个注册测试全部通过，零跳过，命令运行 650.546 秒。JUnit 的 189 组类名与节点名均唯一，起止源码 SHA-256 均为 `2e5188f7b64334a5650125285c7d57ee2c7abb47d4c41a1afef0cc780be9736f`。同时通过 lint 与 368 文件 typecheck。三个告警来自 Jieba 的 Python 字符串转义。[注册结果](evidence/registered-engineering.json)

隔离安装实际构建的产品 wheel，在仓库外关闭 PYTHONPATH，运行管理 CLI、从已安装目录校验全部 58 个 SQL 文件、两个固定模型配置和 Owner 页面。窗口内用该 wheel 产生一个查询、两个文档的单位化 1024 维向量，并对题目与两段说明实际重排，相关段排在第一位。包内隔离了开发依赖与评测模块。[产品包与推理](evidence/installed-runtime.json)

四档性能 64 个单元均有预热和计时回执。对原始行独立复算每格的成功数、全部请求的 P50/P95/P99、成功 QPS 与完成 QPS，分别为 320/320、315/320、258/264、37/264 按所请求模式成功。百万档并发 50 的四种模式各 0/50；超时或降级已计入。规模与资源实测见[完整矩阵](RETRIEVAL_SCALE_RESULTS.md)。全仓首轮失败和新冻结候选完整复验见[全仓回归](REGRESSION.md)。真实生成模型调用 0，费用 0。

## 2026-12-08 · 完整四臂及四策略对照

`3896dbb` 的检索资料已封存。六组质量运行 3,840 条、64 个性能单元 1,168 个计时请求与 64 次预热，总计 5,072 行。1K、10K 直接请求 Top-5/Top-10，100K、1M 从实际 Top-10 对前五及前十评分。各规模有 160 个相同的冻结问题。持出重排的 72 个正例分别命中 59、50、40、45；四档均无越权命中。[四档质量](RETRIEVAL_SCALE_QUALITY.md) · [封存指纹](evidence/retrieval-matrix.json)

冻结业务候选 `ef42813` 的任务实验完成。42 项独立任务通过四种策略产生 168 行配对结果，全部完成；每个划分的各臂分别为 21/21。逐个核对 160 个 Coding Run、642 个夹具请求、722 个工具预算单位，1,364 次唯一预留全部能映射回对应任务。持出集的 v2 有 6 项实际从历史选对路径，旧检索有 20 项，无记忆 0 项。所有策略均可从工作区完成这批任务。额外 8 项 run_app 逐条通过实际 HTTP 和清理复核。[任务收据](evidence/paired-task-independent-audit.json) · [服务回执](evidence/paired-service-lifecycle.json)

真实供应商调用与费用仍为零，供应商输入、输出和缓存 Token 均为 null。G5 真实库尚未指定。最新候选全仓回归仍在独立环境执行。

## 2026-12-08 · 全仓首轮候选与四项同机对照

`fe18d55` 以相同业务源码和独立评测环境执行完整 3,275 项。1,509、1,748 与 18 节点的三份 JUnit 互无重复，3,271 通过、4 失败、零 error、零 skip。失败涉及两条 H12 一秒退出核验、一条 H06 两秒租约启动与一条 Go 缺失 API 编译环境。低负载下按原镜像和断言，对同一四项先后运行公开基线与固定候选，分别 4/4 通过；原全仓结果保持 FAIL。等其他实验退出后，在相同候选新建任务专用 PG 和 Redis 启动最后一次完整复验。3,275 个节点全部重新运行，时间敏感项串行，其他分片不重复收集这些节点。原件及两套 JUnit 的 SHA 见[全仓审计](evidence/full-regression-audit.json)。

## 2026-12-08 · 最终离线验收

在时间敏感用例独占且其他实验已退出的条件下，`fe18d55` 最后一次从头实跑 3,275 个唯一测试。耗时约 77 分钟，3,274 通过，1 失败，零错误、零跳过。独占 19 项全部通过。H12-R08 的 Go 原行为编译器收到 SIGKILL，目标阶段正常退出；公开基线和同一候选随后分别用原参数复测该失败用例，均为 1/1。原整套结果仍为 FAIL。[最终三份 JUnit 及两个同机对照的 SHA](evidence/full-regression-final.json)

注册工程门 PASS，真实 BGE 与交叉重排 PASS。1K 主检索质量门 PASS，全规模质量与容量 FAIL。四策略受控任务实验完成，真实生成模型和真实业务效果 NOT_RUN，实际客户数据迁移 BLOCKED。运行、完整源码包以固定源码构建；远端仅按本次授予的独立分支和待审 PR 权限交付。卡片状态与用户协助条件详见[验收记录](ACCEPTANCE.md)。

## Git 交付

提交 `a7e6d81a84fe57b09ae32045c2389ae177aa705e` 已从独立分支推送并创建[草稿 PR #2](https://github.com/Loz888/MAGR-Harness/pull/2)。GitHub 返回 OPEN、draft=true、目标 main。此次操作后实读远端 main 为 `6a6b19664596a1ed212ea2d51f8205dabfe5a442`，本地主线为 `d703fc71f0feeaa4e45b997eecf4081d38f73d30`。本条记录另行提交至同一 PR。代码、迁移、Web、配置与依赖的 Git 对象和已验候选一致。[候选校验记录](evidence/candidate-acceptance.json)

## MI2-11 · Go 冷编译内存修复

回看最终低负载全仓失败的原始 cgroup 和内核事件，确认同一容器在 256 MiB 上限杀死了 Go 编译器。历史全仓仍记录 FAIL。原镜像六次冷编译对照均完成，默认峰值为 254,124,032 与 257,265,664 字节。128 MiB Go 运行时目标的峰值为 205,033,472 与 206,467,072 字节。原始对照见 `evidence/.local/go-heap-validation-01/`。

仅对独立回归验证器的 Go 命令按容器内存的一半设置 GOMEMLIMIT。租约、执行回执和验证环境签名都绑定此配置。新用例在真实容器内读取环境变量并检查回执。原生验证模块首轮 4/5，Go 正反例与新用例通过。剩余 Mocha 用例所引用的镜像无法启动，将在已恢复依赖的固定评测树中复验。Ruff 首轮报告一处超行长，修复后通过。mypy 通过。本轮真实生成模型调用及费用均为零。

固定评测树恢复原 241 项哈希匹配的测试输入，并用全仓已有的 Mocha 镜像复验，原失败节点 1/1 通过。Go 正向行为/目标回执实测峰值分别为 205,340,672 与 207,495,168 字节，OOM 增量均为零。故意语法错误的命令仍然退出 1。[原故障与冷启动收据](evidence/go-verifier-memory.json)

候选 `27e5042` 的全仓独占段再次捕获 H12 服务恢复失败。原始回执显示服务退出码 0、端口释放、容器移除，1 秒内的 graceful 证明失败。执行路径把控制器的授权和归属预检耗时包含在 SIGTERM 宽限期中。修复将计时移至有权发送信号的 Docker 请求发出前，同时用一次 inspect 读取同一容器的归属与状态。信号发送失败时保留明确失败，继续按原契约清理。定向真实 Docker 用例覆盖正常退出、慢授权和忽略 SIGTERM，3/3 通过；命令归属与恢复测试 18/18 通过。原时限与服务程序保持一致。

固定候选 `47b64b8` 在新的 Python 3.12.16 锁环境和独占数据库中开始收集，3,277 个 node ID 和三个分片选择均有可重放清单。19 个独占节点全部通过。安装包从干净树及评测树构建结果字节一致，447 个成员通过 RECORD 校验，所有非元数据成员与 Git 逐字节一致；安装态真实 BGE 和重排通过。[产品包](evidence/installed-runtime-47b64b8.json)

同一候选在两个随机隔离库重新完成 0063 至 0080 备份恢复、两代切换、读者排空与定向清理。备份和恢复包括 3 条个人记忆，4 次跨账号或租户读取全部被拒，源库校验通过。实际业务库仍待指定。[迁移回执](evidence/migration-rehearsal-47b64b8.json)

## MI2-12 · 容量条件下的开发集复验

10K、100K、1M 共 400 次真实检索、80 个不同开发问题、每次最多 16 条候选，使用已冻结的模型和六个阈值。100K 的 HNSW 候选包含 49/72 个相关目标，精确余弦包含 72/72；1M 默认路径在 32 次 HNSW 与 48 次精确回退下包含 60/72，独立精确对照包含 72/72。第二份指标实现逐题校验作用域、候选去重、分母和每个阈值结果。5 个运行的原始收据已归档。本次开发诊断未增加原持出样本，也未改动产品排序或默认阈值。[实验结果](RETRIEVAL_SCALE_QUALITY.md)

## MI2-12 · 四策略复验的版本绑定

原服务实验把题集首次运行的产品 SHA 同当前执行 SHA 绑定，归档器还按目录名称猜测题集。评测入口现逐一比对运行包所有 377 个文件与请求提交的 Git blob，在执行前后各取一次指纹。题集保留原始字节和历史参考 SHA，新运行单独记录产品 SHA。已验证修改一个文件或增加文件均被拒绝。两份历史服务样本使用任意新名称复放，一份保留第一次失败，另一份保留修复后通过；题集字节被改变时归档拒绝。原始目录未改动。诊断见 `evidence/.local/go-heap-validation-01/task-controller-replay.json`。

全仓普通分片在固定候选 `47b64b8` 捕获一处独立测试竞态。被测超时子进程在 `/proc/<pid>/stat` 的存在检查和第二次读取之间被内核回收，原始异常为 FileNotFoundError。检查现只读一次，已回收和仍为僵尸态两种既有预期均可观测，运行中的目标子进程仍失败，独立无关进程必须继续存活。原超时和生产进程组操作保持一致。原模块 11/11 已复验。

固定产品 `47b64b8` 的注册工程门完成 189/189，零失败、零跳过，运行前后指纹一致；耗时 532.099 秒。交付树 lint 通过，mypy 检查 368 个源码文件。该固定产品在 1K 和 10K 以原阈值各实跑 640 次四臂检索，原持出重排结果分别为 59/72、50/72，无答案误返分别为 0/8、1/8，逐题权限和分数独立复核完成。真实生成模型调用和费用均为零。[本次注册工程回执](evidence/registered-engineering-47b64b8.json)
