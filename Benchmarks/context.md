---
kind: context
description: "记录研究集成、历史模型结论及独立验收边界。"
---
# Benchmark当前状态

## 摘要

更新：2026-12-04。integration/rag-research-closeout保留公共评测框架、Core候选、A06、结构化及9B诊断，均不作为生产Core选型。[研究入口](reviews/rag-integration/README.md)维护来源、报告及复现说明。

## 当前状态与边界

4B及9B的a06/a07/a10/a11完整样本均未达标。9B成功执行与原生工具调用不等于语义正确；固定证据第三问text为3/3，structured为0/3。C2、固定证据呈现及固定seed重复只作诊断，不计端到端提升或统计显著性。原报告与完整本地评估保留，用户语义验收未进行。

Core两路历史执行／协议各9/9，AI初评各6/9，a06共同失败；原性能有顺序偏差，仅作本机描述性比较。[Core入口](reviews/core-probe-20261028/README.md)提供外部证据复算，完整包仍在原分支。

## 最近验证

本轮检查及未验证项统一记录在[交付记录](reviews/rag-integration/delivery.md)。默认题库、语料及原分支保留；后续dev独立审阅、GitHub CI、main和Release尚未执行。真实模型及性能实验不因集成重跑。
