---
kind: reference
description: "提供 BGE 向量检索、父块对照、融合与存储量化探针的命令和评测口径。"
---
# Embedding 检索探针

## 摘要

在结构化 V2 语料和迁移候选 110 题上比较通用 BM25、两种向量索引和固定融合，随后测量向量存储量化。输出写入独立运行目录，当前检索与基线继续由 catalog 维护。数值和案例见[结果](embedding-results.md)，模型准备和语料长度统计见[Embedding 统计](embedding_profile.md)。

## 目录

- [运行](#运行)
- [索引与排序](#索引与排序)
- [出处核对与偏移](#出处核对与偏移)
- [指标与测量](#指标与测量)
- [离线多K分析](#离线多k分析)
- [向量量化与后续阶段](#向量量化与后续阶段)
- [Dev Note](#dev-note)

## 运行

从仓库根目录准备可选依赖组，首次同步可联网安装 CPU 版 PyTorch，随后离线运行。已有 BGE 模型留在原位置，需保留下载入口的清单。

```powershell
uv --cache-dir .cache/uv sync --locked --group embedding --group bm25 --group benchmark --no-python-downloads --python 3.11
uv --cache-dir .cache/uv run --locked --offline --group embedding --group bm25 --group benchmark --no-python-downloads --python 3.11 python -B rag/scripts/embedding_probe.py --help
```

以下子命令使用上述入口，尖括号中的值替换为实际运行目录。默认模型目录为 `D:\Models\GGUF\bge-small-zh-v1.5`，默认语料为 `rag/data/outputs/corpus/r002/corpus.jsonl`，默认题库为 `rag/data/outputs/prepared/r004/questions.json`，默认原始快照从 catalog 的 `raw_input.path` 获取。新克隆需另备这些本地原件。

```text
build --variant e1
build --variant e2
evaluate --e1-run <E1目录> --e2-run <E2目录>
int8 --e2-run <E2目录> --retrieval-run <检索目录>
report --retrieval-run <检索目录> --int8-run <量化目录>
```

`build` 支持 `--model-dir`、`--corpus` 和 `--raw-root`。 `evaluate` 支持 `--questions` 和 `--bm25-run`，后者默认 `rag/data/outputs/bm25/r009`。 `evaluate` 与 `int8` 的 `--rounds` 必须是正整数，默认 5。 `report` 可通过 `--decisions` 接收案例核对 JSON，并读取其中的 `recommendation` 建议。省略该文件时，报告标记案例待核对。

案例 JSON 保存 `retrieval_manifest_sha256`、`reviewer`、`recommendation`、`reason` 和 `cases`；每例含 `question_id`、`category`、`reason`，可附 `evidence: [{parent_id, quote}]`。报告核对运行身份、题号和父块内连续引文；语义判断与用户验收分开，manifest 的 `review_status` 保持 `not_reviewed`。

各阶段默认分配 `rag/data/outputs/embedding/rNNN`，也可通过 `--output-dir` 指定同用途的新目录。读取前序运行时核验完成状态与产物哈希。指纹不符、校验失败或中断时非零退出，保留该运行的状态与已写明细。运行产物和执行身份留在本地。

## 索引与排序

| 组别 | 检索单位与方法 |
| --- | --- |
| A | 通用 Jieba BM25，沿用 r009 的 Top5。融合使用相同条件重新获取 A 的父块 Top100，并先核对 Top5 顺序。 |
| E1 | 每个原块索引一个向量，超限输入按 512 token 截断。 |
| E2 | 完整输入可容纳时直接索引原块。超长块优先沿结构与句界作无重叠切分，超长对白的后续子块保留原说话者，最终按字符偏移兜底。 |
| H | A 与 E2 各取父块 Top100，用等权 RRF（倒数排名融合）合并，固定 k=60。 |

参考编码使用 BGE Safetensors 权重、CPU FP32、CLS 池化及 L2 归一化。查询使用官方指令 `为这个句子生成表示以用于检索相关文章：`，文档使用标题与正文。512 token 上限计入标题和特殊 token。CPU 线程限制为 PyTorch intra-op 2、inter-op 1、BLAS 2，索引批量 8，在线查询批量 1。

编码方式按[固定版本官方模型说明](https://huggingface.co/BAAI/bge-small-zh-v1.5/blob/7999e1d3359715c523056ef9478215996d62a620/README.md)核对。RRF 的 k=60 采用[原论文](https://cormack.uwaterloo.ca/cormacksigir09-rrf.pdf)固定值；候选深度 100 是本轮预先选择的工程配置，不表示已证明最优。

E2 的正文偏移应恰好覆盖原块。索引子块用来排序，按每个父块的最高子块余弦分数去重后选 TopK。指标和证据均使用完整父块及其原出处。各组固定配置，无参数搜索。

## 出处核对与偏移

每次构建核对语料与原始快照身份，逐个源文件核对 SHA-256，并用 `full_corpus.reconstruct_record` 从冻结原文逐条重建父块展示正文。结果记录在 `raw-verification.jsonl`。 `children.jsonl` 保留索引输入、父块范围及源单位映射。 `parent_ranges` 是父块正文的有序完整划分，标题和重复说话者前缀另外计入编码输入。

| 字段 | 坐标含义 |
| --- | --- |
| `source_slices[].span` | 与 `file`、`pointer` 一起定位冻结原文中的完整 V2 单位，长单位切分后仍保留同一原文范围。 |
| `source_slices[].unit_text_span` | 该单位经清洗后的正文片段，单位文本首字符为 0。 |
| `source_slices[].parent_span` | 同一片段在完整父块展示正文中的位置。 |
| `source_slices[].input_span` | 同一片段在完整子块 `input_text` 中的位置，计入标题、换行和额外重复的说话者。 |

各范围是零基半开字符区间。原文定位使用完整单位的 `span`，切分定位使用清洗后坐标。E1 的 `encoded_body_ranges` 另记右截断后实际编码覆盖的父块正文片段。

## 指标与测量

对齐[来源位置协议](../eval/README.md#检索评测协议-v0)，保留未决与缺失出处的分母。报告 Hit@5、宏 Coverage@5、微 Coverage@5 及逐题增退，并结合原文核对代表案例。来源命中衡量证据定位，本轮未执行 LLM 回答评测。

性能默认对全部 110 题运行 5 轮，每轮每组使用独立进程，奇偶轮翻转组别顺序。单列首次查询、随后 5 题预热及全部题目的稳态分位数。另起工作进程采样资源，该轮查询耗时排除在计时汇总之外。加载分阶段记录，在线查询记录编码、BM25、向量检索和融合耗时。进程重启后文件系统缓存仍可能存在。真实游戏和并行 9B 的资源影响待验证。

质量评测保存并共用查询向量，`results.jsonl` 的耗时不含查询编码；完整在线耗时读取 `performance/`，每次实际编码查询。未超长父块单独核对 E1/E2 输入及向量一致性，截断诊断只标记可能恢复的范围，仍需原文确认论据。构建数据阶段计时不含清单封存，完整运行区间见 manifest。

## 离线多K分析

[E3细粒度对照](embedding-granularity.md)复用本节分类、A/E2排名及查询向量，单独构建256 token文档子块。

[分析入口](../scripts/analyze_embedding_retrieval.py)仅用标准库，复算已有A／E2父块排名的K=5、10、20、50、100，不加载模型、索引或重新检索。核验原运行全部产物哈希、题库／语料身份、两组完整Top100及逐题Top5一致性；不符则失败，不补跑。

```powershell
uv --cache-dir .cache/uv run --locked --offline --no-python-downloads --python 3.11 python -B rag/scripts/analyze_embedding_retrieval.py --retrieval-run rag/data/outputs/embedding/r003 --classifications rag/data/outputs/embedding/r009/classifications.json --reviews rag/data/outputs/embedding/r009/case-reviews.json
```

`--classifications`必需：含schema_version=1、题库及检索manifest的SHA-256、methodology和questions；逐题含question_id、primary_type、tags、reason。类别枚举见脚本，题号必须完整且唯一；主类型互斥，标签重叠。[标注示例](../data/outputs/embedding/r009/classifications.json)

`--reviews`可省略，此时标记案例未核对；提供时须绑定分类指纹并覆盖确定性选择的全部案例和不可达标注。核对引文、原文字段字符范围、父块及文件哈希；原文默认取catalog.raw_input.path，可用`--raw-root`覆盖。抽查不登记用户验收。[核对示例](../data/outputs/embedding/r009/case-reviews.json)

结果按总体、主类型、标签及来源可达性保存多K明细、分母和逐题增退。缺失仍保留分母，不把字段未映射当成整题缺证据。输出沿用embedding新编号，`--output-dir`只接受新目录；写入后失败／中断保留终态，不覆盖历史。

r009的完整报告随Git，含逐题分类及案例原文核对；上述分类／核对JSON与其余运行附件仍需另备本地原件。

## 向量量化与后续阶段

量化阶段只读取完成的 E2 FP32 向量及已编码查询。每向量用最大绝对值 ÷ 127 作比例，舍入取最近偶数，保存对称 INT8。点积使用 int32，按量化后的范数计算余弦。比较存储体积、独立进程常驻内存、检索耗时、Top5 重合与来源位置变化。INT8 的查询耗时另列向量量化步骤，原生 INT8 加速需要另行实测。

`rank-changes.json` 比较两侧父块 Top100；某侧排名为 null 表示未进入该侧候选范围。INT8 的逐题差值键为 `changes_vs_E2_FP32`，不与 A 混用。资源进程保留检索所需的紧凑 ID／行号映射，不常驻完整子块审计文本；文件体积、向量数组与整个进程内存分别报告。

GGUF 留作独立条件阶段。llama.cpp b9837（b3fed31b9）具备 BERT、CLS 池化和直接 q8_0 转换能力，当前 Tokenizer 探针哈希未注册，预期转换器会拒绝。本轮只跑 CPU 参考和向量量化。后续若实际转换确认拒绝，保留失败证据并结束该阶段。修改转换器、升级 llama.cpp 或采用 ONNX 均需另行决策。

## Dev Note

无。
