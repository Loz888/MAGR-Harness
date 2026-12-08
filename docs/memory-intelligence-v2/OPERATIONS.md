# 项目记忆的运行、迁移和恢复

以下命令在仓库的 `v3/` 目录运行。操作员先将实例、项目、仓库、允许的 actor、PostgreSQL、Redis 和 CAS 指向同一受权范围。真实业务迁移须有明确的源库、目标库和命名空间清单。本轮实例使用单独的回环数据库，真实个人记忆不进入仓库。

## 服务与权限

安装锁定依赖，准备 CPU 推理环境与指定 revision 的 BGE 权重，启动原 Harness 服务。若已有本地快照，准备命令逐一校验文件哈希；缺失文件从锁指定的源获取。

```sh
make setup
make migrate
make rag-models
uv run --frozen --no-editable --no-dev mgar memory model-doctor
MGAR_V3_MEMORY_INTELLIGENCE_ENABLED=true \
MGAR_V3_MEMORY_EXTRACTION_MODE=host \
MGAR_V3_MEMORY_RETRIEVAL_MODE=hybrid \
make dev
```

`memory_intelligence_enabled` 默认关闭，`memory_retrieval_mode` 默认 BM25。生产启用 Hybrid 时显式选择 `hybrid`。服务启动后用原 Engine 消费完成事件和索引积压，空闲轮询默认 30 秒。重启可继续处理未完成的持久任务。同一库的离线写 CLI 与在线应用共用排他 Engine 锁。在线维护调用 API，离线维护先有序停止本实例的写者。

`GET /api/v3/memory-intelligence/capabilities` 返回启用情况、抽取模式、授权状态、空间签名、generation 和水位。宿主模式从确定性收据提取经历；模式 `model` 还要求本项目作用域与用途匹配的独立 profile、预算和调用授权。本轮全部生成式测试使用受控传输。

使用 `hybrid_rerank` 前，运行 `uv run --frozen --no-editable --no-dev python -m mgar_v3.rag.cross_encoder prepare` 安装并校验独立重排快照。BGE 与重排均在本机运行。

使用已登录的 Owner 浏览器打开 `/memory-intelligence/review`，核对同项目、仓库和模式下的证据、正文、风险、版本、前驱和支持 Run。审批绑定页面当前 revision、digest 和来源指纹，提交校验会话与 CSRF。若返回冲突，重新读取候选和差异后决定。低风险候选有可核实的来源时自动接纳；高风险、冲突与 Procedural 需要 Owner。未达到三次独立验证的配方仍处于证据不足状态。

## 检索和补偿

```sh
uv run --frozen --no-editable --no-dev mgar memory candidates --limit 40
uv run --frozen --no-editable --no-dev mgar memory recover --limit 50
uv run --frozen --no-editable --no-dev mgar memory index-status
uv run --frozen --no-editable --no-dev mgar memory search --query '启动入口' --commit "$commit_sha" \
    --execution-mode fixture --mode hybrid --candidate-k 64 --top-k 5 --trace
```

在线使用带认证的 `POST /api/v3/memory-intelligence/search`、`/index/sync` 与 `/recover`。检索的 commit 取自当前任务，execution mode 取自宿主。受权操作员旧接口 `GET /api/v3/memory/search` 可在当前命名空间跨版本浏览，传入 commit 会收紧范围。当前模式、词法/向量候选数和降级原因在 trace 中。向量失败时，单条记录可词法可读而 dense 尚未就绪；观察 generation 的连续水位和失败清单。

未知外部用量用 `mgar memory jobs reconcile --job-id "$job_id"` 检查原账本和供应商回执。该命令只读取审计状态。外部结果未核清时作业保持阻塞。

## 备份、升级、切换和回滚

1. 用目标库专属的连接配置运行 `pg_dump -Fc`，备份原始 CAS 和审计目录，记录哈希。在独立的恢复目标运行 `pg_restore`，逐项核对。源数据和备份保存在私有证据目录。实例备份含授权范围内的各租户记录，按实例管理员权限保管。账号导出使用原有认证 API 获取自己有权读取的版本；工程搜索与个人账号投影各有独立命名空间。
2. 在恢复库安装相同版本的 pgvector，运行 `make migrate` 两次，检查迁移清单与校验和。运行 `mgar memory inventory --scope all-authorized --output "$manifest"` 和 `mgar memory backfill --manifest "$manifest" --dry-run`，复核合格条数、缺失 CAS、排除原因、工程与个人命名空间和知识快照维度。
3. 在指定的迁移目标执行 `mgar memory backfill --manifest "$manifest" --execute`。对每个返回的 generation 运行 `mgar memory index-verify --generation "$generation"`。以实际源 revision 为水位检查输入、文档、词法和 dense 覆盖。失败应修复后再验。
4. 以 `mgar memory index-activate --generation "$generation" --expected-active "$previous"` 原子切换；首次激活的 previous 为 `none`。验证读者、范围和撤销行为后，以 `cleanup-index --generation "$retired_generation"` 清理已排空代。知识库通过 `legacy-inventory`、`legacy-rebuild` 和清单化的 `cleanup-legacy --dry-run/--execute` 单独处理。
5. 回滚服务配置时，关闭 v2 自动接入并重启本实例。保留正式记忆、来源、候选版本与审核账本。仍启用读路径时可显式选择 BM25；重新启用向量检索前重新核对模型签名、ACL 和水位。需要数据恢复时，先在独立目标还原经校验的备份。

在完整源码包中先运行 `make setup-evaluation`。本轮隔离演练的入口为 `.local/evaluation-venv/bin/python scripts/memory_v2_migration_rehearsal.py`。脚本要求回环 PostgreSQL、可用的 `pg_dump`/`pg_restore` 和锁定本地 BGE；每次创建独立库名并输出新证据目录。当前结果与生产数据授权见 [验收记录](ACCEPTANCE.md)。
