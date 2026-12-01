# SA22 Python 修复的独立验证

Harness 在隔离环境上验证两份封存的代码树，交付与当前候选绑定的机器回执。Super-Agent 的 Engine 持有 Ticket、Run 和仓库授权，负责将业务结果和待发通知一起落库，Dispatcher 记录飞书送达回执。当前交接基线为 Super-Agent `d98c2f2f9d3974d1bab3515c5c8dc7e9d0fd6ee5`。该版本会在 Worker 自检通过后标记 `awaiting_independent_review`，业务端仍待接入此接口。

## 准备验证请求

验证主机需要 Linux、Git、Make、uv、Python 3.12 和可访问的本地 Docker。首次安装时，进入 `v3/` 后执行以下命令。仓库的构建脚本从本机读取指定基础镜像，并将构建得到的镜像 ID 写入 `.local/r03/sandbox-lock.json`。

```bash
make setup
docker pull golang:1.27.1-bookworm
make sandbox-build
```

验证控制器保存这份锁、探针和证据，Worker 只能写自己的任务工作区。两个源码目录由控制器从同一任务的基线和最后一次编辑后的工作区分别封存。CLI 是本机操作入口，目录由部署方指定。网络请求仅传业务标识和哈希，接入方从自己的授权记录解析快照及证据位置。

控制器按以下时序生成 `sa22-harness-repair-v1` 的 JSON 文件。

| 时点 | 请求字段 | 取值来源 |
| --- | --- | --- |
| 受理时 | `schema_version`、`ticket_id`、`coding_id`、`run_id`、`execution_epoch` | 版本为 `sa22-harness-repair-v1`。三个 UUID 分别取自业务 Ticket、编码绑定、业务 Run。代次取自当前领取记录。 |
| 固定版本时 | `repository`、`base_commit`、`super_agent_commit`、`harness_commit` | 仓库为 `owner/name`，后三项均为完整 40 位 Git 提交 SHA。部署方在目标仓库核对基线，并在两个干净的发布检出上分别运行 `git rev-parse HEAD`，确认实际部署的版本与提交相符。 |
| Worker 启动前 | `baseline_tree`、`existing_tests_hash`、`image_id` | 取基线 H03 快照的 `tree_hash`、原有测试指纹和镜像锁中的 `sha256:…` ID。原有测试指纹通过 `mgar_v3.domain.digest(test_hashes(baseline))` 计算，`test_hashes` 位于 `mgar_v3.harness.regression_inputs`。 |
| Worker 启动前 | `probe`、`expected_failure_id` | 验证方固定探针文件、用例清单和预期在基线触发断言失败的用例 ID。 |
| 封存补丁时 | `final_tree` | 取当前最终 H03 快照的 64 位 `tree_hash`。保留之前冻结的基线、测试和版本字段。 |

`probe` 是已有的 `PublicProbePlan`。受控样例使用 `plan_id="export-last-row"`、`case_ids=["last-row"]`、`expected_failure_id="last-row"`。将探针文件的 SHA-256 十六进制摘要写入 `probe.asset_sha256`，把该文件保存到 `<probe-root>/<asset_sha256>/probe.py`。探针按 `harness-public-probe-plan-v1` 的 `python-json-v1` 约定输出带用例 ID 的结构化结果，基线上必须观测到指定用例的断言失败。最终树上的同一探针必须全绿，原有回归使用 Python 隔离模式加载标准库 `unittest`，随后加入项目代码路径并执行 `discover -s tests -v`。[导出最后一行的冻结探针](../../examples/sa22-export/probe.py)

安装时让沙箱内的非特权用户可以读取挂载的脚本，例如在控制器拥有的探针目录执行 `install -m 0444 probe.py "$PROBE_ROOT/$PROBE_SHA256/probe.py"`。该摘要子目录需事先创建，Worker 对其没有写权限。

## 执行与复查

下面的路径示例来自验证主机。目录 `/srv/sa22/run` 下的请求、快照与证据由控制器保管，探针目录使用绝对路径。

```bash
.venv/bin/mgar harness verify-repair \
  --request /srv/sa22/run/request.json \
  --baseline /srv/sa22/run/baseline --final /srv/sa22/run/final \
  --probe-root /srv/sa22/probes --image-lock .local/r03/sandbox-lock.json \
  --evidence /srv/sa22/run/evidence
```

控制器保存 `sa22-harness-repair-result-v1` 输出中的 `request_sha256`、`status`、逐项 `checks` 和两份报告引用 `baseline_ref`、`final_ref`。业务端据此核对验收项 `sa22-independent-regression`。复查时从当前任务记录重建请求，提供原回执引用。`check-repair` 先核对执行器保存在 `<evidence>/requests/<request_sha256>/{baseline,final}/report-ref.json` 的各阶段 `artifact_hash`，再重读内容寻址存储（CAS）中的报告、命令回执和原始日志。未登记、登记损坏或引用不符的阶段返回 `missing`。

```bash
.venv/bin/mgar harness check-repair \
  --request /srv/sa22/run/request.json --evidence /srv/sa22/run/evidence \
  --baseline-ref "$BASELINE_REF" --final-ref "$FINAL_REF"
```

| 输出 | 退出码 | 业务端处理 |
| --- | --- | --- |
| `verified` | 0 | 核对当前任务归属和仓库权限后，记录已验证、待审查。 |
| `failed` | 1 | 保存未满足的检查及对应证据。 |
| `incomplete` | 2 | 保存缺失或无法核验的检查。只有 Worker 自检时，调用 `check-repair` 并省略两个引用，可查看缺项。 |
| 请求或本机配置错误 | 3 | 从标准错误读取 JSON 诊断，修正输入或配置后再验证。 |

业务端仅接受控制器持有的证据库和登记的回执引用。更新最终树、Run 或执行代次后，以新绑定复查。业务状态仍由 Engine 在当前授权下写入。

在源码目录 `v3/` 可运行 `make setup-evaluation` 和 `make verify TASK=SA22-HARNESS-REPAIR` 复跑受控用例。实群验收需在两库都接线后分别核对已验证的补丁、原话题送达回执及审查入口的仓库权限。

## 已复验的工程候选

Harness `0f97869` 的注册验收共 48 项，全部通过。首个候选通过 Worker 自检后仍丢失最后一行，独立证据缺失，判定为 `incomplete`。第二个候选在同一 Docker 镜像中复现了基线丢行，修复后通过冻结探针和原有回归，已安装的运行时 CLI 复查为 `verified`。固定 Super-Agent 版本单独计算的两份代码树哈希与回执一致。旧 H12 对照中的 12 项失败在升级前后均可复现。两库完整提交、镜像 ID、逐命令退出码、日志和旧用例清单见[工程验收记录](accept/SA22-HARNESS-REPAIR/engineering.json)。
