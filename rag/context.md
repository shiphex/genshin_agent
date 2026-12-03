---
kind: context
description: "记录RAG基线、检索探针和待确认的证据与评测范围。"
---
# RAG 当前状态

## 摘要

更新：2026-12-03。exp/rag-embedding完成256 token的E3与512 token的E2对照。E3提高Top5宏覆盖5.32个百分点，冻结门槛及13题AI抽查支持方案一，仅进入后续独立LLM回答验证；BM25总体领先，默认current-003不变。[探针结果](docs/embedding-results.md)，[catalog](catalog.json)

## 目录

- [当前状态与遗留问题](#当前状态与遗留问题)
- [最近验证](#最近验证)

## 当前状态与遗留问题

默认22,822片段、正式110题0.5版、固定20题事实核验及三题Q4 Smoke保持原字节。110题与第三方历史初审均未经用户逐题确认；API完成、位置命中、引用合法和语义支持分别验收。JSON题库的默认完整模型runner尚未接通，BM25的12题及5题收尾均为独立探针。

raw为261106，与261104内容完全相同，并未包含上游修复。V2候选corpus/r002有23,254条，prepared/r004的0.6迁移题库继续保留gq2-098阿佩普台词在原页存在但parsed遗漏的未决项；《终幕礼》5条归属异常保留原字段和提示。20题87条迁移虽定位，也不继承历史语义核验。用户此前明确暂缓上游问题，默认基线未切换；[结构化决策记录](../.agents/notes/proposed/2026-11-05-structured-rag-corpus.md)维护取舍。

HF结构化V2在11-10的登记为公开全量加载通过、Viewer待完成；本轮未复查远端，固定revision与状态见catalog。原始快照、历史回答与核验原件不能靠重建语料恢复。20题原摘要和提示词在data/review20/summary.md，当前使用方式见[题库说明](eval/README.md)。

## 最近验证

E3构建r010生成42,641向量，复用15,286行、编码27,355行。r011复用r003的A／E2排名、查询向量及r009分类；Top5的A／E2／E3宏Coverage为76.18%／60.30%／65.62%，Hit为98／82／84题。E3因果／综合有收益，名称对白／事实退化；配对95%区间跨0，不能称统计显著。[细粒度定义](docs/embedding-granularity.md)

固定规则去重后选13题，AI抽查确认027、058、072补入论据，109部分改善仍缺造物；014、063退化，086降为Wiki来源。026已有等价证据，047仅错误段落位置下降。抽查非独立盲审或用户验收，未测完整回答。E3向量增46.35%，P95增5.12%，查询前USS增67.11MiB，均在研究预算内；复用耗时非从零耗时。[完整报告r018](data/outputs/embedding/r018/report.md)

r013核对14份基线、历史运行、原文复原、token及复用行通过；r012是tuple／JSON list直接比较误报，规范化后通过，非检索变化。RAG全套运行239项（1项可选依赖跳过），granularity模块14项通过。[审计](data/outputs/embedding/r013/audit.json)

原探针E2恢复部分长块尾部，H仍丢直接原文。E2 INT8少约75%向量及附属文件，NumPy纯搜索P50由2.33增至6.79ms，参考保留FP32。[r006](data/outputs/embedding/r006/report.md)保留原验证，[r009](data/outputs/embedding/r009/report.md)保留多K、分类及11例AI核对。两题各缺一处标注，非整题无证据；语义及用户验收不继承。

[Embedding统计r001](data/outputs/embedding_profile/r001/report.md)中V2索引文本含特殊token后24.60%超过512，历史增长缺快照。真实游戏、并行9B与GGUF尚待验证。[实验定义](docs/embedding.md)

[BM25结果](docs/bm25-results.md)保留110题检索、12题回答对照与五题A/B及Oracle。五题收尾未显示领域词表稳定回答优势，词表／参数调优已停止。054姓名断词、097取证范围与部分参考细节的必要性未决。授权6份报告随Git，完整回答和运行附件留在本地outputs。
