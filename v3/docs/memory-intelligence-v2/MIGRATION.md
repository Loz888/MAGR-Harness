# 索引构建、切换与恢复

## 隔离演练

从 `v3/` 目录执行。测试连接、Redis 和 CAS 使用任务专用实例的本地配置。脚本用当前配置验证 PostgreSQL 位于 loopback，为每次运行新建两个随机名称的数据库。运行前准备好同版本 PostgreSQL 客户端工具、锁定的 Python 3.12 环境以及 BGE 权重。

```bash
make rag-models
uv run --frozen python scripts/memory_v2_migration_rehearsal.py
```

脚本先应用截至 0063 的迁移并生成小型旧语料。原库包含 active Working、缺少晋升收据的 active Procedural、带 CAS 正文的 Semantic，以及具备原始保护触发器的两个 ready 知识快照。随后执行 `pg_dump`、CAS 复制、`pg_restore`，并核对源记录、CAS 哈希与两种旧向量的维数。在恢复的副本上升级 schema，调用实际 `mgar memory` 命令验证真实 BGE、预览、切换、读者保护、清理及重放。每次运行打印独立的 `evidence/.local/mi2-migration-*/` 路径。该路径保存数据库备份、CAS 副本、命令退出码、两侧清单及 `rehearsal.json`。脚本最后回收本次创建的两库。

## 指定实例的操作顺序

本轮未指定实际数据实例。以下命令供取得目标实例范围后执行。先核对部署使用的数据库、CAS、项目、仓库与 actor；PostgreSQL 连接信息由部署的安全配置提供。schema 迁移作用于整个目标 Harness 数据库。工程索引的管理范围来自数据库内的命名空间和配置中的项目及允许 actor，个人索引范围来自本实例的 tenant 与账户。知识快照重建与清理每次绑定一个 project/repository/actor。

1. 在一致备份窗口暂停目标写入。使用目标实例的受保护 PostgreSQL service 配置运行 `pg_dump -Fc`，同时备份原 CAS 目录。先在空副本 `pg_restore --single-transaction --exit-on-error`，核对源记录和 CAS 字节哈希。将目标数据的清单、备份和恢复回执存放到私有 evidence 目录。保留相同时间点的原数据库和 CAS 成对恢复。
2. 对通过恢复检查的副本和后续明确授权的目标库运行 `make migrate`。迁移 0066 退役历史 Working；原有 detail、业务收据及 CAS 保留。0073 将缺少 v2 资格的历史 Procedural 标为 stale，记录原因 PENDING_V2_VALIDATION，保留原文。服务读取 BGE 权重采用显式准备与本地哈希验证。
3. 从目标实例执行下列管理命令。现有部署可使用自己的运行环境替代示例的 `uv run --frozen`。每次切换使用新的、权限为 0700 的目录。输出包含作用域信息和验证用的来源标识。

```bash
set -euo pipefail
umask 077
mkdir -p evidence/.local
mi2_evidence=$(mktemp -d -p evidence/.local mi2-cutover-XXXXXXXX)
mgar_memory() { uv run --frozen mgar memory "$@"; }

mgar_memory model-doctor --output "$mi2_evidence/model.json"
mgar_memory inventory --scope all-authorized --output "$mi2_evidence/inventory.json"
mgar_memory backfill --manifest "$mi2_evidence/inventory.json" --dry-run --output "$mi2_evidence/dry-run.json"
mgar_memory index-build --manifest "$mi2_evidence/inventory.json" --output "$mi2_evidence/built.json"
```

`index-build` 对每个输入范围返回 `generation_id` 与切换前的 `previous_generation`。可用 `jq -c '.generations[]' "$mi2_evidence/built.json"` 逐项查看。对每个 generation 先运行 `index-verify --generation "$generation"` 并保存清单。工程检索可在**相同部署作用域**预览构建代，例如：

```bash
mgar_memory search --query "$check_query" --generation "$generation" --evaluation-only --top-k 20 --output "$mi2_evidence/preview-$generation.json"
```

4. 对照本代的模型签名、完整覆盖、来源修订和独立质量验收。确认达到当前实例的切换条件，按同一清单的原指针激活。首次切换的 `previous` 取 `none`。

```bash
mgar_memory index-activate --generation "$generation" --expected-active "$previous" --output "$mi2_evidence/active-$generation.json"
mgar_memory index-status --output "$mi2_evidence/status.json"
```

`index-status` 查看当前部署的工程作用域。普通检索的 trace 返回活动代、源水位、连续索引水位和积压数。需要读到指定修订时用 `index-wait --through-revision "$revision" --timeout-seconds 30`，或在搜索时传 `--wait-through-revision`。个人查询沿用账户认证和原项目规则，非空查询的响应头包含 `X-MAGR-Memory-Generation-Id`、`X-MAGR-Memory-Indexed-Revision` 和 `X-MAGR-Memory-Freshness`。

5. 对先前的 Memory v2 检索代运行 `cleanup-index --generation "$previous"`。只对真实存在的 retiring generation 执行此步。查询事务在读取期间持有 generation 的共享行锁，切换与清理取得排他锁后继续。操作员可在数据库侧为维护命令设置有界 `lock_timeout`，等待超时后对相同清单重试。
6. 知识库沿用独立的快照指针。按指定部署作用域执行下列命令，盘点结果中的 `replacement_id` 在重建前表示当时的活动快照。若当时存在活动旧快照，使用其真实 ID 重建，再从新清单执行 dry-run。新旧维数、源 chunk ID、源哈希与当前可见范围可由这两份清单核对。

```bash
mgar_memory legacy-inventory --output "$mi2_evidence/kb-before.json"
mgar_memory legacy-rebuild --snapshot-id "$old_active_snapshot" --output "$mi2_evidence/kb-rebuilt.json"
mgar_memory legacy-inventory --output "$mi2_evidence/kb-cleanup.json"
mgar_memory cleanup-legacy --manifest "$mi2_evidence/kb-cleanup.json" --dry-run --output "$mi2_evidence/kb-dry.json"
mgar_memory cleanup-legacy --manifest "$mi2_evidence/kb-cleanup.json" --execute --output "$mi2_evidence/kb-cleaned.json"
mgar_memory legacy-inventory --output "$mi2_evidence/kb-after.json"
```

## 分块配置

新建 generation 使用单独的配置哈希。首版 400 字符段落规则在旧 BGE generation 的读取和增量写入中保持冻结；相同模型签名与显式支持的配置哈希同时匹配才能读取。当前版本为新 generation 将纯空白段并入相邻正文，实际锁定 tokenizer 报 PASSAGE_TOO_LONG 时再无损二分。两类过去未能编码的输入可按上述顺序新建、核验并切换 generation。搜索追踪中的 `index_config_hash` 和清单中的 `config_hash` 标明存量数据采用的规则。

## 中断与恢复

- 索引构建以 generation 和未完成的输入行持久化进度。CAS 校验失败时，按原始哈希从对应备份恢复字节，再使用同一输入清单执行 `index-build`。正常服务消费者也会继续处理已建 generation 的积压。连续水位停在首个未完成变更之前，错误码与构建积压可从 `index-status` 读取。
- `MEMORY_ACTIVATION_CONFLICT` 表示源修订或活动指针已经变化。重新核对实际指针，等待追平，再验证同一候选。已完成的切换和清理均可按原 generation 重放。
- `SNAPSHOT_PINNED` 表示仍有未结束 Run 引用旧知识快照，`SNAPSHOT_READERS_ACTIVE` 表示仍有在途读者。相应引用完成后，对同一份清理清单重试。`LEGACY_CACHE_PENDING` 表示数据库退役已经提交，重放该清单可继续删除与旧 trace 对应的缓存键。
- 若须从备份恢复服务，在另一空库恢复成套数据库与 CAS，核实校验和、迁移记录、模型锁、水位与查询，再将服务配置切到验证过的实例。切换期间检索会返回具体不可用原因，允许 BM25 降级时 trace 带有 `degraded_reason`。
