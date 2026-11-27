# E2-R2：Context Compaction V2 与 DeepSeek 256K 实验任务书

- 状态：**任务书已生成；尚未实施代码整改；尚未发起真实 API 请求**
- 日期：2026-11-27
- 仓库基线：\`main@6a6b19664596a1ed212ea2d51f8205dabfe5a442\`
- 历史实验基线：\`E2-R1\`，源代码冻结提交 \`d4fee2f555c5e031720302e98ba164cf1bd8db74\`
- 目标模型：DeepSeek API \`deepseek-flash\`，运行前必须通过 \`GET /models\` 再次核验模型元数据
- 本任务范围：修复 Context Compaction 的端到端质量问题，建立公平对照实验；不把离线结构完整性等同于真实模型任务成功率

---

## 0. 执行摘要

E2-R1 已证明当前 MAGR Compaction V1 能显著降低首次请求输入，但没有通过真实模型质量非劣门槛：

- 开发集：MAGR 成功率 169/270（62.59%），Full History 为 244/270（90.37%）；差值 -27.78 个百分点。
- 独立持出：MAGR 成功率 65/90（72.22%），Full History 为 83/90（92.22%）；差值 -20.00 个百分点。
- MAGR 首次输入减少约 48.9%，但累计输入只减少 11.20% / 9.35%。
- MAGR 每成功任务总 I/O Token 反而高于 Full History：开发集 34,679 vs 26,562；持出集 29,503 vs 25,181。
- 失败诊断：72 次 Cursor 被拒、20 次单条回复多 Tool Call 不兼容、12 次输出截断；此外有 114 条已提交答案存在字段不匹配。MAGR 开发集 49 条字段错误答案中，48 条的 failure_code 错误。

本任务的目标不是追求更高压缩率，而是实现：

> 在 256K 客户端上下文预算下，相比 Full History，V2 的任务成功率差异达到非劣标准，同时降低累计输入 Token、每成功任务总 Token 和费用；证据、权限及产物完整性保持 100%。

主实验比较四组：

1. A — Full History
2. B — Truncation
3. C — Extractive Summary
4. D — MAGR Compaction V2（Evidence-aware + Adaptive Budget + Runtime-managed Artifact Retrieval + Multi-Tool Protocol + Bounded Output Continuation）

E2-R1 的 MAGR V1 数据作为历史参照，不替代上述三种原始基线。可在小规模诊断子集额外复跑 V1，但不纳入主比较，除非单独预注册。

## 1. E2-R1 基线：必须原样保留的历史事实

### 1.1 真实模型结果

| 数据集 / 指标 | Full History | Truncation | Extractive Summary | MAGR V1 |
|---|---:|---:|---:|---:|
| 开发集成功率 | 244/270（90.37%） | 255/270（94.44%） | 241/270（89.26%） | 169/270（62.59%） |
| 独立持出成功率 | 83/90（92.22%） | 83/90（92.22%） | 82/90（91.11%） | 65/90（72.22%） |
| 开发集首次平均输入 Token | 19,147 | 10,360 | 5,488 | 9,789 |
| 持出首次平均输入 Token | 19,150 | 10,341 | 5,441 | 9,802 |
| 开发集累计平均输入 Token / trial | 22,037 | 15,992 | 11,234 | 19,568 |
| 持出累计平均输入 Token / trial | 21,250 | 15,911 | 11,123 | 19,262 |
| 开发集每成功任务总 I/O Token | 26,562 | 18,679 | 14,086 | 34,679 |
| 持出每成功任务总 I/O Token | 25,181 | 19,022 | 13,586 | 29,503 |
| 开发集定价成本 / 成功任务 | $0.00240 | $0.00169 | $0.00134 | $0.00306 |
| 持出定价成本 / 成功任务 | $0.00236 | $0.00173 | $0.00126 | $0.00257 |

说明：
- MAGR V1 首次输入相对 Full History 减少：开发集约 48.93%，持出约 48.87%。
- MAGR V1 累计输入节省：开发集 11.20%（95% CI 4.16%–18.14%），持出 9.35%（95% CI 0.82%–17.14%）。
- 但成功率差的 95% CI 分别为开发集 -27.78pp（-35.19 至 -20.37），持出 -20.00pp（-28.89 至 -10.00），明显未达到 -5pp 非劣界。
- 上表成本是 E2-R1 的冻结费率估算，不等于供应商发票金额；新实验必须按实际 API usage 和当期价格重新核算。

### 1.2 失败归因

| 失败类型 | E2-R1 次数 | V2 必须解决的方式 |
|---|---:|---|
| REJECTED_CURSOR | 72 | Cursor 改为 Runtime 托管，不再要求模型复制不透明游标 |
| MULTIPLE_CALLS_IN_ONE_REPLY | 20 | Runner 支持单条 Assistant 响应中的多个 Tool Call |
| FINISH_length | 12 | 接入有界、可审计的 Output Continuation |
| 已提交答案字段不匹配 | 114 条 | 增加 Evidence-aware 精确事实区和字段级独立验证 |
| MAGR 开发集 failure_code 错误 | 48/49 条字段错误答案 | 对枚举/标识符/错误码保留精确原文与来源，禁止只保留自然语言摘要 |

E2-R1 离线保护项通过（例如 Evidence/Artifact 7,440/7,440），但真实模型任务质量失败。V2 不得把“引用 ID 未丢失”当作“模型已获得并正确使用证据”。

## 2. 目标与非目标

### 2.1 目标

1. 修复 Cursor 协议脆弱性，模型不负责管理底层分页状态。
2. 修复一条回复含多个 Tool Call 时的运行器不兼容。
3. 让输出截断成为可恢复的中间状态，不执行不完整工具参数。
4. 将精确事实与 Evidence 绑定注入上下文，避免只保留 Hash/ID 而丢失语义。
5. 将上下文预算从固定比例改为受质量门约束的自适应策略。
6. 重新进行 256K DeepSeek 真实模型实验，并与原三种策略公平比较。
7. 报告 Token、任务成功率、成本、并发吞吐、P50/P95/P99 和故障计数。

### 2.2 非目标

- 不声称模型最大上下文窗口只有 256K。
- 不声称 E2-R1 的 8K/16K/32K 结果已证明 256K 表现。
- 不以离线 Fixture 结果替代真实模型任务质量。
- 不通过修改评分标准、删掉失败任务或使用开发集调参后再查看持出结果来“提高成功率”。
- 不在本任务中重写 Memory 数据模型或更换 Embedding 模型。
- 不允许 V2 通过放宽权限、跳过 Evidence 校验或盲目重试换取成功率。

## 3. DeepSeek 256K 实验配置

### 3.1 官方模型能力与 256K 的准确含义

截至任务书编写时，DeepSeek 官方模型目录列出：

- API 模型名：\`deepseek-flash\`
- 当前模型展示版本：DeepSeek-V4.1-Flash-1017
- 官方 context_window：1,048,576 Token
- 官方 max_output_tokens：393,216 Token
- 支持 Thinking、Tool Calls、Streaming
- Chat Completions 的 max_tokens 表示最大生成 Token；输入与生成 Token 总和不能超过模型 context length。

因此，本实验的“256K”定义为**客户端实验预算**，而不是 DeepSeek 服务端的最大窗口，也不是一个可以直接传给 API 的 context_window 参数：

- 总上下文预算：262,144 Token
- 输入预算上限：237,568 Token
- 输出预算上限：16,384 Token
- 预留 framing / 估算误差：8,192 Token
- 三者合计：262,144 Token

所有消息、System Prompt、工具 Schema、历史、Memory、Evidence 片段都计入输入预算。每次 API 返回后，以供应商 usage 为真实 Token 口径；本地 Tokenizer 只用于发送前预估和数据集校准。

### 3.2 API 固定配置

| 参数 | 冻结值 |
|---|---|
| Base URL | https://api.deepseek.com |
| API | Chat Completions |
| Model | deepseek-flash |
| 预期 Release | DeepSeek-V4.1-Flash-1017（启动前由 /models 再核验） |
| Thinking | enabled |
| reasoning_effort | max |
| max_tokens | 16,384 |
| stream | true |
| stream_options.include_usage | true |
| temperature | 不设置；Thinking 模式下官方说明 temperature 无效 |
| 工具调用 | 启用；每个 Tool Call 经过本地 Schema 与权限验证 |
| 最终答案 | 结构化 JSON；本地 Pydantic / JSON Schema 二次校验 |
| 模型并发 | 本实验只测本地 1/2/4/8；不得把供应商账户 2,500 并发额度当作本机能力 |

启动前必须调用 DeepSeek 的 /models 并保存响应，验证 model id、context_window、max_output_tokens 和能力字段。若返回元数据与预期不一致，停止实验，不允许静默改模型。

流式响应必须读取最后一个携带 usage 的 Chunk；usage 缺失或网络结果不确定时，记录 UNKNOWN 预占并停止该试验，不得盲目重发。

### 3.3 成本预算与闸门

按 DeepSeek 官方当前价格页的 deepseek-flash 峰值、输入缓存未命中费率 $0.30 / 1M Token、输出 $1.20 / 1M Token 进行最坏情况预估：

- 单次请求上限成本约为：237,568 × $0.30 / 1M + 16,384 × $1.20 / 1M = $0.0909312。
- 256K 试验必须在本地账本中先预占，再发送请求。
- 不得将未结算请求按零费用计入。
- 缓存命中、缓存未命中、输出 Token 分开记账；峰值标准化成本与供应商实际计费估算分开报告。
- 实际价格在每次正式运行前重新读取，不硬编码旧费率。

**第一阶段 Pilot 预算上限建议：US$10。** 任何真实 API 请求前必须由操作者明确批准该额度，并确认运行环境存在 DEEPSEEK_API_KEY。完整 40 任务正式矩阵的最坏情况预算可能达到百美元量级，必须单独审批，不自动从 Pilot 扩大。

API Key 只能从环境变量读取，变量名沿用现有 E2 Runner 的 DEEPSEEK_API_KEY。禁止写入仓库、日志、实验报告、命令行参数或聊天消息。

## 4. V2 方案设计

### 4.1 Evidence-aware Compaction：把“证据引用”升级为“证据语义 + 可验证来源”

新增一个 Evidence Manifest 概念。每条被保护的事实至少包含：

- field：字段名，例如 failure_code、incident、pending_approval。
- exact_value：从原始观察中提取的精确值，不允许模型摘要改写枚举、错误码、路径、Commit SHA、金额、时间戳。
- evidence_id：原始证据 ID。
- artifact_hash：CAS SHA-256。
- source_uri：来源。
- source_version：来源版本 / Commit。
- locator：行号或字节范围。
- verification_status：verified / unverified / stale / disputed。
- observed_at：观察时间。

规则：
1. 权限、当前任务、预算、待审批、未完成操作、Open Questions、失败记录为 pinned。
2. 关键结构化字段必须保留 exact_value + 最短充分原文片段 + Evidence 引用。
3. 原始大日志仍保存在 CAS；上下文只保留精确片段与可验证定位。
4. 对历史 Commit / stale 证据明确标记 historical / requires_reverification。
5. 不能仅凭 LLM 生成的摘要将 unverified 升级为 verified。
6. Gold Label / 独立评分答案不得进入模型输入或 Evidence Manifest 生成流程。

### 4.2 Runtime-managed Artifact Retrieval：模型不再管理原始 Cursor

为模型暴露稳定的高层读取接口，例如：

~~~json
{
  "name": "artifact_read",
  "arguments": {
    "artifact_hash": "<sha256>",
    "query": "定位与 failure_code 对应的原始诊断",
    "max_tokens": 2000
  }
}
~~~

Runtime 内部负责：
- 校验 Task / Run / Epoch / Workspace / Capability。
- 读取 CAS Artifact。
- 自动处理分页、Cursor、UTF-8 边界、页重叠和 Hash 校验。
- 根据 Query 定位相关片段，最多返回有界内容。
- 返回 Evidence ID、Artifact Hash、Locator、Source Version 和精确引用。
- 不向模型暴露可被复制错、跨 Artifact 混用的内部 Cursor。

如果保留低层 Cursor API，仅允许 Runtime 内部调用；所有读取仍须逐次校验当前授权。不得因缓存命中跳过权限复核。

### 4.3 Multi-Tool Call Protocol

一条 Assistant 响应包含多个 Tool Call 时：

1. 解析完整响应。
2. 校验每个 Tool Call 的 JSON、Schema、参数大小和调用数量。
3. 校验整批调用的权限和 Capability。
4. 整批校验通过后再执行。
5. 无依赖的只读调用可以有限并发；写操作按依赖顺序串行执行。
6. 每个调用拥有独立 Operation ID / Receipt / Usage 归属。
7. 截断或不完整的响应不允许执行其中任何部分 Tool Call。
8. 单次回复的 Tool Call 数量、单 Run 总调用数均有明确上限。

### 4.4 Bounded Output Continuation

遇到 finish_reason=length：
- 持久化完整原始响应字节、Provider Request ID、Usage、finish_reason、Artifact Hash。
- 标记 response_status=incomplete。
- 不执行不完整 JSON 或不完整 Tool Call。
- 只有 usage 已知、无 UNKNOWN 外部副作用、预算充足、Task/Run/Epoch/Tree Hash 一致时才允许 Continuation。
- Continuation 使用新的 Operation ID，并绑定 parent_operation_id、root_operation_id、source_artifact、acceptance_hash、Tree Hash 和剩余预算。
- 让模型生成新的完整、Schema-valid 输出；禁止直接拼接两个不完整 JSON 片段。
- 最多 2 次 continuation；超过上限返回 Incomplete，不无限循环。
- 已结算结果复用，不重复发起同一个已知 Operation。

### 4.5 Adaptive Context Budget

V2 不再固定把所有任务压缩到 55%。

建议策略：
- 初始目标：原始可压缩历史的 55%。
- Pinned Sections 不受压缩比例影响。
- 发生字段验证失败、证据不足、模型明确要求回读时，按 10 个百分点逐步扩容。
- 最大扩容至原始历史的 95%，仍不足时安全降级到 Full History 或明确失败。
- 不得为了节省 Token 删除权限、待审批、未完成操作、失败记录、Open Questions、精确关键事实和 Evidence 来源。
- 自适应扩容事件、触发原因、增加 Token 数必须逐次记录。

## 5. 实验对照设计

### 5.1 主实验四组

| 组别 | 策略 | 说明 |
|---|---|---|
| A | Full History | 原始完整历史；不进行压缩 |
| B | Truncation | 保留原 E2-R1 的截断策略；不偷偷增加 V2 的保护逻辑 |
| C | Extractive Summary | 保留原 E2-R1 的抽取式摘要策略；只抽取原文片段 |
| D | MAGR Compaction V2 | Evidence-aware、Runtime-managed Artifact Retrieval、Multi-Tool、Bounded Continuation、Adaptive Budget |

四组必须使用相同：
- 原始任务事实、历史事件和 Artifact。
- System Prompt、任务说明、工具集合和 JSON 输出契约。
- DeepSeek 模型、Thinking 设置、max_tokens 和预算上限。
- 权限、初始状态、独立评分器和终止条件。
- 重试预算、外部副作用策略和网络配置。

四组唯一主要自变量是历史上下文策略。V2 的自动分页、批量工具调用和 Continuation 是其实现机制；为避免工具运行器差异成为混杂变量，A/B/C/D 也必须使用同一修复后的 Runtime Tool Protocol，只允许上下文策略不同。

### 5.2 数据集

- 开发集：沿用原 E2-R1 30 个开发任务作为任务主题，但重新构造 256K 长上下文历史。
- 独立持出：10 个由独立评测者新编任务；独立评测者持有标签，不参与 V2 调参。
- 每题包含真实风格的代码片段、工具观察、长日志、重复信息、失败尝试、待审批事项、未解决问题、版本冲突和多个 CAS Artifact。
- 关键事实放置在上下文早期、中部、后部多个位置，避免只测试最近窗口。
- 对每题定义 8–12 个字段级 Gold Facts，包括精确 failure_code、incident、finding_code、constraint、pending_approval、open_question 等。
- 加入诱饵事实和历史版本冲突，但必须在 Gold Label 中明确其来源和有效版本。
- 禁止通过重复同一段噪声文本填充 256K；必须使用有语义、有来源、有位置的长上下文材料。
- Holdout 任务、标签、生成种子及 Hash 在模型运行前冻结；V2 调整只能使用开发集。

### 5.3 上下文长度

本轮主实验固定 256K 客户端预算：
- Full History 原始输入目标 220K–230K Token，硬上限 237,568。
- 输出上限 16,384。
- framing / 估算安全预留 8,192。
- 发送前按冻结 Tokenizer 估算；发送后以供应商 usage 校正。
- 任一输入超限不得自动截断后发送，应记录 CONTEXT_BUDGET_EXCEEDED。

为便于与旧实验解释，额外可做 32K 小规模回归检查，但不得将 32K 结果代替 256K 主结果。

### 5.4 样本量与运行次数

主质量矩阵：
- 30 开发任务 + 10 独立持出任务。
- 每个任务 3 次重复。
- 4 组。
- 合计 40 × 3 × 4 = 480 trials。
- 每个 Trial 最多 4 次模型请求；预算不足或 UNKNOWN 即停止。
- 每个 task_id / repeat 的四组顺序随机化，配对执行。
- 使用固定随机种子记录顺序；不依赖 API 是否支持 seed 参数。

Pilot：
- 4 个开发任务 + 2 个持出任务。
- 每题四组各运行一次，共 24 trials。
- Pilot 只用于确认 256K API、工具协议、usage 账本和 V2 基础可运行性，不得据此宣称统计显著或最终质量 PASS。
- Pilot 预算上限 US$10；若预算不足，先减少 Pilot 样本，不得提高单次请求上限或跳过账本。

并发性能矩阵（与质量矩阵分开，避免并发压力污染质量比较）：
- 并发度：1 / 2 / 4 / 8。
- 每个并发档位使用相同的冻结任务子集、四组对照、相同请求预算。
- 先执行低并发，再逐级升高；任一档位出现 429、UNKNOWN、usage 缺失或预算超限，停止升档。
- 报告实际最大 in-flight 请求数，不用配置值冒充实际并发。
- 报告请求级 P50/P95/P99、Trial 端到端 P50/P95/P99、成功吞吐 trials/min、API requests/s、429 数和失败数。
- 并发实验独立计费，不与质量实验混算。

## 6. 指标与统计方法

### 6.1 Token 与成本

每个 Trial 和每次 API Request 都必须记录：
- first_input_tokens
- cumulative_input_tokens
- cumulative_output_tokens
- reasoning_tokens（供应商有返回时）
- prompt_cache_hit_tokens / prompt_cache_miss_tokens（供应商有返回时）
- total_io_tokens = cumulative_input + cumulative_output
- tool_call_count
- artifact_read_count / artifact_read_bytes / artifact_read_tokens
- continuation_count
- retries / rejected_cursor / multi_tool_protocol_error / finish_length
- provider_request_id / model / release / usage / request_sha256
- estimated_cost / provider_tariff_estimate / invoice_amount（无发票核验时保持 null）

必须同时报告：
1. 每次 Trial 首次输入 Token。
2. 每次 Trial 累计输入 Token。
3. 每次 Trial 输出 Token。
4. 每次 Trial 总 I/O Token。
5. 每成功任务总 I/O Token（失败任务成本仍计入总成本分子）。
6. 每成功任务成本。
7. 相对 Full History 的累计输入节省率和总 I/O 节省率。

不得只报告首次输入节省率。

### 6.2 任务质量

- Trial 成功：冻结的所有必需 JSON 字段均通过独立判定。
- 字段级准确率：按 field 分别报告，尤其 failure_code、incident、finding_code、constraint、pending_approval、open_question。
- 任务成功率：所有尝试均计入分母；未提交、无效 JSON、工具协议失败和超时均算失败。
- 每组分别报告开发集和独立持出成功率。
- 报告与 Full History 的配对成功率差及 95% CI。
- 按 task_id 为 Cluster，重复次数和上下文长度作为同一簇内重复；配对 Bootstrap 5,000 次，固定种子并公开脚本。
- 预注册质量非劣界：V2 - Full History 的成功率差 95% CI 下界 ≥ -5 个百分点。
- 关键字段 failure_code 的精确匹配率目标 ≥ 99%；任何权限变异必须为 0。
- Holdout 只在策略冻结后运行一次正式评分；失败后不得回头修改策略再重算同一持出集。

### 6.3 并发和延迟

每组、每个并发档位分别报告：
- 实际并发请求数。
- 请求 QPS。
- 完成 Trial 吞吐。
- 请求 P50/P95/P99。
- Trial 端到端 P50/P95/P99。
- 首 Token 延迟（TTFT，如流式时间戳可用）。
- API 429 / 5xx / timeout。
- Token/s（如能从 usage 和时间戳可靠计算）。
- 平均输入、输出和成本 / 成功任务。

不允许用 DeepSeek 官方账户并发配额代替本机实测并发。

## 7. 验收标准

### 7.1 硬门（任何一项失败，实验不得 PASS）

- 权限变异 = 0。
- Evidence / Artifact Hash 与来源绑定正确。
- CAS 字节级恢复率 = 100%。
- 所有已执行 Tool Call 都有合法 Receipt。
- 不完整 Tool Call 执行次数 = 0。
- 未经授权的写操作 = 0。
- UNKNOWN 请求不得自动重发。
- 所有 API 请求均有 usage 或明确 UNKNOWN 账本状态。
- 独立持出标签不进入模型上下文。
- 256K 客户端预算没有超限请求。

### 7.2 质量门

- V2 相对 Full History 的任务成功率差 95% CI 下界 ≥ -5pp。
- V2 独立持出任务成功率不得低于 90%，且必须报告置信区间。
- failure_code 精确匹配率 ≥ 99%。
- Cursor 拒绝 = 0。
- Multi-Tool Protocol Error = 0。
- 不完整输出被错误执行 = 0。
- Evidence 引用与字节恢复率 = 100%。

### 7.3 效率门

- V2 累计输入 Token 节省率的 95% CI 下界 > 0。
- V2 每成功任务总 I/O Token 低于 Full History。
- V2 每成功任务成本低于 Full History。
- 并发 1/2/4/8 均需报告；不能只选择表现最好的一档。
- 如果质量门未通过，即使 Token 节省，也不得标记为发布候选。

## 8. 实施任务分解

### P0 — 冻结与可观测性

- [ ] 复制 E2-R1 的任务协议、评分器和数据结构，生成 E2-R2 独立目录。
- [ ] 冻结当前源码、依赖锁、Prompt、工具 Schema、Token Counter、任务数据和评分器 Hash。
- [ ] 新增每请求 usage 账本，支持 RESERVED / SETTLED / UNKNOWN。
- [ ] 统一记录首轮 Token、累计 Token、输出 Token、Cache Hit/Miss、费用和延迟。
- [ ] 通过 DeepSeek /models 预检模型窗口、输出上限、Thinking 和 Tool Call 能力。

### P1 — Artifact Runtime

- [ ] 新增 Runtime-managed Artifact Reader。
- [ ] Cursor 只在 Runtime 内部使用，不要求模型复制游标。
- [ ] 将 Task / Run / Epoch / Artifact Hash / Workspace / Capability 绑定到读取请求。
- [ ] 实现有界查询、自动分页、UTF-8 边界校验、页 Hash 校验和来源定位。
- [ ] 对权限变化、Artifact 不匹配、版本变化返回明确错误。

### P2 — Multi-Tool Protocol

- [ ] 支持单条模型响应多个 Tool Call。
- [ ] 整批 Schema 校验后再执行。
- [ ] 只读独立调用可有限并发；写操作串行、幂等。
- [ ] 为每个 Tool Call 记录独立 Receipt。
- [ ] 不完整响应中的所有 Tool Call 均不得执行。

### P3 — Evidence-aware V2 Compactor

- [ ] 新增 Evidence Manifest。
- [ ] 关键字段精确值与来源片段绑定。
- [ ] 精确保留错误码、枚举、Commit、路径、时间、金额和审批标识。
- [ ] 历史版本和 Stale 事实显式标记。
- [ ] 重复内容去重时保留全部 Evidence 来源关系。
- [ ] 增加字段级 Invariant 和独立 Evidence Verifier。

### P4 — Adaptive Budget + Output Continuation

- [ ] 初始压缩目标 55%，质量风险触发后按 10pp 扩容，最大 95%。
- [ ] 固定信息永不被压缩移除。
- [ ] 接入 Bounded Output Continuation。
- [ ] 只允许 usage 已知、没有 UNKNOWN 副作用、Tree Hash 和 Epoch 一致的续写。
- [ ] 最多 2 次 Continuation，超限返回 Incomplete。
- [ ] 结束时进行独立 JSON Schema 与 Evidence 对照判定。

### P5 — 离线验收与真实模型 Pilot

- [ ] 先完成四组离线构建、预算和完整性检查。
- [ ] 所有硬门通过后才申请 Pilot。
- [ ] Pilot 运行 24 trials，预算不超过 US$10。
- [ ] 复核每个请求的供应商 usage、成本、输出完整性和模型版本。
- [ ] Pilot 失败时停止，不自动扩大到正式矩阵。

### P6 — 正式质量与并发实验

- [ ] 40 任务 × 3 重复 × 4 组，共 480 trials。
- [ ] 独立持出冻结后一次性执行。
- [ ] 并发 1/2/4/8 独立执行。
- [ ] 生成原始 JSONL、逐请求账本、失败归因、Bootstrap CI 和最终报告。
- [ ] 所有数据、代码、配置、模型版本、Prompt 和数据集均计算 SHA-256。

## 9. 停止条件与风险控制

任何一项出现立即停止当前阶段：
- DeepSeek /models 返回的模型或窗口与冻结配置不符。
- API Key 缺失；禁止在代码中写死或向聊天发送 Key。
- 预算预占超过批准额度。
- usage 缺失、请求结果 UNKNOWN 或本地账本与供应商回执不一致。
- 429 / 5xx / timeout 连续发生，或服务端返回的实际用量超过预估。
- 256K 预算超限。
- Holdout 数据、标签或评分器 Hash 发生变化。
- 权限、Evidence、Artifact、Receipt 任一硬门失败。

风险：
1. DeepSeek 模型别名可能升级；每轮必须保存 /models 返回和响应中的 model 字段。
2. 本地 Tokenizer 估计与供应商 usage 可能有差异；供应商 usage 是最终计量依据。
3. 大输入可能触发较高延迟或服务端限流；并发必须逐档升高。
4. 256K 是客户端预算，不是 DeepSeek 服务端窗口上限。
5. 真实模型输出具有随机性；必须重复并使用配对统计。
6. 缓存价格随时间段变化；标准化峰值成本与实际计费估算分开报告。
7. 不允许通过在开发集反复调参后再使用同一 Holdout 宣称独立泛化。

## 10. 交付物

- [ ] 本任务书。
- [ ] E2-R2 protocol.json。
- [ ] E2-R2 manifest.json（含源文件、配置、Prompt、数据集和模型元数据 Hash）。
- [ ] 冻结的 256K 开发集和独立持出集。
- [ ] 离线四组上下文构建结果。
- [ ] 真实 API 原始请求与响应账本（脱敏）。
- [ ] 每请求 usage、成本、延迟和并发记录。
- [ ] 字段级失败归因。
- [ ] Bootstrap 统计报告。
- [ ] 最终 E2-R2 评测报告及独立复核报告。

## 11. 当前执行状态与待批准项

截至本文件生成时：
- 已核验 E2-R1 历史报告和指标。
- 已核验当前 MAGR-Harness main HEAD。
- 已核验 DeepSeek 官方文档：deepseek-flash 当前目录为 1M context / 384K max output；本实验按客户端 256K 预算运行。
- **尚未修改 Harness 源码。**
- **尚未创建 256K 冻结数据集。**
- **尚未读取或验证本地 DEEPSEEK_API_KEY。**
- **尚未发起任何真实 DeepSeek API 请求。**
- **尚未产生实验 Token、成功率、并发或延迟结果。**

开始真实 API Pilot 前，需要操作者在 Work / 本地运行环境中配置 DEEPSEEK_API_KEY，并明确批准最高 US$10 的 Pilot 费用上限。完整正式矩阵及并发测试需另行批准费用上限；按每次请求都达到输入/输出上限、峰值且无缓存命中计算，成本上界可能超过 US$100，必须以运行前的实际预估重新审批。

## 12. 参考资料

- E2-R1 协议：../capability-eval-v1/phase2/e2/protocol.md
- E2-R1 报告：../capability-eval-v1/phase2/e2/report.md
- E2-R1 失败记录：../capability-eval-v1/phase2/e2/failures.md
- E2-R1 机器指标：../capability-eval-v1/phase2/e2/metrics.json
- E2-R1 工具诊断：../capability-eval-v1/phase2/e2/tool-diagnostics.json
- DeepSeek Models & Pricing：https://api-docs.deepseek.com/quick_start/pricing/
- DeepSeek Chat Completions：https://api-docs.deepseek.com/api/create-chat-completion/
- DeepSeek Models API：https://api-docs.deepseek.com/api/list-models/
- DeepSeek Rate Limit & Isolation：https://api-docs.deepseek.com/quick_start/rate_limit/
