# 启动、观察和验收

## 服务与消费者

在 v3/ 中使用任务实例的安全配置。需要 Python 3.12、uv、PostgreSQL 16 + pgvector 0.8.1、Redis、可读写的持久 CAS，以及当前用户可读的 BGE 模型目录。首次运行的隔离环境可执行下列命令。已有数据实例应先完成迁移手册的备份和恢复演练。

```bash
make setup-evaluation
make rag-models
make migrate
make dev
```

API 的正常 lifespan 启动索引和作业消费者。作业线程以独立 lease、epoch 和 input hash 领取整理或晋升任务，每 30 秒尝试续约 120 秒的 lease。数据库提交前再次核对所有权与来源。重启服务会继续处理未完成工作。运行独立消费者可执行 `mgar memory worker run`。操作员可以在仓库工作台查询作业原因、索引水位、当前候选和具体使用证据。

|接口|可见内容与操作|
|---|---|
|GET /api/v3/memory/model-readiness|用真实查询探测 BGE 返回的维数与签名。|
|GET /api/v3/memory/status|消费循环状态、作业类型、原因、最旧时间和积压年龄、当前及构建中 generation。|
|GET /api/v3/memory/search|工程 Hybrid；可指定 wait_through_revision 与 timeout_seconds，未追平返回明确错误。|
|GET /api/v3/memory/records/{id} 及 /lineage|来源、内容版本、使用阶段、独立成功与反证统计。|
|POST /api/v3/memory/records/{id}/revoke 及 /sources/{id}/revoke|追加撤销原因，传播来源与方法状态；新准入查询重新核对当前读权限。|
|POST /api/v3/memory/generations 与 /generations/{id}/verify、/activate、/cleanup|实例管理员执行同 namespace 的构建、完整性验收、预期指针切换和旧代清理。|
|个人记忆 API|沿用登录账户、租户、项目、有效期与显式共享规则。工程控制接口要求实例管理员身份。|

使用 `mgar memory jobs reconcile --job-id "$job_id"` 查询专属费用回执。其中的 `external_reconciliation_required` 表示仍缺提供方确定结果。已经被提供方接收、成本未知的请求继续占用预留费用，运营方需要先核对提供方记录。已知结果可以在接管后沿原 job 重放。模型授权、成本、密钥不可读或模型不可访问时，可以独立运行索引、撤销和离线检索。

## 验收入口

在已隔离的数据库和缓存环境中执行。完整验收程序默认运行去重的受影响回归、真实模型与 KB 恢复演练，并从零构建 256 和 10K 生成语料。另有需要已授权模型范围和费用的真实写入评测。每个运行生成独立目录。备份、CLI 串联和故障恢复命令见 [迁移手册](MIGRATION.md)。真实生成授权及冻结评测用法见 [检索与质量报告](RETRIEVAL_ACCEPTANCE.md)。

```bash
set -a
source .env
set +a
make verify TASK=MI2-00
.local/evaluation-venv/bin/python scripts/memory_v2_acceptance.py
```

复核本机已构建的语料时可以读取 .local/mi2-g4-evidence 指向的目录。下列命令再次比对 PG 当前授权集合、检索清单和真实模型签名，然后重跑留出评分及规模延迟测量。

```bash
g4_dir="$(cat .local/mi2-g4-evidence)"
.local/evaluation-venv/bin/python scripts/memory_v2_acceptance.py \
  --corpora "$g4_dir" --quality-corpus "$g4_dir/quality-latest-config"
```

完整验收将逐题排名、正文清单、分阶段 ledger、JUnit 和 SHA256SUMS 写入 evidence/.local/mi2-acceptance-*/。工程测试中的 mock transport 单独标明 fixture_pg，真实生成调用另记 live-model-calls.jsonl。恢复测试要求 pg_dump、pg_restore 和与实例匹配的 PostgreSQL 客户端，原有安全回归还使用项目的 R03 与 R5 锁定沙箱镜像。
