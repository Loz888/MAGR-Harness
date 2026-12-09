# 全仓历史回归

## 当前冻结提交 9dc46b9

2026-12-09 UTC 04:29:16 至 05:28:46，使用 Python 3.12 和任务专用 PostgreSQL/pgvector、Redis、Docker，完整执行 3,277 个不同节点。独占组 19/19，两个分片 1,648/1,648 和 1,610/1,610。零失败、错误或跳过，源树 711 个文件逐项匹配。本次使用新的隔离检出，归档的 241 个独立评测输入校验对应哈希。当前结果与此前受同宿主负载影响的失败记录分别保存。[终态 JUnit 和哈希](evidence/full-regression-9dc46b9.json) · [固定用例选择](evidence/regression-selection-47b64b8.json)

## 先前测试树 618898b

2026-12-09 02:05 至 03:11 UTC，产品 `1af6fb5` 的测试树 `618898b` 在隔离 PostgreSQL/pgvector、Redis 和 Docker 环境完成全仓回归。3,277 个不同节点全部通过，失败、错误和跳过均为零。三个 JUnit 分别覆盖预先选定的 19、1,648、1,610 个节点，集合互不重叠。运行前后 711 个文件的 SHA-256 均与该 Git 提交的对应对象相符。运行期间本任务的压测和四策略实验均已结束或尚未开始。[当前 JUnit 汇总、源树及原件哈希](evidence/full-regression-618898b.json) · [逐分片固定选择](evidence/regression-selection-47b64b8.json)

## 此前冻结测试树 85e424c 的独立全仓结果

完整测试版本 `85e424c14bed91be1610c87997bc47ea43835f2f` 于其他实验全部结束后独立运行。工程产品、数据库迁移与依赖锁和 `47b64b8ee9385a8663659aba4446f8078dacaabb` 相同。先在原时限内重跑 Go 沙箱、澄清恢复和进程回收三项，3/3 通过。随后完整执行 3,277 个不同的 node ID，3,277 通过，零失败、零错误、零跳过。

| 分片 | 通过 / 应执行 |
|---|---:|
| `isolated.xml` | 19/19 |
| `shard-1.xml` | 1,648/1,648 |
| `shard-2.xml` | 1,610/1,610 |

每项 JUnit 与预先声明的选择逐一匹配。每个分片使用独立库、任务临时目录与 Redis 逻辑库。Python 3.12.16 在隔离 PostgreSQL/pgvector、Redis 和真实 Docker 上执行。711 个运行源码、配置、测试和迁移文件在运行前后与 Git 对象一致。完整原件在 `evidence/.local/full-regression/20261208T124033Z-quiet-complete-85e424c/`。[脱敏完整结算](evidence/full-regression-quiet-85e424c.json) · [固定选择](evidence/regression-selection-47b64b8.json)

## 旧候选 fe18d55 的低负载全仓复验

同一固定候选 `fe18d55b79d2976c3cd633267e87d3137c01a861` 的最后一次完整结果为 **FAIL，3,274 / 3,275 通过**，1 失败、0 设置错误、0 跳过。此前的源码、用例、锁文件和资源限制保持一致。08:24:54–09:42:04 UTC，耗时约 77 分 10 秒。20 核宿主的 1 分钟负载采样中位数为 4.67，范围 1.88–6.53。

上次失败的四项在本轮独占阶段全部通过。每个 node ID 只计算一次，分片内复核结果如下。原始清单、JUnit、周期负载及未变的源码哈希位于 `evidence/.local/full-regression/20261208T082454Z-bounded-lowload-fe18d55/`。

| 运行段 | 执行 | 通过 | 失败 |
|---|---:|---:|---:|
| 独占段 `isolated.xml` | 19 | 19 | 0 |
| 普通分片 `shard-1.xml` | 1,704 | 1,703 | 1 |
| 普通分片 `shard-2.xml` | 1,552 | 1,552 | 0 |

唯一失败来自 `tests/test_h12_r08_native_baseline.py::test_real_go_passing_error_named_tests_are_not_infrastructure_failures`。此测试要求对名含 Error 的真实通过用例生成行为回执。原行为阶段的 Go 编译器输出 `compile: signal: killed`，进程退出 1。同一测试中的目标阶段退出 0。该验证器的默认容器内存额度为 256 MiB。回执的 cgroup 内存峰值和硬限额均为 268,435,456 字节，`memory.oom_kill` 增量为 1，Docker 记录 `oom_killed=true`。内核在该回执执行窗口内的同一容器 cgroup 记录杀死 `compile` 进程。原始 CAS 输出和两份回执在 `evidence/.local/full-regression/lowload-go-native-diagnostics/`。相同候选的上一次完整运行中，该节点已通过，用时 23.125 秒。

该节点随后在同机独占数据库及缓存中对照。原公开基线 `6a6b196` 通过，JUnit 耗时 22.617 秒。候选 `fe18d55` 也通过，耗时 22.709 秒。原件分别在 `20261208T094217Z-public-6a6b196-bounded-controls/` 和 `20261208T094248Z-matched-fe18d55-bounded-controls/`，均位于 `evidence/.local/full-regression/`。两次结果对应原节点的额外诊断，保留本次完整运行的失败判定。对应的内核事件与回执匹配记录见 `evidence/.local/go-heap-validation-01/root-cause.json`。

在已配置私有 H12 镜像锁及独立 PostgreSQL/Redis 的评测树内，可单独运行这个节点。

```bash
cd v3
.local/evaluation-venv/bin/python -m pytest -q --basetemp "$(mktemp -d /tmp/magr-go-native-XXXXXX)" tests/test_h12_r08_native_baseline.py::test_real_go_passing_error_named_tests_are_not_infrastructure_failures
```

## 固定候选首次完整运行

`fe18d55b79d2976c3cd633267e87d3137c01a861` 的整仓运行结果是 **FAIL**。07:08:57–08:20:07 UTC 共 71 分 10 秒，3,275 个唯一 pytest node ID 中 3,271 通过、4 失败、0 设置错误、0 跳过。两个普通分片和一个独占集合互不重叠。独占集合包括 Go 冷编译、服务退出和交互式 CLI 的紧时限检查。711 个源码、配置、迁移和测试文件在执行前后的 SHA-256 均一致。原件位于 `evidence/.local/full-regression/20261208T070857Z-final-fe18d55/`。

| JUnit 原件 | 执行 | 通过 | 失败 | 限定条件 |
|---|---:|---:|---:|---|
| `isolated.xml` | 18 | 15 | 3 | 单个 pytest 进程。宿主 20 个 CPU，1 分钟平均负载的采样中位数为 11.11。 |
| `shard-1.xml` | 1,509 | 1,508 | 1 | 普通分片同时运行，负载采样中位数为 4.82。 |
| `shard-2.xml` | 1,748 | 1,748 | 0 | 与第一分片使用不同的测试库与 Redis 逻辑库。 |

## 同机公共基线对照

对正式失败的 4 个节点采用相同的 pytest 选择器、Python 锁、镜像摘要、私有夹具和原始断言，在同一宿主串行对照。每次新建独占 PostgreSQL 和 Redis，保留独立的测试库、沙箱工作区和日志。宿主 1 分钟负载中位数在公共基线为 2.88，在候选为 2.74。表中耗时计入 pytest 设置与销毁。

| 用例 | 正式候选原始现象 | 公共基线 `6a6b196` | 同窗口候选 `fe18d55` |
|---|---|---:|---:|
| `test_real_go_feature_distinguishes_declared_api_absence_from_environment_failure[missing]` | 原行为真实通过。目标编译器收到 SIGKILL 后退出 1，未产生所需的具体缺失 API 诊断。 | PASS，23.711 s | PASS，21.428 s |
| `test_pg_known_lifecycle_cleanup_survives_restart_without_duplicate_start` | 正常退出证据未在 1 秒观察窗口成立，修复额度耗尽。 | PASS，35.240 s | PASS，37.113 s |
| `test_pg_ready_and_cleanup_are_independent_final_tree_requirements[False]` | 服务 Ready，生命周期门拒绝将未及时验证的退出计为 graceful。 | PASS，25.561 s | PASS，26.175 s |
| `test_lease_expiry_stops_a_running_command` | 2 秒绝对租约在命令启动前到期，执行控制器拒绝启动，测试未进入运行中撤销阶段。 | PASS，4.002 s | PASS，4.227 s |

四个节点在两个版本的相同低负载条件下均通过。执行时限、进程回收断言和缺失 API 的识别条件均保持原值。由同一固定候选的两份真实执行记录逐项对照，3,275 个节点各有通过记录。完整运行仍保留原来的 4 个失败。

JUnit、负载采样和节点哈希的本地目录从 `evidence/.local/full-regression/` 起算。

- `20261208T082023Z-public-6a6b196-replay/` 与 `20261208T082202Z-matched-fe18d55-replay/` 记录两个版本的独立对照。
- `baseline-comparison-nodes.json` 记录所选节点及测试源哈希。两个版本的 9 个相关文件哈希一致，覆盖 uv.lock、R03 Dockerfile、命令授权、进程控制和原始用例，见 `timed-module-signatures.json`。
- `final-go-declaration-diagnostics/` 留存未改写的行为、目标回执及两份原始编译日志。
- `20261208T082346Z-measured-cleanup-probe/` 与 `lifecycle-control-timing.jsonl` 记录隔离诊断。原测试输入、Docker 控制器和一秒截止时间保持原值。发送 SIGTERM 用时 384.3 ms，首次看到原进程以 0 退出、端口可复用时累计 784.8 ms。随后的再次确认和容器清理另行完成。

## 重放固定候选的全仓选择

`47b64b8` 的[选择清单](evidence/regression-selection-47b64b8.json)列出了独占节点和两个普通分片的模块顺序。三份 pytest 参数文件可由这份清单生成。在使用同一 Python 锁、已还原历史评测输入的 `v3/` 目录执行以下命令。使用独立冻结工作树时，把下方 selection 指向交付分支的清单。输出目录由 mktemp 分配。文件中的 `--deselect` 排除了已在独占段执行的节点。

```sh
lists=$(mktemp -d -t mi2-regression-XXXXXXXX)
selection=../docs/memory-intelligence-v2/evidence/regression-selection-47b64b8.json
.local/evaluation-venv/bin/python - "$lists" "$selection" <<'PYTHON'
import hashlib
import json
from pathlib import Path
import subprocess
import sys

manifest = json.loads(Path(sys.argv[2]).read_bytes())
output = Path(sys.argv[1])
listing = subprocess.check_output(
    [sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", "tests"], text=True
)
nodes = [n for n in listing.splitlines() if n.startswith("tests/") and "::" in n]
assert len(nodes) == len(set(nodes)) == manifest["unique_collected"]
assert hashlib.sha256(("\n".join(sorted(nodes)) + "\n").encode()).hexdigest() == manifest["sorted_collection_sha256"]
isolated = manifest["isolated"]
(output / "isolated").write_text("\n".join(isolated) + "\n")
for number, modules in enumerate(manifest["modules_per_bulk_shard"], 1):
    deselect = ["--deselect=" + n for n in isolated if n.split("::", 1)[0] in modules]
    (output / f"shard-{number}").write_text("\n".join([*modules, *deselect]) + "\n")
PYTHON
```

在本次测试独占的 PG/Redis 上先用 `python -m pytest @"$lists/isolated" --junitxml="$lists/isolated.xml"`。结束后再运行两个普通分片，将参数文件和 JUnit 名称分别改为 `shard-1` 与 `shard-2`。使用锁定环境的 Python，在两个分片进程分别设置本实例独占的 Redis 逻辑库。每个 pytest 会话会按现有 fixture 新建独立的随机 PostgreSQL 测试库。合计时以三个 JUnit 的唯一节点和选择清单交叉核对。对保留带有 collected.log、manifest.json、targets.json、summary.json 与三个 JUnit 的原始目录，可运行以下审计。它逐个比对分片中的节点身份，并校验返回码与执行前后的源码状态。

```sh
python ../docs/memory-intelligence-v2/evidence/audit_regression.py "$full_run_directory" --selection "$selection"
```

## 执行范围

全仓首轮冻结于 `efc665884cf6ec56370fa48adaee714050513346`。隔离评测树用 Python 3.12 和项目的 `uv.lock`，通过 `pytest --collect-only -q -o addopts= tests` 收集 3,268 个唯一 node ID。按文件分给三个进程，各执行 1,090、1,089、1,089 项。正式首轮原件保存在本地 `evidence/.local/full-regression/20261208T055034Z-candidate-efc6658/`。此前的诊断运行及后续定向复跑单独保存。

PostgreSQL 使用 `pgvector/pgvector:0.8.1-pg16-bookworm`，Redis 使用 `redis:7.4.7-bookworm`。首轮独占这两个容器，仅绑定本地随机端口，三个进程各用独立的测试库和 Redis 逻辑库。沙箱测试真实启动 Docker。模型调用使用历史测试指定的本地 fixture，禁止真实生成模型调用和外部写入。专项中标明的真实检索编码独立计量。

## 首轮结算

| 证据 | 唯一用例 | 通过 | 失败 | 设置错误 | 跳过 |
|---|---:|---:|---:|---:|---:|
| `efc6658` 三个正式分片 | 3,268 | 3,165 | 101 | 2 | 0 |
| 同一批 node ID 的逐项定向复验汇总 | 3,268 | 3,254 | 14 | 0 | 0 |

首轮从 05:50 UTC 开始，到 07:08 UTC 收齐三个 JUnit。第二行将后续真实依赖及修复后同名用例的结果归回原行，涵盖多个源码版本。剩余 14 项包括 9 个冷 Go 沙箱或依赖其回执的测试、2 个 1 秒生命周期退出检查、2 个 30 秒产品 CLI 或后台工作器检查、1 个 30 秒澄清与恢复检查。明细和逐项证据映射在 `evidence/.local/full-regression/reconciled.json`。上述首轮和定向复验均未取得全仓通过。

## 归档评测输入

早期评测的开发任务、评分材料、修复快照、工具镜像及历史回执分开交付。正式评测树启动时已放入已封存的 H00/H12 开发和持出目录。随后根据原失败定位并恢复 v34/v35、协调器、R6 和其余 H12 依赖。恢复的位置均在私有评测树或专用沙箱镜像。校验包括历史清单绑定的 SHA-256、Git commit 和工具版本。开发基准中的负例保留原样，Mocha 的原始依赖通过离线 npm 安装。旧结果文件仅作为历史回归的输入。

私有目录 `evidence/.local/full-regression/` 内存有 `evaluator-input-hashes.txt`、离线镜像重建脚本、首次失败、后续日志及 JUnit。该目录包含评分材料，不能用于运行服务或发布。复验全仓时需使用历史评测包及所需的离线沙箱缓存。在已配置隔离 PostgreSQL/Redis 的私有评测树中可运行以下命令。

```bash
cd v3
uv sync --offline --frozen --python 3.12 --group dev
uv run --offline --frozen --group dev pytest --basetemp "$(mktemp -d /tmp/magr-pytest-XXXXXX)" --junitxml=/tmp/magr-full-regression.xml tests
```

## 已定位的行为变化

- 商品流程的 fixture MCP commit 接口曾把整个仓库快照带进响应，达到 294,277 字节并触发 262,144 字节响应上限。`5a6072d` 恢复 commit 元数据投影，保留文件列表和父提交。四条商品路径和一项元数据测试均通过。原始记录见 `full-regression/commerce-cause-01.log` 和 `full-regression/mcp-fix-01.xml`。
- 普通远端 Runner 可在没有原始 base commit 的情况下正常完成。旧代码在结算时取不存在的键。`dcd6ebe` 仅在项目、完整 commit 和目标均受绑定时发出 Coding 来源，继续结算没有绑定的旧任务。
- `1aedea3` 的修复和发布测试先用兼容接口建立有来源的历史，再显式启用智能回忆，验证当时授权的 commit 可读、不同 commit 不可读，并保留撤销和原始证据链检查。原件在 `full-regression/m01-enabled-03.xml`。
- `8807489` 在 V3 文档导航恢复 V3.5 产品说明原链接，原样保留历史演示和交付档案。见 `full-regression/d01-documentation-02.xml`。
- `fe18d55` 允许缺失配置的测试在 shell 中已经没有相应变量时开始。真实 PostgreSQL 密码错误、镜像锁缺失、HTTP 拒绝和配置字段清单仍逐项断言。见 `full-regression/h18-doctor-03.xml`。

## 整套候选复验的条件

第二轮选用 `fe18d55b79d2976c3cd633267e87d3137c01a861` 固定检出，产品代码与 `e73797b` 相同。与首轮相比新增 7 个 pytest node ID，保留原有 3,268 个。归档的 241 个私有文件有逐文件哈希和权限清单，两台评测数据库在各自的容器中创建。每个用例分配一次，原本敏感的 Go 冷编译、HTTP 服务退出和交互式 CLI 超时单独串行执行。未执行的测试不能从这份配置得出通过结论。

首轮期间同时运行了百万文档的最高 50 并发测量。旧 Go 沙箱每次从空的临时构建缓存开始，预算为一个 CPU 和 30 秒。实测同一固定镜像出现 31.708 秒的 Timeout / 137，也有原限额下 29.74 秒的成功运行。H12 的 1 秒退出检查曾观测到进程退出、端口释放且容器删除，但未取得预算内的正常退出证明。原件在 `full-regression/cold-go-diagnosis.jsonl`、`full-regression/r03-default-cold-02.xml` 和 `full-regression/lifecycle-details.json`。冷编译与私有目录权限分别诊断，三个全仓进程的 umask 均为 0022。

## 修复 Go 和服务退出后的完整复验

固定候选 `47b64b8ee9385a8663659aba4446f8078dacaabb` 的三个分片分别为 19/19、1,648/1,648、1,609/1,610。全仓 3,276/3,277，零 error、零 skip。独立重算每个 node ID，711 个源码、测试、配置和迁移文件逐一匹配 Git。原 Go OOM 和服务退出两项均通过。[完整 JUnit 对账](evidence/full-regression-47b64b8.json)

唯一失败发生在 H12 源准备的进程组超时测试。子进程在“存在”和“读状态”之间被内核回收。修复只读一次 procfs，要求它已消失或为 Z 状态，同时检查无关进程继续存活。原模块 11/11 通过。新候选 `85e424c` 的收集与三个分片选择均与上一轮逐字节一致，原失败仍计入上述完整运行。[原故障和定向回执](evidence/reaped-child-regression.json)

`85e424c14bed91be1610c87997bc47ea43835f2f` 首轮的两个普通分片为 1,648/1,648 与 1,610/1,610，进程组状态用例在整套测试中通过。独占测试进程内的 19 个用例串行执行，与同机其他实验有部分重叠。该段 17/19。总计 3,275/3,277，零 error、零 skip。两次真实限时失败及其本次 JUnit 完整保留。[整套按节点核对](evidence/full-regression-85e424c.json) · [限时回执](evidence/concurrent-limit-checks-85e424c.json)
