---
kind: index
description: "定位当前数据规则与尚未完成的爬虫恢复交接。"
---
# RAG 开发文档

使用命令见[模块 README](../README.md)，当前问题见[context](../context.md)。

| 文档 | 用途 |
| --- | --- |
| [基线与输出管理](data.md) | 当前资料集合、独立生成和基线更新 |
| [结构化语料与证据](structured_corpus.md) | V2字段、出处迁移、模型呈现与本地HF加载 |
| [BM25技术探针](bm25.md) | 自动词表、别名、索引更新与检索／回答对照 |
| [Embedding统计](embedding_profile.md) | BGE模型准备、语料统计与容量场景 |
| [Embedding检索探针](embedding.md) | CPU参考编码、父块排序、融合与向量INT8 |
| [E3细粒度对照](embedding-granularity.md) | 固定256 token、向量复用、三组评价及原文核对 |
| [Embedding探针结果](embedding-results.md) | 检索增退、性能、量化及验证边界 |
| [BM25探针结果](bm25-results.md) | 本轮对照数值、指标解释、限制与后续选择 |
| [本地模型配置](local_model.md) | llama.cpp 显式启动、私有覆盖与生成档位 |
| [爬虫恢复交接](recovery/crawler_handoff.md) | 独立爬虫会话的恢复任务，不代表修复通过 |
| [恢复回归清单](recovery/regression_cases.json) | 冻结页面及预期验证要求 |
