# Top-10 与资源补充实验

初始质量门固定在 Top-5。为补充分析更深排名，在同一检索提交 `3896dbbd5c555ce1719ffff821a391e3d2172166` 上向四臂分别重新发出全部 160 个请求，显式传入 top_k=10、candidate_k=16。保留阈值 −2.0、固定 generation、作用域、问题顺序和标签，没有用 Top-5 缓存补足十位。正式持出在此之前已经用于 Top-5 验收，本项作为预先标明的附加测量。

补充驱动 SHA256 为 `8025097ffc80a20aa82f03f3ff9379c7ac51446a38d966b371a6815de124328a`，冻结问题 SHA256 为 `1ceae5d668919f7c8f8958a891b8bf3ff47fb48886a78f00721df6c9d8def40c`。640 个请求的实际模式均符合要求。每个数据划分有 72 个有答案问题和 8 个无答案问题，Precision 按固定 10 个位置计分。

| 划分 | 臂 | Recall@10 | Precision@10 | MRR@10 | nDCG@10 | 无答案误报 | 越权 | 实际最大返回数 |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| dev | bm25 | 0.6528 | 0.0653 | 0.6082 | 0.6184 | 4/8 | 0 | 10 |
| dev | dense | 0.9861 | 0.0986 | 0.9630 | 0.9689 | 8/8 | 0 | 10 |
| dev | hybrid | 1.0000 | 0.1000 | 0.9649 | 0.9735 | 8/8 | 0 | 10 |
| dev | hybrid_rerank | 0.8194 | 0.0819 | 0.8056 | 0.8092 | 0/8 | 0 | 6 |
| holdout | bm25 | 0.6667 | 0.0667 | 0.6090 | 0.6227 | 4/8 | 0 | 10 |
| holdout | dense | 0.9722 | 0.0972 | 0.9722 | 0.9722 | 8/8 | 0 | 10 |
| holdout | hybrid | 1.0000 | 0.1000 | 0.9931 | 0.9949 | 8/8 | 0 | 10 |
| holdout | hybrid_rerank | 0.8194 | 0.0819 | 0.8125 | 0.8143 | 0/8 | 0 | 7 |

混合臂在持出集十位内覆盖全部有答案问题，并对全部 8 个无答案问题返回了候选。重排臂应用已冻结的置信阈值，持出集最大实际返回数为 7。完整排名、耗时、真实模式和作用域判定分别保存在 `official-top10-3896dbb/raw.jsonl`、`manifest.json`、`metrics.json` 和 `acceptance.json`。

## 性能计时与资源归因

CPU 和内存通过 Linux /proc 实测，所有四个档位的每个臂都实际请求并发 1、5、10、50。补充观察器使用 CPython 3.12 的函数监测事件，记录真实 BGEClient.encode_queries 和 CrossEncoderReranker.rerank 入口/退出。观察器只记录调用及计时。测量保留原索引实现、模型实例、阈值和 scorer。每条请求记录实际调用次数与每阶段耗时，单元统计取按请求合计的 P50、P95、P99。降级前的 BGE 尝试也纳入真实负载。

主机 CPU 忙碌比例由每格开始、结束时的 CPU tick 差分得到。期间每 0.5 秒采集主机可用内存与调用进程树 RSS，并额外采集边界快照。重排子进程计入进程树，独立 Unix socket 上的共享 BGE 进程计入宿主总内存。其他隔离库索引构建也会占用宿主资源。GPU N/A，模型全部使用 CPUExecutionProvider。单元原始材料在各 `official-performance-*-3896dbb-resources/` 目录，包含 `model-times.jsonl`、`host.jsonl` 和 `resources.json`。

首轮附加观察器在注册 Python 的 unwind 事件时遇到运行时错误，未发出实际性能请求。修复为全局注册 unwind、局部注册正常函数入口/退出，原失败和修复前观察器保留在私有证据。正式观察器分别记录每次运行自己的 SHA256。

## 复现补充测量

在冻结候选的 v3 目录执行，SUPPLEMENT 指向包含这两个补充脚本的源码目录。数据和结果分别放在私有目录，结果目录应使用新的名字。

```bash
export PYTHONPATH=src:eval/memory-experiment
PY=.local/evaluation-venv/bin/python
"$PY" "$SUPPLEMENT/supplemental_ten.py" "$DATA/1k" "$OUTPUT/top10"
"$PY" "$SUPPLEMENT/profile_performance.py" "$DATA/1k" "$OUTPUT/performance-1k" "$OUTPUT/resources-1k"
```

四档的实际 Recall、Precision、MRR、nDCG、无答案误报及越权计数见[各规模质量](RETRIEVAL_SCALE_QUALITY.md)。全部 64 个并发单元的请求状态、延迟、吞吐、CPU、内存和模型阶段开销见[各规模性能](RETRIEVAL_SCALE_RESULTS.md)。

## 整理正式实验材料

独立检出的候选负责运行检索。后续统计程序校验检索源码摘要、逐臂问题完整性、实际 generation、模型、分数阈值和截止位次，再把原始结果合并到新目录。从保留对应证据结构的机器上运行以下命令。第一个参数指向私有实验根，第二个为实际测量的不可变源码，第三个是目录使用的候选短 SHA。最后一项为新建的输出目录。

```bash
"$PY" "$SUPPLEMENT/seal_matrix.py" "$EVIDENCE" "$MEASURED_V3" 3896dbb \
  "$EVIDENCE/sealed-matrix-reproduction" --extra-list "$EVIDENCE/matrix-extra-evidence.txt"
```

输出索引把每个原始文件绑定到 SHA256。独立审阅索引只列已有审阅者实际签写的文件。保存的早期失败、1M 常规精确检索超时、独立精确参照以及共享机器资源窗口各有独立收据。
