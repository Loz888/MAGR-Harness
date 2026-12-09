# 基线、范围与复现环境

远端 `experiment/memory-intelligence-v2` 与远端 `main` 的入场定位为 `6a6b19664596a1ed212ea2d51f8205dabfe5a442`。本地主线入场指针为 `d703fc71f0feeaa4e45b997eecf4081d38f73d30`。实验分支在独立工作树中取得已有记忆分支的 27 项提交，复用点为 `38a78d1e1625f42b508d37331a0b8ff4c794acc1`。其余 PR 未并入。

任务书为用户桌面 `MAGR-Memory-Intelligence-v2-完整实施任务书.md` 的字节级副本，SHA-256 为 `ae8906984478b828ddd21889febf70fe65a52137cb1bb3e1df65331ccf14d416`。本轮执行规格、授权和先前成绩有不同的时间边界。旧分支的验收材料可定位代码历史，当前验收重新执行。

基线使用 Python 3.12.16 与仓库锁文件。首次隔离环境使用 PG 16.12、pgvector 0.8.1、Redis 7.4.7。测试数据库使用唯一名称。BGE 模型 revision 为 `5617a9f61b028005a4858fdac845db406aefb181`，dense 输出为归一化 1024 维 float32，距离为 cosine。语料与问题使用本地合成数据；真实源库未指定。

基线的组件位置、依赖探测、Git 差异、权重文件哈希和 61 项回归的结果，可查阅[进度与源码映射](PROGRESS.md)和[基线机器回执](evidence/mi2-00-baseline.json)。
