---
kind: index
description: "说明重要决策何时写入 Agent Note、状态与维护方式。"
---
# Agent Notes

## 摘要

Agent Note 保存实现和普通文档不能充分解释的重要决策原因、替代选择和代价。跨模块职责、对外行为、数据兼容或有持续价值的技术取舍需要记录；局部修字、链接、机械改动不需要。当前行为仍由架构、模块文档与实现维护。

## 目录

- [状态与位置](#状态与位置)
- [当前记录](#当前记录)
- [Dev Note](#dev-note)

## 状态与位置

文件为 `<状态>/YYYY-MM-DD-topic.md`，目录按需创建，不另加分类子树。日期是首次提出日期，不随完成改名。

| 状态 | 内容 |
| --- | --- |
| proposed | 尚未完整实施的方案、备选项、验收要求和风险 |
| implemented | 已实现决策、取舍、影响及真实验证，正文描述已落地状态 |
| rejected | 保留原方案和否决原因，防止重复讨论 |

使用 [Agent Note 模板](../skills/doc/templates/agent-note.md)。状态改变时同步路径、`Status:` 和章节，并修复入链；不能只改标签。新的不同决策另写记录并互相链接，不把旧记录改成相反决定。不为每次小改动增写记录；没有新的长期取舍时维护已有记录即可。

## 当前记录

- [派蒙原文结构与训练读取](implemented/2026-12-07-paimon-dialogue-dataset.md)：正文节点、分支与监督预览分离，保留来源及未支持结构。
- [研究成果集成](implemented/2026-12-04-rag-research-integration.md)：保留实验、隔离默认行为及手动发布。
- [结构化验证](implemented/2026-11-09-structured-rag-validation.md)：受控实验与执行封存。
- [Core原评审发布](implemented/2026-10-28-core-probe-review-publication.md)：原快照范围及限制。

- [Embedding细粒度切块](implemented/2026-12-03-embedding-granularity.md)：固定E3判据、实际论据增退及资源成本。
- [RAG Embedding检索探针](implemented/2026-12-02-rag-embedding-probe.md)记录参考编码、父块检索、融合和量化对照。
- [回答评价分项与报告发布](implemented/2026-12-01-answer-review-dimensions.md)：事实核对、覆盖与证据附注、完成状态及本轮报告白名单。
- [BM25与自动词表探针](implemented/2026-12-01-rag-bm25-probe.md)：分词、别名消融、增量词表及9B小样本的收益与限制。

- [RAG结构化内容、元数据与证据传递](proposed/2026-11-05-structured-rag-corpus.md)：V2候选已实现，记录出处未决、上游归属待修、HF加载及实际token开销。
- [本地模型启动、分档思考与配置隐私](proposed/2026-10-28-local-model-config.md)：llama.cpp 配置已接入，显存、游戏影响和自动分档仍待验证。
- [严格探针符合性与适配成本](implemented/2026-10-21-fixed-history-conformance.md)：V0结果含义、适配声明和自主历史模式暂缓取舍。
- [Doc Sync V0](implemented/2026-10-19-doc-sync-v0.md)：单 CLI 生成、链接检查、统一入口及 type-equiv 暂缓取舍。
- [检索评测V0与工作流适配](implemented/2026-10-17-retrieval-evaluation-v0.md)：来源定位协议、运行记录、三个Skill及上游取舍。

- [文档体系适配](implemented/2026-10-16-ai-native-documentation.md)：职责分层、中文术语、模板与预算机制的取舍。
- [RAG当前状态基线](implemented/2026-10-16-rag-current-baseline.md)：当前资料集合、历史淘汰、独立输出与HF格式。

归档机制暂缓；不自动删除或移动历史记录。未来确有归档需求时再定义冻结与恢复检查，历史记录不自动成为当前行为依据。

## Dev Note

无。
