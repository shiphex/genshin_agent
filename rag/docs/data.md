---
kind: reference
description: "维护当前基线文件、独立输出和后续更新规则。"
---
# 当前基线与输出管理

## 摘要

[catalog](../catalog.json)的 schema_version=2，当前baseline_id=current-003，保留20题摘要与历史提示词原件，Smoke输入及说明归入eval/smoke；本次迁移未改题目或结果字节，不表示语义或用户验收通过。资源身份、路径、大小及 SHA-256 只有这一份权威登记；不保留旧实验索引、归档映射或重复 manifest。

## 目录

- [基线内容](#基线内容)
- [新输出与更新](#新输出与更新)
- [获取与清理](#获取与清理)
- [Dev Note](#dev-note)

## 基线内容

| 位置 | 内容 |
| --- | --- |
| `data/corpus/` | corpus.jsonl、audit.json、exclusions.jsonl、coverage.md |
| `eval/questions.json` | 110题定义，版本仍为0.5 |
| `eval/review20.json`、`data/review20/result.json` | 固定20题、原文与完整第三方核验原件 |
| `data/review20/summary.md` | 用户提供的第三方摘要与历史提示词记录，保持原字节 |
| `eval/smoke/questions.jsonl` | 历史运行实际处理的前三题，逐行提取 |
| `data/smoke/` | 完整结果、语义初审、冻结原文依据、两个实际执行源码副本 |

`data/` 共11个原件；现行说明在模块 README、eval 与 smoke 文档中维护，第三方历史摘要作为核验记录随结果保留。语料、题库及模型原件迁移时字节不变，管理信息重新登记。Smoke provenance 区分旧12题输入哈希与新三题文件；不声称新文件曾作为当时的输入。旧运行ID仅为原件内的历史身份，不提供路径兼容。

catalog 的 `source_snapshot`、`raw_root` 标识默认语料的历史来源；`raw_input` 登记当前可用原料、ZIP身份与导入状态，V2构建默认选用并封存输入指纹，检索默认仍用旧基线。261106包已按用户范围替换261104目录，内容检查及未决项见[context](../context.md)；原始旧快照仍不常驻。原料包含pages、parsed及上游报告，没有recovery目录，不能将外部报告路径当成本包文件。

新版插入对话后，旧题库与语料的 Pointer 不保证指向原内容。110题445条出处的旧新取值比较为131条不变、310条变化、4条无法解析；20题87条为24条不变、63条变化。这不是题目语义评分。现有语料、题库与回答不变；新版需独立构建、重新定位出处后再验收，不能据文件名相同继承旧核验或基线身份。

## 新输出与更新

新结果写入 `data/outputs/<用途>/rNNN/`，用途为 corpus、prepared、retrieval、model、review、hf、[bm25](bm25.md)、[embedding_profile](embedding_profile.md)或[embedding](embedding.md)。工具自动编号，版本和基线另行管理。已有目录、原始目录、基线及已有运行的嵌套目录拒绝写入，失败／中断编号不复用。BM25和Embedding各阶段独立输出，完成后只读复用。

检索评测 V0 的 results.jsonl 逐题刷新，summary.json 保存指标、分母、计时与完整性，report.md 提供简短说明；manifest 记录输入及执行源码指纹、实际参数、运行环境和终态产物哈希。失败／中断保留已完成题目与不完整汇总，不能当成完整评测。review_status 仍为 not_reviewed；语义覆盖和答案正确性保持未评测。操作和协议分别由[模块说明](../README.md#110题检索评测)与[题库说明](../eval/README.md#检索评测协议-v0)维护。

仅调整简报展示时，保留原执行身份、执行源码、结果、汇总和计时，更新已登记的产物哈希；不将排版调整登记为重新评测。

review用于新的题库核验记录，沿用 `artifact_catalog.reserve_output(root, 'review')` 的目录分配、`seal_inputs` 的输入封存和 `finish_output` 的执行登记；当前没有自动核验runner。用户要求落盘时才生成，执行完成仍保持review_status=not_reviewed，不把外部模型初审登记为用户验收。

构建、原文准备和评测的 run_manifest.json 记录状态、参数、输入哈希、Git commit、source_dirty和执行源码；配置只记指纹，不复制鉴权。V2构建封存parsed、pages、分类名单及来源异常清单的逐文件指纹，完整记录与模型证据分别维护。出处迁移候选写prepared，不更新正式题库；未决项的旧位置不能用于新快照匹配，规则见[结构化说明](structured_corpus.md)。原文准备被手动中断时可能留下running，需人工核对，编号不复用。

HF候选从完成构建导出，manifest的baseline_id=null，origin_baseline_id标原基线；数据卡声明嵌套类型。导出不修改catalog。hf.release_version用于默认基线导出，published_release_version与published_revision登记远端发布，两者可不同。

基线更新是独立操作：明确替换集合，在新输出验证通过后再更新 catalog 的基线身份、路径、哈希及题库版本，完成所有引用核对。失败保持当前基线不变；现有工具没有自动提升基线的接口。不默认保留每次可重建副本，也不在生成成功时升级用户验收状态。

## 获取与清理

`data/`默认忽略；授权的BM25报告与Embedding r009、r018报告按`.gitignore`白名单入Git，其余运行附件仅存本地。新克隆需另备原件才能通过catalog校验。[数据获取与验证](../README.md#数据获取与验证)

用户明确清理运行目录的源码副本时，删除副本及清单中的对应路径，保留已记录的源码哈希与运行身份；不将当前脚本冒充历史执行源码。

本次用户明确淘汰旧题库原型、实验、发布ZIP、Git bundle和整理归档，不另建完整备份。后续清理仍须明确范围；唯一回答、核验与用户反馈不能按临时文件自动删除。临时 HF 导出和原文副本在核验后可移除；保留需要交付的真实模型输出。

## Dev Note

无。
