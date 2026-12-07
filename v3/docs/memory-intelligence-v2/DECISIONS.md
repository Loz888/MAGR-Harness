# 实施决策

- 最新授权允许确定性校验通过后自动存储。历史确认元数据保留；费用授权和工具执行授权继续按原契约核验。
- 源修订使用不可变 ID。检索门以任务书第 6、7、13 节为准。两路 candidate_k=100，RRF 常数 60，默认 top_k=8。评测深度 20；按任务家族隔离 60 开发和 60 留出，参数仅在开发集调整。
- min_independent_successes=3，min_verified_reuse_successes=2，另需原始成功、独立验证收据和有效来源。
- 历史 Working 仅作窄范围逻辑退役。不可变 detail、共享 CAS 和执行业务记录保留。新 Working 由当前运行的观测构造，图恢复沿用原 checkpoint。
- 未指定实库，迁移和恢复演练限定于独立 Compose 项目。schema 迁移按 0064（整理）、0065（检索）、0066（Working）、0067（知识快照）协调。
