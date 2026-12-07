---
kind: architecture
description: "说明项目当前模块、证据数据流和扩展位置。"
---
# 当前架构

## 摘要

项目面向以主角／派蒙身份参与剧情讨论的 agent（智能体）。当前提供 RAG（检索增强生成）、离线评测及角色台词构建与训练预览，生产角色对话与应用界面尚未实现。模块 README 维护使用方式，模块 context 维护当前问题与验证。

最终运行和产品验收目标为Windows。Ubuntu用于当前CI的工程检查，不代表产品承诺Linux运行支持；跨平台测试结果分别记录。

## 目录

- [模块组成](#模块组成)
- [证据与执行数据流](#证据与执行数据流)
- [边界与扩展](#边界与扩展)
- [相关入口](#相关入口)
- [Dev Note](#dev-note)

## 模块组成

| 部分 | 职责与依赖 |
| --- | --- |
| 项目层 | 项目导航、共同开发约束、统一uv配置与根环境、共享原始快照及公共缓存 |
| [角色台词](../roleplay/README.md) | 独立读取冻结原页，构建带场景、分支与出处的派蒙台词，并按路径预览监督范围；不依赖RAG |
| [RAG 模块](../rag/README.md) | 从冻结 Wiki 快照提取剧情，提供带出处的检索证据及模型对照工具 |
| [题库](../rag/eval/README.md) | 维护110题与20题事实核验；原文准备与模型评测分开 |
| [基线索引](../rag/docs/data.md) | 固定当前资源与指纹，新运行写入独立输出 |
| [Smoke](../rag/eval/smoke/README.md) | 三题模型链路、完整结果与初审依据 |
| [Benchmarks](../Benchmarks/README.md) | 按被测任务分类；agent_core测确定性行为与开销，agent_story用Qwen与既有词面检索测多轮任务 |

RAG 评测通过配置连接已部署的 chat-completions 服务，不自动下载模型或启动服务；独立的[本地模型入口](../rag/docs/local_model.md)由用户显式启动 llama.cpp，并向 RAG 与 Benchmark 提供剔除私有启动字段后的 API 配置。外部爬虫属于独立项目，恢复任务通过既有交接说明传递。

## 证据与执行数据流

角色数据流：共享冻结原页 → 有限结构解析 → 正文节点与场景分支图 → 选择有效路径 → 对话序列与派蒙字符监督范围。parsed和任务索引仅辅助发现与对照，WikiText是正文和分支依据；未知结构隔离。派生产物按独立编号保留，正文存储不逐句复制共同前文。本轮不绑定tokenizer或训练框架，不运行LoRA，也不固定训练／验证／测试划分。

共享冻结快照 → 剧情提取、过滤与切块 → 本地带来源语料 → 词面检索 → 证据和问题组成模型输入 → 回答与调用记录 → 独立语义核验。

新构建使用[结构化V2](../rag/docs/structured_corpus.md)：chunk内保留逐句或逐段关系，text由结构生成供索引使用。统一来源访问器适配新旧记录；显式V2输入共用模型证据转换器，旧格式保留原请求和完整命中。出处迁移与上游异常清单独立生成，不修改raw、正式题库或默认基线；已知快照错配拒绝运行。

语料准备入口是 [prepare_rag_mvp.py](../rag/scripts/prepare_rag_mvp.py)，全量提取由 [full_corpus.py](../rag/scripts/full_corpus.py) 负责；三题检索和模型对照由 [evaluate_rag_mvp.py](../rag/scripts/evaluate_rag_mvp.py) 负责。新增 [evaluate_retrieval.py](../rag/scripts/evaluate_retrieval.py) 直接适配110题 JSON，复用前者的 LexicalIndex 和既有 catalog／运行编号，只计算来源定位代理指标。题库原文准备另由 [prepare_eval.py](../rag/scripts/prepare_eval.py) 执行，JSON 题库仍未接通模型生成评测。

[catalog](../rag/catalog.json) 定位当前基线资源、路径和哈希；[产物管理](../rag/docs/data.md)规定独立生成与基线更新。正式运行的 manifest（元数据清单）记录实际输入、执行参数及源码指纹。公开概要和重新运行均不能恢复历史回答或人工反馈。

## 边界与扩展

Benchmarks只编排场景、统一provider、收集轨迹和评分，不实现agent core。分类自持用例、runner和判定；support供所有分类共享协议、记录和测量，不导入分类实现，薄入口组合报告。独立[probes](../probes/README.md)保留Core候选的工具循环、历史和恢复决策，以及A06、结构化和9B诊断；不接默认链路。RAG实现与catalog只读复用。新运行写入Benchmarks/outputs/分类/用途/运行号，跨分类报告写outputs/reports；旧输出原位只读，RAG eval暂留rag。历史实测、负面结论和来源见[研究集成](../Benchmarks/reviews/rag-integration/README.md)，不等于生产选型或用户验收。

默认词面检索和脚本组合是 MVP 选择。以后接入生产向量检索、数据库、角色 agent 或界面时，先说明新增职责、依赖和兼容影响。

[Embedding统计](../rag/docs/embedding_profile.md)离线读取现有语料及本地BGE Tokenizer，输出长度、重复率与容量场景；独立下载入口准备模型，不生成向量或改变检索数据流。

[BM25探针](../rag/docs/bm25.md)独立复用V2语料与来源位置评测：来源级自动提词→审核后的分词词典与别名关系→版本绑定索引→检索及少量回答对照。词典、语料词汇统计与查询扩展分开，索引变化不替换默认LexicalIndex；Jieba是可选依赖，模型阶段显式使用既有本地启动器。

[Embedding探针](../rag/docs/embedding.md)独立读取V2语料、迁移候选题库及BM25对照。原块经本地CPU编码或先派生子块再编码，返回完整父块用于来源位置评测。向量检索与BM25可融合，已生成向量可进入存储量化对照。索引及运行数据仅存本地，默认词面检索和模型链路由既有入口负责。

原文、Wiki 编纂和模型生成内容的区别贯穿证据流；具体来源字段、过滤行为和命令仍以 RAG README 为维护入口。API 完成、检索覆盖、引用合法性与语义正确性各有验证依据，不由流程完成自动推导。

## 相关入口

- [项目阶段](../context.md)：当前关注点。
- [开发流程](development.md)：如何分析、设计、实施和更新知识。
- [RAG context](../rag/context.md)：当前问题与最近验证。
- [角色台词context](../roleplay/context.md)：构建与训练预览的验证范围。
- [文档规范](AGENTS.md)：信息归属和维护要求。

## Dev Note

无。
