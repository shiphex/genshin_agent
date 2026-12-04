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

用户反馈Ubuntu CI的题库指纹失败，已在真实Git新检出中复现。根因为Git将冻结输入CRLF转成LF；现按原字节存储三份输入，catalog及题库内容不变。修复后Windows Python3.11新检出413项无失败（2项跳过），WSL Ubuntu Python3.12为413项无失败（15项跳过），Benchmark各89项通过；均不依赖本地语料。

完整记录见[交付记录](reviews/rag-integration/delivery.md)。远端修复后CI、dev独立审阅、main及Release仍待完成。Windows为产品运行平台，Linux本次只验证离线工程工具；不重跑真实模型或性能实验。
