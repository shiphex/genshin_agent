---
kind: reference
description: "定义E2/E3细粒度切块对照、冻结判据、复用校验和原文核对方式。"
---
# Embedding 细粒度切块探针

## 摘要

在[原探针](embedding.md)的相同模型、语料和110题上，仅将文档预算从512改为256 token。复用A/E2排名及查询向量，不重跑BM25、不重建E2、不修改正式默认检索。结果归入[结果页](embedding-results.md)。

## 目录

- [运行与复用](#运行与复用)
- [评价与核对](#评价与核对)
- [资源与判据](#资源与判据)
- [验证与产物](#验证与产物)
- [Dev Note](#dev-note)

## 运行与复用

依赖准备沿用原探针。从仓库根目录运行；以下占位值替换为实际新产物路径：

```powershell
uv --cache-dir .cache/uv run --locked --offline --group embedding --group bm25 --group benchmark --no-python-downloads --python 3.11 python -B rag/scripts/embedding_probe.py build --variant e3 --reuse-e2-run rag/data/outputs/embedding/r002
uv --cache-dir .cache/uv run --locked --offline --group embedding --group bm25 --group benchmark --no-python-downloads --python 3.11 python -B rag/scripts/embedding_probe.py compare-granularity --e2-run rag/data/outputs/embedding/r002 --e3-run <E3目录> --reference-run rag/data/outputs/embedding/r003 --analysis-run rag/data/outputs/embedding/r009 --rounds 5
uv --cache-dir .cache/uv run --locked --offline --no-python-downloads --python 3.11 python -B rag/scripts/embedding_probe.py report-granularity --comparison-run <对照目录> --reviews <核对JSON>
```

E3处理全部父块，输入含特殊token后不超过256的父块仍保持整块。沿用结构／段落／句界及偏移兜底，标题与必要说话者前缀计入预算；无重叠、不跨父块拼接。模型和Tokenizer仍支持512 token，查询编码不改。

`compare-granularity`只接受`--rounds 5`；非5在读取运行前抛出`ValueError`。

`--reuse-e2-run`仅支持E3，可省略以从零编码。复用要求原运行完成且产物哈希合法，语料、完整encoder身份、文本、token IDs指纹、输入键和向量行契约一致。复制向量记录源行号，未匹配项正常编码；身份异常失败，不静默换输入。不建立通用缓存。

## 评价与核对

对照入口复算并核对r009完整汇总，分类字节保留。评价K=5、10、20、50、100；沿用来源位置协议、445个分母及两处已知缺口。排名只在Top100内比较，范围外记null；辅助标签重叠，不能相加。

执行前协议由`embedding_granularity.PROTOCOL`维护。E3保存protocol.json和协议指纹；r010另封存执行前的proposed Note原件。固定核对013、049、065、072、100、109、027；每主类型各选最大改善、退化、同覆盖异来源，优先K=5再20、100，按绝对归一化Coverage差及题号选择。题号去重、合并所选K，最多22题。

核对JSON绑定comparison_manifest_sha256、classifications_sha256和protocol_sha256，声明AI作者及独立性限制。逐题覆盖原criteria，记录E2/E3的supported、partial、absent或conflicting及理由；另记完整父块、获胜子块、上下文判断及原文引文范围。报告校验文件哈希、出处及连续引文，不替代语义判断或用户验收。最终回答正确性不在本轮范围。

## 资源与判据

质量门槛：Top5宏Coverage增加至少5个百分点且Hit不降；因果和综合均不退化，至少一组增加5个百分点；确认真实论据改善。配对题目bootstrap固定10,000次、种子20261203，95%区间单独解释，不作总体泛化保证。

资源预算：向量文件≤E2两倍，完整在线P95≤1.25倍，查询前USS中位数增量≤256MiB。五轮成对独立进程、交替组别，首次与五题预热分列，资源采样另起一轮；逐轮跨P95预算标不确定。这是研究筛选预算，不是CI性能门禁或产品承诺。

满足质量、资源及论据条件给方案一，进入后续独立回答验证；有真实局部收益但不足以支持整体接入给方案二；无实际论据收益给方案三，结束当前探针。结论仅限当前配置。复用构建耗时不等于从零构建耗时，单快照不能预测42天版本增长。

## 验证与产物

遵循[独立输出规则](data.md)：构建、对照、报告分别分配新embedding/rNNN，支持`--output-dir`且拒绝覆盖；失败／中断保留编号和状态。输入、实际源码、模型及产物保留指纹。

构建保存子块映射、向量、复用行号、原文复原及资源明细。对照保存排名、逐题多K指标、三类父块影响、案例选择和性能；报告保存case-reviews.json、decision.json、impact-summary.json与report.md。用户授权将最终r018/report.md按白名单纳入Git；其余附件仅保留本地，不提升基线。

测试入口为`rag.tests.test_embedding_granularity`及现有chunking、probe、analysis测试；交付前按[RAG验证](../README.md#数据获取与验证)检查全套测试和基线，并运行项目doc-sync。历史运行按其封存源码解释。

## Dev Note

无。
