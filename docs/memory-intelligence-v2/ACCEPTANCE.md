# Memory Intelligence v2 验收

当前执行依据为[完整任务书](IMPLEMENTATION_TASKBOOK.md)。分支为 `experiment/memory-intelligence-v2`。本文件按可验证的结果更新。

| 验收范围 | 当前状态 | 证据 |
|---|---|---|
| 工程整门 | NOT_RUN（正式矩阵进行中） | 已按原工具链运行 lint 和 typecheck，366 个源码文件通过 mypy；隔离服务、Owner、撤销、租约与连续索引的专项结果见进度。注册门与全仓回归单独结算。 |
| 本地 BGE 与 reranker | NOT_RUN（整门） | 锁定的 ONNX 模型已实际装载，模型文件及向量维度在隔离环境核验。质量和规模另报。 |
| G3 真实生成模型 | NOT_RUN | 用户本轮明确不调用真实大模型。供应商请求 0、实际收费 0；供应商 Token 无观测。 |
| G4 四臂检索、规模、四策略任务 | NOT_RUN（正式结果进行中） | 实际 BGE/交叉编码器与受控生成任务对照分开报告。真实生成模型条件下的任务效果为 NOT_RUN。 |
| 隔离源库迁移 | PASS | efc6658 下从旧迁移 0063 恢复后前向安装 0064–0080；备份/恢复、两代构建、原子切换、读者排空和 300/384 维知识向量清理实测。真实证据在 `evidence/.local/mi2-migration-20261208T054922Z-f2096c/rehearsal.json`。 |
| G5 实际业务数据迁移 | BLOCKED | 未指定有权操作的实际目标库、项目及数据范围。本轮隔离演练不改变真实库。 |

## 真实入口支持清单

| 入口 | 实际接线 |
|---|---|
| Repository Analysis | 从验证回执生成来源；任务/续办检索；ContextBuilder 传正文、来源版本和证据；可预绑定文档配方及精确核验。 |
| Harness CodingLoop | 原任务范围内的有界正文注入、实际派发哈希、声明采用与成功条件核验。事务内再次核对来源；准备后被撤销的记忆可从实际请求移除。 |
| General Agent | 项目自有且有可验证终态的任务可以产生来源。交由原 Coding 执行器的项目任务核对 graph claim；个人/成员任务保留原命名空间。其他通用执行器未登记配方动作验证器。 |
| Memory Writer、Retriever、ContextBuilder | 写入通过 Host 的候选、风险和生命周期合同；检索支持四种模式和每次请求的模式 trace；两条真实模型适配路径接入实际请求。 |
| 个人记忆与知识库 | 保留独立身份/API。知识快照的旧向量迁移单独盘点并用原始正文重建。 |

发布、证据、源码 SHA 与局限见[进度记录](PROGRESS.md)。部署和离线恢复方式见[运行手册](OPERATIONS.md)。
