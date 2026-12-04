---
kind: reference
description: "保留Core研究源码、结论及读取外部证据的复算工具。"
---
# Core研究资产

## 摘要

本目录选择性保留`review/core-probe`的结论及分析代码。两套候选位于[probes](../../../probes/README.md)，不代表生产Core选型。原完整评审快照、匿名包和评分仍由原分支`aa57d98`保留，完整本地运行另行备份。[来源台账](../rag-integration/sources.json)区分原字节与集成调整。

## 目录

- [结论](#结论)
- [复算](#复算)
- [重新运行与限制](#重新运行与限制)
- [Dev Note](#dev-note)

## 结论

- [Core及性能比较](evidence/reports/core-probe-comparison-r001/comparison.md)：确定性测试及本机开销。
- [真实Story补测](evidence/reports/core-probe-comparison-r002/comparison.md)：两路执行／协议各9/9，AI初评各6/9，a06共同失败。
- [Core独立审阅](evidence/reports/core-probe-comparison-r002/independent-core-review.md)、[Story独立审阅](evidence/reports/core-probe-comparison-r002/independent-story-review.md)：原实验结论，不代替本次集成审阅或用户验收。

四份报告按原字节保留，其中本机路径、历史发布说明和当时未测状态仅适用于原实验。当前目录不含全部证据，不能运行原`verify_publication.py`或声称已验证完整发布包。

## 复算

先从保留的原分支准备独立只读工作树；新克隆须先取得该分支。以下不下载模型或调用API：

```powershell
git worktree add --detach .cache/core-review-original aa57d98
$evidence = '.cache/core-review-original/Benchmarks/reviews/core-probe-20261028/evidence'
$u = @('--cache-dir','.cache/uv','run','--locked','--group','benchmark','--offline','--no-python-downloads','--python','3.11','python','-B')
uv @u Benchmarks/reviews/core-probe-20261028/scripts/analyze_results.py .cache/core-analysis-NEW --evidence-root $evidence
uv @u Benchmarks/reviews/core-probe-20261028/scripts/analyze_story.py .cache/core-analysis-NEW --evidence-root $evidence
uv @u Benchmarks/reviews/core-probe-20261028/scripts/audit_citation_format.py .cache/core-analysis-NEW --evidence-root $evidence
```

三个脚本仅增加显式证据路径，保留原统计和判定；输出文件排他创建，不覆盖历史结果。数值复算不重新判断自然语言语义。

## 重新运行与限制

使用[统一Benchmark入口](../../README.md)和本目录`inputs/adapters.json`、`inputs/story-api.json`，SDK候选须显式安装`core-sdk`组。真实Story另需对应语料、快照、模型和服务；当前集成不运行模型或性能实验。原候选README保留实现阶段记录，可移植执行示例以本入口为准。

性能原运行顺序存在偏差，仅作本机描述性比较；历史语义初审不登记为用户通过。原分支、运行原件、完整回答及核验资料不清理。

## Dev Note

无。
