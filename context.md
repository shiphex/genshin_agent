---
kind: context
description: "记录项目当前阶段、模块入口及后续工作边界。"
---
# 项目上下文

## 摘要

更新：2026-12-07。派蒙角色数据构建阶段已通过第三方最终验收，本轮按用户明确授权将feat/paimon-dialogue-dataset归并至dev/v0.3；首轮LoRA实验候选运行见[模块context](roleplay/context.md)，尚未接入训练。RAG研究和Benchmark沿用既有成果，默认语料、检索与题库保持原基线。生产core、角色对话、界面、玩家进度与防剧透尚未实现；main、PR和Release仍由用户手动操作。

## 目录

- [当前入口](#当前入口)
- [状态与边界](#状态与边界)

## 当前入口

- [角色台词构建](roleplay/README.md)、[模块context](roleplay/context.md)：可重复提取脚本、分支结构、出处与监督范围预览。
- [Benchmarks分类索引](Benchmarks/README.md)、[模块context](Benchmarks/context.md)：按任务分类的Core与剧情评测、共享support及根uv环境。
- [研究集成](Benchmarks/reviews/rag-integration/README.md)：成果分类、固定来源、负面结论和复现入口。
- [RAG说明](rag/README.md)、[模块context](rag/context.md)：操作、当前问题和最近验证。
- [Embedding检索探针](rag/docs/embedding.md)、[BM25技术探针](rag/docs/bm25.md)：独立的向量／融合与词面检索对照。
- [catalog](rag/catalog.json)、[基线规则](rag/docs/data.md)：当前资源、来源与新输出。
- [110题与20题核验](rag/eval/README.md)、[三题Smoke](rag/eval/smoke/README.md)：用途和独立验收状态。
- [架构](docs/architecture.md)、[开发流程](docs/development.md)、[文档规范](docs/AGENTS.md)、[术语](docs/terminology.md)与[Agent Notes](.agents/notes/README.md)：按任务阅读。

## 状态与边界

原始快照仍在项目层；RAG完整回答与运行附件保持本地，不能靠Git恢复，授权的6份BM25及r009、r018分析报告随Git。三题Smoke保持原入口，110题的[默认离线评测](rag/README.md#110题检索评测)仍只计算来源定位代理指标；BM25另有12题回答对照及五题收尾。题库、事实核验与模型初审均未因此获得用户逐题验收。
