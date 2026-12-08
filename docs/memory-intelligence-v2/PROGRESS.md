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
