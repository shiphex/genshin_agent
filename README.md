---
kind: overview
description: "提供剧情agent项目、角色台词构建、RAG基线及开发文档入口。"
---
# 原神剧情分析与解读 agent

## 摘要

项目面向以主角／派蒙身份参与剧情分析和讨论的agent。当前提供冻结Wiki剧情的RAG、离线评测，以及派蒙角色台词构建与训练预览工具；生产角色对话、界面、玩家进度和防剧透尚未实现。技术完成不代表语义或角色扮演效果通过验收。

## 目录

- [使用入口](#使用入口)
- [开发入口](#开发入口)
- [数据与限制](#数据与限制)
- [Dev Note](#dev-note)

## 使用入口

- [角色台词](roleplay/README.md)：从冻结原页重复构建带场景、分支和出处的派蒙台词，预览监督范围。
- [RAG说明](rag/README.md)：语料、检索、本地模型与Hugging Face导出。
- [问题集](rag/eval/README.md)：110题及20题独立事实核验。
- [三题Smoke](rag/eval/smoke/README.md)：模型链路结果、依据与已知问题。
- [当前数据规则](rag/docs/data.md)：基线与独立生成内容。
- [Benchmarks分类索引](Benchmarks/README.md)：按agent_core／agent_story分类评测，support供未来各类复用。
- [研究成果集成](Benchmarks/reviews/rag-integration/README.md)：实验源码、结论报告、来源提交和复现说明；默认检索保持原基线。

## 开发入口

先读[AGENTS](AGENTS.md)和[context](context.md)，再按任务阅读[架构](docs/architecture.md)、[开发流程](docs/development.md)、[文档规范](docs/AGENTS.md)、[术语](docs/terminology.md)和[Agent Notes](.agents/notes/README.md)。

## 数据与限制

RAG基线由[统一清单](rag/catalog.json)维护，旧实验与审阅包已按用户决定淘汰。Git不包含原始快照、角色台词派生产物、语料、模型回答和核验原件；新克隆须独立取得冻结快照。角色台词可按模块说明重建；重跑不能恢复历史回答与人工核验。

[爬虫恢复交接](rag/docs/recovery/crawler_handoff.md)属于独立爬虫项目任务，本项目此次不修改爬虫或接入新版数据。

## Dev Note

无。
