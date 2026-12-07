# 实施与验收进度

任务的公开基线是 6a6b196，开发在独立 worktree 完成。代码候选是 ef6cf3e。真实生成模型费用和实际数据实例各自有独立门禁。原始目录均相对 v3/evidence/.local。最终验收目录是 mi2-acceptance-20261207T155444Z-4f4c7e7d。

|卡|当前状态|实施与证据|
|---|---|---|
|MI2-00|PASS|BASELINE.md、DECISIONS.md；原库 inventory、备份及恢复。|
|MI2-01|PASS|0064–0074 来源、作业、预算、资格、撤销与索引约束。独立 lease 续约与接管见 app-lease-01.xml。|
|MI2-02|PASS|固定官方 revision、tokenizer、图和运行环境。真实 1024 维 BGE、跨进程复用、完整 wheel 安装见 runtime-wheel-final-02/report.json。|
|MI2-03|PASS|0066 与 AnalysisMemory。历史 Working 逻辑退役，Run、收据、哈希与 checkpoint 保留；working.xml、working-retirement.json。|
|MI2-04|工程 PASS；G3 BLOCKED|权威来源与独立费用，确定性接纳，冲突/反证/部分报告有独立处理。admission-08.xml、冻结 writer 包。|
|MI2-05|PASS|完整 CAS 正文与结构字段。验证器重新核对授权源和独立哈希，拒绝调换的数据包，见 mi2-index/source-bound-verify.xml。|
|MI2-06|PASS|连续水位、增量、重建、撤销、原子切换与读者排空；mi2-index 与 mi2-index-kill/20261207T155239Z-61decbf。|
|MI2-07|检索子门通过|PG BM25、BGE Dense、RRF。同作用域 120 题四臂、过滤 ANN 和旧记录正文尾部，见 RETRIEVAL_ACCEPTANCE.md。|
|MI2-08|工程 PASS|Repository Analysis 与 Coding 请求、动作、步骤级结果分列入账。100 次命中和请求实际注入后成功复用为 0。见 t33-t43-probe/attempt-W4bFPlI3/t33.json。|
|MI2-09|工程 PASS；真实归纳 BLOCKED|3/2、三个正向方法族、独立隔离验证、来源撤销与反证。双消费者争抢只派发一次，见 t33-t43-probe/attempt-W4bFPlI3/t43.json。|
|MI2-10|工程 PASS|服务正常启动、HTTP 三家族、重启接续、自动验证晋升和索引。见 t55-03.xml。Workbench、General、Coding、个人 API 及 KB 分别实测。|
|MI2-11|G1/G2 PASS；G3/G4 BLOCKED|201 项回归通过且零跳过；10K 实际水位与 120 题检索通过；真实生成质量缺本任务的有效费用授权。|
|MI2-12|隔离通过；实库 BLOCKED|mi2-migration-20261207T160605Z-f61f23。PG dump/restore、旧 300/384 保护资产、读者排空、重放与 CAS 核对。无指定业务库。|
|MI2-13|PASS（本地交付）|OPERATIONS.md、MIGRATION.md、模型与检索报告、逐门 ACCEPTANCE.md。|

## 经诊断后的复测

- BGE socket 在并发 10 时出现 EAGAIN，排队改为有界等待，完整重跑四臂。保留第一次 80/120 的不完整输出，重测明确标记。
- 初期回归含旧人工确认/Working 预期、缺 R03/R5 沙箱锁、权限重查和索引可见性问题。真实服务的原失败与修复后证据均在 mi2-20261207T150752Z/。
- Coding 的空会话 ID 影响来源重查；文件正文在专有工具回执的正文范围内。修复后整 Run 成功、采用的步骤失败在账本中得到不同结果。
- PostgreSQL 读快照竞争的 40001 改为仅重试快照读取；查询向量复用。不合格的历史 active Procedural 逻辑退役，直接插入活跃方法受延迟约束。
- 真实 tokenizer 揭示 Unicode 规范化膨胀与空白边界，最终分块配置独立签名。10K 逐文复核前后配置的实际块哈希、位置与 token 数全部一致。
- 故障测试调换了两条完整派生数据包。首次重现见 mi2-index/packet-swap-reproduction.xml。激活前现按权威源逐条重算投影，失败会撤销已有验收签章。首轮综合作业 154811Z 在此负例出现后中止，留原 JUnit 并从新候选重跑。
