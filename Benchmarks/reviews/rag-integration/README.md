---
kind: reference
description: "说明RAG研究集成分类、默认行为、保留资料和复现入口。"
---
# RAG研究成果集成

## 摘要

集成分支`integration/rag-research-closeout`从`dev/v0.2`创建，保留实验价值与负面结果。完整合并Embedding祖先链，选择性迁入Core、A06、结构化及9B验证工具；dev、main、PR与Release留给用户操作。[来源台账](sources.json)记录固定分支头、资产原路径与哈希，不统一历史数据格式。

## 目录

- [成果分类](#成果分类)
- [默认行为与质量问题](#默认行为与质量问题)
- [结果与复现](#结果与复现)
- [保留与交付](#保留与交付)
- [Dev Note](#dev-note)

## 成果分类

| 成果 | 处理 |
| --- | --- |
| Benchmark协议、Trace、资源采样与报告 | 沿用分类及support基础设施；专用证据传递审计由探针复用 |
| 来源访问、快照校验、提取保全与迁移工具 | 保留实现与测试；不把上游遗漏登记为已修复 |
| BM25领域词表及别名 | 保留实验、回答对照与收尾报告，不替换默认检索 |
| Embedding、融合、量化及E3 | 保留实现、测试、性能和统计脚本，不接默认链路 |
| 结构化及9B多轮验证 | 保留独立探针、执行封存与评估绑定，不宣称架构或模型已达标 |
| Core候选及分析 | 保留关联研究资产，不引入旁支的新工作或生产Core选型 |

## 默认行为与质量问题

默认`current-003`、22,822片段、110题0.5版、20题核验与三题Smoke不变，检索使用LexicalIndex。旧格式模型证据保留完整命中及score，系统提示和工具说明保持开发线行为；只有显式V2输入启用结构化呈现。

新建语料沿用V2构建，写独立候选，不提升基线。上游缺句、gq2-098迁移未决与《终幕礼》归属异常仍按[RAG当前状态](../../../rag/context.md)登记。指针合法、位置命中、API完成、引用合法及语义正确分别验收。

## 结果与复现

- [BM25结果](../../../rag/docs/bm25-results.md)、[Embedding结果](../../../rag/docs/embedding-results.md)及其定义保留全部已跟踪报告；E3后续回答验证不作为本次收尾条件。
- [结构化4B报告](structured-4b.md)、[9B报告](structured-9b.md)、[4B／9B对照](4b-9b-comparison.md)、[9B概要](9b-overview.md)和[引用复核](9b-review-regression.md)按本地原件字节复制；其运行输入、回答与逐项评估仍在原worktree，不能由Git恢复。
- [验证探针](../../../probes/structured_rag_validation/README.md)提供新运行入口；4B执行封存与当前后处理源码分开核对，失败样本保留。重新运行不保证重现历史回答。
- [Core研究入口](../core-probe-20261028/README.md)提供原分支取证与离线复算。BM25、Embedding、HF及Core SDK依赖保持可选，不自动启动服务或下载权重。

4B及9B四场景完整样本均未达标；固定seed重复不支持统计显著性。Wiki编纂、人物说法和模型生成内容保留来源性质，AI审阅不是用户验收。

## 保留与交付

测试合成数据、探针配置和固定控制输入随代码保留。原始快照、候选语料、向量、完整运行附件与唯一人工评估仅本地或外部备份；台账中的路径只表示定位，不表示新克隆自带资料或已有外部备份。

原实验分支不删除、不改写，选择性迁入不标记为整分支已合并。完整Core评审包仍可从原分支取得，未带入当前目录。当前代码中的研究工具可维护，原执行源码及旧结果不重写。

本机验证与待用户手动执行的PR／Release说明见[交付记录](delivery.md)。集成完成后仍需对最终dev提交独立审阅，再决定晋升main。

默认行为可从项目根独立复核，输出目录必须全新；只读既有语料、题库与冻结Git源码，模型请求使用假传输，不访问服务：

```powershell
uv --cache-dir .cache/uv run --locked --group benchmark --offline --no-python-downloads --python 3.11 python -B Benchmarks/reviews/rag-integration/scripts/compare_baseline.py --output-dir .cache/default-comparison-NEW
```

三份历史报告的原附件不在当前目录，检查器按精确文件名单报告FROZEN；当前说明及所有入链仍检查。附件定位和原哈希由台账保存，冻结不代表附件已可用或核验通过。

## Dev Note

无。
