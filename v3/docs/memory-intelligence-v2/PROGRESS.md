# 实施进度

本分支从 6a6b196 建立。下表记录隔离验证，真实生成模型和真实数据实例分别独立验收。原始目录均相对 v3/evidence/.local。

|卡|状态|代码与证据|
|---|---|---|
|MI2-00|PASS|BASELINE.md，工作树、原始清单、原库备份与恢复比对。|
|MI2-01|已实现，集成复核中|0064–0074 定义来源、独立作业、费用、采用、索引、准入与 KB 契约。|
|MI2-02|PASS|官方固定 revision，CPU/fp32 常驻 worker，真实 tokenizer，3 类输入，wheel smoke。mi2-bge-20261207T150730Z。|
|MI2-03|PASS|0066，去除 AnalysisMemory 的双写旁路。working.xml 与 working-retirement.json。|
|MI2-04|工程通过，G3 BLOCKED|自动校验、证据原文、预算、隔离与撤销。mi2-20261207T150752Z/admission-06.xml。|
|MI2-05、06|定向通过|完整正文及加入/修订/撤销，全量 build，连续水位、原子切换及读者排空。mi2-index。0070 到期事件、撤销、重新准入已测；完整包身份再校验见 source-bound-verify.xml。|
|MI2-07|定向通过|同一 PG 快照内 BM25、BGE、RRF。256 条完整索引、120 条四臂评测见 RETRIEVAL_ACCEPTANCE.md。|
|MI2-08、09|定向通过|0064/0068、usage.py，实际请求至结果五阶段，三组正向家族，额外负例，受限指令隔离验证。归纳使用 fixture；真实调用单列。|
|MI2-10|集成中|服务正常启动及重启，HTTP 终态自动写入并增量检索，Coding 实际输入验证；app-lease-01.xml、analysis-03.log、t55-03.xml。正常 HTTP 提交三家族、重启后自动验证晋升成功。|
|MI2-11|运行中|10K 真实编码性能和最终合并回归。真实 LLM 缺本任务费用授权。|
|MI2-12|隔离通过，G5 BLOCKED|mi2-migration-20261207T152458Z-e13749。基线库恢复后，转入新代、等待旧读者、清理受保护的 300/384 维。无指定实际库。|
|MI2-13|进行中|汇集分门结果、可重放命令、最终候选提交。|

阶段提交 558e796、583b2ed、b44cc33、362c637、6c8e3f1、48b1e13、db8784d、1b7ea28。早期失败日志保留在各次 attempt 目录。


T10 操作系统实测位于 mi2-index-kill。SIGKILL 中断已写入但未提交的第二条输入后，PG 保留第一条；重启同一代完成全部输入。最终验收在 evidence/.local/mi2-acceptance-*/ 独立编号。早期 154811Z 总验收在正文包调换负例出现后主动中断，原 JUnit、退出码和原因保留。
