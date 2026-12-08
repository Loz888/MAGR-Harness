# 全仓历史回归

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
