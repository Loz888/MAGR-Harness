# 四臂检索实验

本实验在任务专用 WSL2 工作树和 PostgreSQL 16.12 中运行。问题、标签和外来命名空间的干扰记忆都来自可复核的合成材料。原始输出、数据库名、完整 trace 与机器报告位于本仓库的 `docs/memory-intelligence-v2/evidence/.local/`。本机 `v3/.local/experiment-retrieval-evidence` 记载此次输出的绝对路径。

## 模型与问题

Dense 使用官方 BAAI/bge-m3 固定版本 `5617a9f61b028005a4858fdac845db406aefb181`。索引签名为 `d99ef4c231bfffbf031623d9e81d56fdea8b50f52858bf89f868ef7e91847300`，正文与查询均为 1024 维归一化 FP32。重排使用联合编码 query 与 passage 的多语种交叉编码器 `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1`，官方 revision 为 `1427fd652930e4ba29e8149678df786c240d8825`。本机运行锁定的 ONNX Runtime CPU 版本和官方 AVX2 INT8 ONNX，按未经 sigmoid 的单个 logit 排序。锁文件同时校验分词器、图文件、截断和推理设置。两条模型路径均在本地运行，生成式调用和费用均为零。[Reranker 固定版本](https://huggingface.co/cross-encoder/mmarco-mMiniLMv2-L12-H384-v1/tree/1427fd652930e4ba29e8149678df786c240d8825)

实施助手直接编写并冻结观察、问题和相关性标签，未获得外部领域专家标注。160 个问题按 family 分开发集和持出集，每集 80 个。每集 24 个有答案 family 各有中文、英文及代码符号三种问法，另有 8 个独立的无答案问题。每种正例只有一个相关记忆 ID。版本、项目、仓库和 actor 干扰样本含高度近似的正文。逐条标签及完整语料分别以 SHA256 固化。Precision@5 的分母固定为 5，无答案误返回率的分母仅为无答案问题数。置信区间以 family 为重采样单位，使用 1000 次 bootstrap。

四臂使用相同生产检索入口、语料、generation、可见版本以及每路 16 个候选和 Top-5。原始日志保留请求模式、实际模式、降级原因、每路排序、重排分、来源及命中身份。默认目标是 Recall@5 ≥ 0.80、Precision@5 ≥ 0.15、nDCG@5 ≥ 0.70、无答案误返回率 ≤ 0.25 和越权数 0。对开发集预注册的六个 logit 阈值，从高到低选择满足全部目标的首项。于 UTC 2026-12-08 05:28:37 冻结的阈值为 −2.0，开发集当时有答案召回 59/72，无答案误报 0/8。阈值锁和开发集扫描的文件指纹进入私有证据。本轮不对持出结果重新调参。

## 规模和隔离

1K 与 10K 含实施助手编写的合成领域证据以及冻结的代码语料。遇到旧隔离验收库中已有的正文时，先校验 BGE 签名、冻结索引清单、UTF-8 正文 SHA256、1024 维数、有限值与归一化长度，再复用相同投影的 FP32 向量。新正文调用真实 BGE。构建报告分开计数。每个规模有唯一的新 PG 数据库，由生产写入入口完成索引校验和原子激活。样例中带宿主 observation 的 fixture 来源与历史缺来源记录有不同标签，质量实验显式打开历史兼容读取。严格 fixture、live、未授权 actor 和禁止历史兼容的检查另行执行。

100K 和 1M 用已校验 10K 库做模板。新增独立 synthetic revision UUID，并写入实际 PG 文档、词频 posting、1024 维向量以及 HNSW 索引。每批核对来源、投影 hash、分块位置、真实 token 数和向量逐元素相等，随后核对覆盖及整批清单。新增 revision 的投影来自基库，新增正文编码为零。这些测量考察历史版本同时可检索时的 PG 容量，区分记录总数、合格数、唯一投影数及唯一向量数。容量实验使用显式隔离的 building generation，活动指针继续服务已核验的基库。百万条全新正文的摄取成本、质量及生产激活仍需独立数据。

并发按 1、5、10、50 运行。每个小规模单元预热一次，随后测量 max(10, 并发数) 次。每个历史容量单元预热一次，再实际发出一整波指定并发。QPS 分别计算所有完成数和成功数除以该波墙钟时间。统计包含等待真实模型 worker 的时间，冷启动与隔离模型服务量测另存。读取使用独立只读请求连接，写入经过宿主 Engine 事务。大型容量准备另有可恢复的评测装载事务。共享缓存保持自然热态，每份输出记录 PG 配置和源码文件指纹。Windows/WSL2、CPU、共用宿主资源和小规模单元样本数限制了对其他部署的推断。

## Top-5 持出结果

最终检索源码为 `3896dbbd5c555ce1719ffff821a391e3d2172166`，起止源码摘要均为 `79ab07dd884f18fcc89ea25ce14f2f277bd3da14ac4e2876c4970d98425d7d31`。质量样本使用 1K 独立构建库，当前命名空间有 964 条合格记忆和 966 个分块。四臂各发出 160 次真实请求，开发集和持出集各 80 次，实际模式均符合请求。

| 持出臂 | Recall@5 | Precision@5 | MRR@5 | nDCG@5 | 无答案误报 | 越权 |
|---|---:|---:|---:|---:|---:|---:|
| bm25 | 0.6528 | 0.1306 | 0.6074 | 0.6185 | 4/8 | 0 |
| dense | 0.9722 | 0.1944 | 0.9722 | 0.9722 | 8/8 | 0 |
| hybrid | 1.0000 | 0.2000 | 0.9931 | 0.9949 | 8/8 | 0 |
| hybrid_rerank | 0.8194 | 0.1639 | 0.8125 | 0.8143 | 0/8 | 0 |

持出 Hybrid+Reranker 找到 59/72 个有答案问题的目标。基于 family 的 Recall@5 95% bootstrap 区间为 [0.750, 0.903]。Dense 和 Hybrid 的有答案召回较高，各自对 8 个无答案问题均产生误返回。重排阈值在这批样本上以部分召回换取了无答案拒绝。实际生成式业务任务效果另行标记为 NOT_RUN。

最终原始质量矩阵在 `official-quality-3896dbb/`。上一个固定候选 `fe54f24` 的原始结果及真实压力故障全部保留。全量对照显示两个候选的 640 个 Top-5 请求返回 ID 顺序完全一致。新候选的 2361 个命中均携带正式公开序列化的复验字段，其中 682 个来源未知命中全部要求复验。100K 开发样例揭示的 pending 计数和 exact fallback 计划问题促使正式候选重新运行完整矩阵。首候选 `efc6658` 的自动持出执行原样保留。其后的 SQL 权限复验修复只用了 100K 开发问题 `pollen-band-en` 的超时和执行计划。补丁提交前，实施助手查看过自动测量进度和源指纹，没有查看持出返回项、质量指标或失败内容。题目和标签由实施助手预先编写，没有独立专家盲标。访问记录位于 `holdout-access-ledger.json`。

补充材料包括独立 Top-10 的逐臂结果和 CPU、内存、BGE、重排的测量口径。[Top-10 与资源补充实验](RETRIEVAL_SUPPLEMENT.md)

## 扩大语料至 10K 的质量复验

保留同一批 160 个问题和原相关性标签，在 9964 条合格记录、9977 个分块的独立 generation 上重新执行全部 640 个 Top-5 请求。本项检查固定策略对扩大语料的敏感性。阈值、每路候选数与原问题均保持冻结。

| 持出臂 | Recall@5 | Precision@5 | MRR@5 | nDCG@5 | 无答案误报 | 越权 |
|---|---:|---:|---:|---:|---:|---:|
| bm25 | 0.6111 | 0.1222 | 0.5880 | 0.5939 | 4/8 | 0 |
| dense | 0.7778 | 0.1556 | 0.7778 | 0.7778 | 8/8 | 0 |
| hybrid | 0.9167 | 0.1833 | 0.8449 | 0.8636 | 8/8 | 0 |
| hybrid_rerank | 0.6944 | 0.1389 | 0.6944 | 0.6944 | 1/8 | 0 |

**10K 复验未通过初始质量目标。** 重排臂命中 50/72，Recall@5 的 family bootstrap 95% 区间为 [0.611, 0.778]。它的召回、固定分母 Precision 和 nDCG 均低于门槛，8 个无答案问题中误报 1 次。该结果与 1K 主门分别结算。开发和持出原始结果在 `official-quality-10k-3896dbb/`。无答案问题每个划分只有 8 个。即使观察到 0/8，Wilson 95% 区间上界仍约为 0.324。

## 复现入口

新机器可以从公开审计提交重建这次使用的全部 10000 条历史语料输入。固定 SHA256 为 `801f7b01b0e97e216a895ba835ea94975786e32a33e4898613098d4810a750e0`。本机独立重建 1K 数据库时重新运行 BGE 编码 966 个分块，复用为 0。与最初允许复用的 1K generation 对照，全部分块的投影、偏移、真实 token 数以及 PostgreSQL `vector_send` 的 1024 维二进制均相同。详见私有证据 `fresh-BGE-binary-comparison.json`。

在实验工作树的 `v3/` 运行。环境需配置任务专用 PostgreSQL 和模型路径。若已有严格核验的归档语料、源 generation 清单及逐块复查记录，可将 `--verified-archive` 指向该目录，并额外传 `--archive-env` 指定对应受保护的只读来源库配置。默认命令从公开源码重新编码。`OUTPUT` 指向新建私有证据目录。下列命令中的目录名必须未被既有测量占用。恢复中断构建时，向对应 build/capacity 命令追加 `--resume`。

```bash
export PYTHONPATH=src
PY=.local/evaluation-venv/bin/python
uv run --frozen mgar memory model-prepare --model BAAI/bge-m3 --output .local/models/bge-lock.json
"$PY" -m mgar_v3.rag.cross_encoder prepare
"$PY" -m pytest -q tests/mi2_cross_encoder_acceptance.py tests/mi2_bge_acceptance.py
"$PY" eval/memory-experiment/fresh_corpus.py "$OUTPUT/public-source"
"$PY" eval/memory-experiment/build.py --size 1000 --out "$OUTPUT/1k" --verified-archive "$OUTPUT/public-source"
"$PY" eval/memory-experiment/build.py --size 10000 --out "$OUTPUT/10k" --verified-archive "$OUTPUT/public-source"
"$PY" eval/memory-experiment/security_probe.py "$OUTPUT/1k" "$OUTPUT/1k-decoys"
"$PY" eval/memory-experiment/score.py quality "$OUTPUT/1k" "$OUTPUT/quality" --split all
"$PY" eval/memory-experiment/dense_compare.py "$OUTPUT/1k" "$OUTPUT/ann-comparison" --sample 12
"$PY" eval/memory-experiment/capacity.py --base "$OUTPUT/10k" --out "$OUTPUT/100k" --size 100000
"$PY" eval/memory-experiment/capacity.py --base "$OUTPUT/10k" --out "$OUTPUT/1m" --size 1000000
for size in 1k 10k 100k 1m; do
    "$PY" eval/memory-experiment/score.py performance "$OUTPUT/$size" "$OUTPUT/perf-$size" --split dev
done
```

## 全规模结论

四个物理规模都测量了同一冻结问题集上的真实前十排名。持出重排召回在 1K、10K、100K、1M 分别为 59/72、50/72、40/72、45/72，后两档单独限制当前 commit 的授权范围。对应无答案误报为 0/8、1/8、1/8、1/8。分母是合成工程检索场景。全规模持出指标与置信区间见[质量明细](RETRIEVAL_SCALE_QUALITY.md)。

64 个并发单元均有原始返回、耗时及资源采样。1M 广域容量测量的 264 个计时请求中，37 个保持指定模式成功，所有 200 个并发 50 请求均失败。百万行中有 9,952 个不同投影，完整构建、精确参照和性能结果见[容量明细](RETRIEVAL_SCALE_RESULTS.md)。私有证据根下的 `sealed-matrix-3896dbb/` 汇总 3,840 个质量请求、1,168 个计时请求和 64 次独立预热，另附 10 份确实执行过的独立审阅。
