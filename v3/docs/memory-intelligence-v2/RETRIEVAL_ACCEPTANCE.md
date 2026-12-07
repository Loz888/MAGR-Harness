# BGE、知识快照与检索对照

## 本次数据

本机隔离 PostgreSQL 中的功能语料有 256 条合成的长期记忆，来源为审计提交 `6a6b19664596a1ed212ea2d51f8205dabfe5a442` 的可定位代码定义和说明。每道题的标签关联模块、符号、行号和文档 ID。相同定义的多个合成来源作为多个相关修订计分。构建前冻结语料 SHA-256 `8a15effba691ef680558c5df993a26faa835d527dba8ac81d938597cbbc54f2c`，查询和标签 SHA-256 `736b97ed8fb96a195bf9a58b0a9b9169581e8eb8c5702393a6f7a2421abf9b6a`。

60 个独立模块分别提供中英文查询，按模块分成开发 30 个家族、留出 30 个家族，各 60 题。每题有至少一个有据可核对的来源。指标针对这份封闭标签集；未标注的其他通用解释可能对人也有帮助。精确的源码定位和双语短问句是该样本的主要任务。端到端成功率、真实用户需求分布和自动摘要事实性需要独立评测。

生成正文、BM25 postings 和向量后，水位 256 的 generation `1f2eadd2-f958-4705-8791-454c7dbb28a0` 校验了全部 256 个来源和 268 块，manifest SHA-256 `df9d5db67410cfcc255bc18274165cbdfb73ae13207e267989b3a8b1d20f7a4e`。单列的无过滤测试在全库中找回了被 255 条更新记录覆盖的最旧修订，查询的准确标识符仅在 CAS 正文的尾部。

## 同语料留出结果

|检索臂|Recall@20|MRR@10|nDCG@10|
|---|---:|---:|---:|
|原分析入口默认检索、最新 64 条|0.2833|0.2750|0.2772|
|完整 BM25|0.6500|0.6333|0.6377|
|完整 BGE Dense|1.0000|0.9314|0.9478|
|完整 Hybrid RRF|1.0000|0.9286|0.9456|

对照 A 从同一隔离库执行审计提交的 `MemoryRetriever`，保留其分析入口原本的编码器注入和词法行为。四臂传入相同的作用域和返回深度 20。业务指标按父修订聚合，Recall 分母为该题标签中的全部相关修订数。性能测试单独采用产品 top_k=8 并读取父记录和 CAS 正文。

Hybrid 相对 BM25 的留出 Recall@20 差值为 +0.3500，按家族重采样的 95% 区间为 [0.2667, 0.4333]。nDCG@10 差值为 +0.3079，区间为 [0.2204, 0.3885]。这两个数值均通过预先冻结的 -0.02 下限。开发和留出合计 120 次 HNSW 查询在相同权限和版本过滤下与 exact 对比，平均 chunk Recall@20 为 1.0000。96 道全范围题和 24 道固定 commit 范围题都实际使用 HNSW。空集合题为 0。每题的分母、chunk 排名、父修订分数和返回列表都在逐题 JSONL。

初次运行在累计取得 80 道结果后遇到 Unix socket listen backlog 已满，单次并发 10 压测也复现 EAGAIN。修复仅涉及发送前的有界队列准入等待与 backlog，保留了原日志。随后用相同样本、模型、RRF 参数和排序逻辑整批重测。上述表格来自重测，留出集已有部分题在前次运行过。未在留出集上调参。

## 模型与部署

模型 revision 为 `5617a9f61b028005a4858fdac845db406aefb181`。官方 ONNX graph、两个外部数据文件和 tokenizer 均逐字节对照该 revision。CPU fp32、CLS、L2、无查询前缀，含特殊 token 的 query/passage 上限分别为 512 和 1024。运行环境单独以 uv 锁定，签名为 `d99ef4c231bfffbf031623d9e81d56fdea8b50f52858bf89f868ef7e91847300`。[固定模型文件](https://huggingface.co/BAAI/bge-m3/tree/5617a9f61b028005a4858fdac845db406aefb181/onnx)

在 v3 目录运行 `make rag-models` 安装推理环境、准备权重并核验哈希。也可使用下列命令。推理进程第一次收到请求时在私有 Unix socket 加载模型，同一用户下相同模型目录和运行时的多个调用者共享该进程。停止发来请求五分钟后释放。实际三条中英文和代码标识符首批推理用时 9.16 秒，均返回 1024 维有限非零单位向量。运行包单独安装且无推理重依赖时亦能经这个专用进程调用真实模型。

```bash
UV_PROJECT_ENVIRONMENT="$PWD/.local/bge-runtime" uv sync --project config/bge-runtime --frozen
uv run --frozen mgar memory model-prepare --model BAAI/bge-m3 --output .local/models/bge-lock.json
uv run --frozen mgar memory model-doctor --output .local/models/bge-health.json
```

`BGE_NOT_INSTALLED` 时核查模型目录与 `bge_python`。校验失败时将损坏文件移到隔离目录，重新执行准备命令。服务不会在请求中联网下载。知识快照必须与 BGE 签名及检索配置匹配，尝试查询旧 active 代会收到 `RETRIEVAL_MODEL_MISMATCH`。须在指定授权实例上先做备份和恢复演练，再使用 legacy-inventory、legacy-rebuild、cleanup-legacy 处理同一 scope 的清单。Retirement 等待现存读者和未结束的绑定 Run。删除的范围为清单中旧快照的派生向量，以及已有 trace 可推导的具体缓存 key。未产生 trace 的缓存仅保留其原有、最长 600 秒有效期。原始内容、chunk、版本、历史配置和退役清单保留。

## 冻结与复现

`eval/memory-v2` 仅在完整源码和评测环境内使用。脚本新建唯一隔离数据库，并将 CAS、基线源码、输入及机器结果写入专用目录。数据库保留供后续复核。命令须从 v3 目录执行。

```bash
g4_dir="evidence/.local/mi2-g4-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$g4_dir"
export PYTHONPATH="$PWD/src"
py=.local/evaluation-venv/bin/python
"$py" eval/memory-v2/build.py --out "$g4_dir/quality" --count 256
"$py" eval/memory-v2/score.py quality "$g4_dir/quality" "$g4_dir/scores"
"$py" eval/memory-v2/score.py performance "$g4_dir/quality" "$g4_dir/performance"
"$py" eval/memory-v2/build.py --out "$g4_dir/scale" --count 10000
"$py" eval/memory-v2/score.py performance "$g4_dir/scale" "$g4_dir/performance-scale"
"$py" eval/memory-v2/writer_set.py --out "$g4_dir/writer-freeze"
```

索引构建中断后，对同一目录、条数运行 build.py 并附加 `--resume`。每次评分使用新结果目录。完整评测使用真实 PostgreSQL、pgvector 和 BGE。256 条的构建耗时 73.70 秒，平均 3.47 条/秒和 298 tokens/秒。30 次单并发端到端请求的 P50/P95/P99 为 270/499/1008 ms，30 次并发十请求分别为 710/1028/1211 ms，包含查询编码、PG 候选、RRF、父记录和 CAS 读取。测量期间同机还有索引工作。小样本的 P99 为本批最大值。

本次检索原始结果位于 `v3/evidence/.local/mi2-g4-20261207T151639Z/`。模型锁、原始加载记录、知识快照迁移、wheel 和回归证据位于 `v3/evidence/.local/mi2-bge-20261207T150730Z/`。自动写入评测另冻结 30 个合成来源包、55 项期望断言。授权检查返回 MEMORY_MODEL_AUTHORIZATION_REQUIRED，真实生成调用为 0。断言支撑率、缺失事实、误归因和模型分类准确率保持未测。

### 已授权写入评测的执行入口

在专用于该任务且承载原授权累计费用账本的数据库中执行下列命令。通过部署既有安全配置提供 memory 模型 profile、审批文件和凭据，数据库名称须匹配当前连接。保持同一数据库、CAS 和模型 profile 以便恢复与对账。不要将授权复制到新空账本。脚本只接收已冻结且逐项匹配仓库标签的 30 个合成来源。每个输入通过真正的 verdict 触发器和指定 job ID 进入生产整理器。完整 Run、部分报告与待验证候选均保留各自状态。

```bash
PYTHONPATH=src .local/evaluation-venv/bin/python eval/memory-v2/writer_live.py \
  --execute --expected-database "$MI2_WRITER_DATABASE_NAME" --max-jobs 30 \
  --freeze "$g4_dir/writer-freeze" --out "$g4_dir/writer-live-1"
```

省略 `--execute` 时仅生成执行未请求报告。授权不足时在建库连接、暂存来源及发出模型请求之前生成 BLOCKED。操作员的 job 上限与原授权的总费用、次数均有效。服务拒绝、未知费用或未到可接管时间会中止剩余作业。新结果目录可重读同一批 job 的已知回执。运行器不自动重发未结算请求。输出包括逐包候选、引用、未支持断言、遗漏事实，以及独立的 provider 请求 ID、来源摘要、usage、费用和各项分母。类型判断使用冻结的允许列表，事实判断要求模型抽取完整的已标注原句。开放式转述的质量需要另行评价。

本机实际命令返回 `MEMORY_MODEL_AUTHORIZATION_REQUIRED` 和退出码 2。在 `writer-live-1/` 内留下 30 行 NOT_RUN、0 个调用和未测指标。隔离 PG 测试另行覆盖重复来源的稳定 job 身份、不同 actor 的拒绝、注入在计费前被拦截、部分报告不确定语义、引用和误归因计分。完整 verdict 仍按布尔证书记录，既有部分报告的改正会先撤销误分类旧来源。主动撤销的历史不再进入队列。

## 最终分块协议复核

部署最后修复了纯空白切片与 Unicode 规范化导致单片超长的处理。此前 256 条与 10K 两次构建使用的 BGE 索引配置为 `d6eecaaa31f668972b6c565bf4c18506eedcccdefb844ddb3ea1e9993de2f2f9`，新建 generation 默认配置为 `1971d3a0d9fcdac06c9df3043cd99be2c8ba35e09b94222dcd5b037e6d98aea3`。两者锁定同一份 1024 维 BGE 模型签名。

在最终配置与迁移 0074 下，另一隔离库从相同冻结输入重新编码了全部 256 个来源、268 个块。新 generation 为 `67a6927c-43d8-43a6-98f5-abf8d6b80953`，manifest 为 `f6e7161b40e7e45cf08ae3aa7e170ef111bba6b4c3d82d5d8dbee7c164440a7a`。并行运行 10K 建库期间，新代实测构建耗时 118.48 秒。120/120 题的四臂父记录排名、业务指标、HNSW 对 exact 的 Recall@20 均与前述结果相同。原始逐题记录在 `quality-latest-config-scores/`。这是同一冻结集的重测。

兼容性命令 `eval/memory-v2/compare_chunks.py <构建目录> <新JSON文件>` 从冻结语料和原 CAS 重建输入，执行当前切分逻辑，用锁定环境里的 tokenizer 重新编码每一块。它逐项比对数据库的序号、偏移、正文、块摘要、整份投影摘要和真实 token 数。单块超出 1024 时记录差异，以免误称该来源在新算法中仍使用相同分块。256 份历史输入均匹配，最大分片为 121 tokens。

## 10K 性能集

隔离数据库中的原始 BGE generation `ccbda008-bdc7-400b-a30b-812d93d952bb` 于源水位和连续已索引水位同为 10000 时完成校验并切换。10000 个合格文档产生 10013 个块，manifest 为 `01fe802a13c060d7393d8dd5a24c72415c82fc8ad2567f34baa194378223f9c5`。另用当前分块协议对 10000 个来源全部复算，块数、偏移、正文、摘要和实际 token 数全部一致，最大块为 122 tokens。完整比较在 `scale-chunk-comparison.json`。性能对应原 generation 的配置哈希，前述最终配置的 256 条则独立重建过。

从首次启动至完整核验共 2095.92 秒，其中首次运行 29.47 秒，失败后至原代恢复 20.78 秒，恢复至完整核验 2045.67 秒。包括中断的平均速度为 4.77 个文档/秒、205.21 tokens/秒。首次失败前进度日志最后一个采样点为 120 条。共享模型进程的 RSS 峰值为 2211020 KiB，恢复段构建客户端为 169980 KiB。PostgreSQL 统计分片表含索引 141107200 字节，其中 HNSW 索引 82034688 字节；正文清单表 3596288 字节，BM25 postings 表 18882560 字节。原始记录见 `scale/build.json`、`scale/recovery.json` 及该目录的逐文清单。

以已激活的生产指针、真实模型、热推理进程查询 30 个冻结样例。单并发与并发十各运行整批，均为 24 次 ANN 和 6 次 exact，最终取至多 8 个父记录并读取原 CAS。运行环境为 AMD Ryzen AI 9 H 365、20 个可见逻辑 CPU、约 13.5 GiB 可见物理内存，推理只使用 CPU。共享主机同期有其他验收任务。单位为毫秒，各行给出 P50 / P95 / P99。

|步骤|并发 1|并发 10|
|---|---:|---:|
|查询编码|57 / 85 / 86|124 / 567 / 635|
|BM25|1915 / 4631 / 5957|3600 / 8086 / 10883|
|Dense|1216 / 1464 / 1586|2359 / 2597 / 2701|
|RRF|0.09 / 0.31 / 0.33|0.18 / 0.38 / 0.39|
|父记录与 CAS|90 / 114 / 128|153 / 174 / 176|
|端到端|3334 / 6044 / 7283|6464 / 10453 / 13824|

机器报告和逐请求记录位于 `scale-perf-1/`。P99 为这 30 个样例的最大值。RRF 对应取回各路有界候选后的排序时间。10K 时 BM25 和 Dense 的 PG 候选计算占用主要时间。此测量仅覆盖锁定语料和上述并发条件。

最后检查亦覆盖知识库显式 fixture 模式。该模式现在使用独立签名的 1024 维 token-hash 模型。默认知识检索继续加载真实 BGE。迁移测试单独构造历史 300/384 维 fixture 数据，验证旧指针和缓存被拒、源清单可见、读取者排空后定向清理。R4 knowledge、GA11、真实 BGE/知识迁移、v3.3 retrieval 在 PostgreSQL 和 Redis 下合计 31 个测试通过，原始日志为 `mi2-bge-20261207T150730Z/fixture-1024-1.log`。
