---
kind: context
description: "记录RAG基线、检索探针和待确认的证据与评测范围。"
---
# RAG 当前状态

## 摘要

更新：2026-12-02。exp/rag-embedding已完成CPU向量检索、BM25融合和向量INT8探针。Embedding显示局部价值，先处理证据精度与RRF退化。默认current-003由[catalog](catalog.json)维护。[探针结果](docs/embedding-results.md)

## 目录

- [当前状态与遗留问题](#当前状态与遗留问题)
- [最近验证](#最近验证)

## 当前状态与遗留问题

默认22,822片段、正式110题0.5版、固定20题事实核验及三题Q4 Smoke保持原字节。110题与第三方历史初审均未经用户逐题确认；API完成、位置命中、引用合法和语义支持分别验收。JSON题库的默认完整模型runner尚未接通，BM25的12题及5题收尾均为独立探针。

raw为261106，与261104内容完全相同，并未包含上游修复。V2候选corpus/r002有23,254条，prepared/r004的0.6迁移题库继续保留gq2-098阿佩普台词在原页存在但parsed遗漏的未决项；《终幕礼》5条归属异常保留原字段和提示。20题87条迁移虽定位，也不继承历史语义核验。用户此前明确暂缓上游问题，默认基线未切换；[结构化决策记录](../.agents/notes/proposed/2026-11-05-structured-rag-corpus.md)维护取舍。

HF结构化V2在11-10的登记为公开全量加载通过、Viewer待完成；本轮未复查远端，固定revision与状态见catalog。原始快照、历史回答与核验原件不能靠重建语料恢复。20题原摘要和提示词在data/review20/summary.md，当前使用方式见[题库说明](eval/README.md)。

## 最近验证

E1／E2从5,319个源文件复原23,254个父块，E2生成29,137个向量且零截断。110题Top5中A命中98题，E1、E2、H分别80、82、96题。E2恢复部分长块尾部，H仍丢直接原文。E2 INT8少约75%向量及附属文件，当前NumPy纯搜索P50由2.33增至6.79 ms，参考保留FP32。10条案例为AI原文核对，用户尚未验收。[完整报告 r006](data/outputs/embedding/r006/report.md)

最终本地RAG测试213项完成（1项可选依赖跳过），基线14文件字节核对通过，六个Embedding运行及各产物哈希已核验；文档同步与差异检查通过。

[Embedding统计r001](data/outputs/embedding_profile/r001/report.md)中V2索引文本含特殊token后24.60%超过512，历史增长缺快照。真实游戏、并行9B与GGUF尚待验证。[实验定义](docs/embedding.md)

[BM25结果](docs/bm25-results.md)保留110题检索、12题回答对照与五题A/B及Oracle。五题收尾未显示领域词表稳定回答优势，词表／参数调优已停止。054姓名断词、097取证范围与部分参考细节的必要性未决。授权6份报告随Git，完整回答和运行附件留在本地outputs。
