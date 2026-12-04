---
kind: reference
description: "说明 BGE 模型准备、语料长度与重复统计、向量容量估算的命令和口径。"
---
# Embedding 语料统计

## 摘要

统计当前 BM25 V2 语料并附默认基线对照，为 Embedding 切块和容量设计提供数据。只使用 Tokenizer，不生成向量、不接入向量库，也不切换基线。结果是本地派生资料，不能从 Git 恢复。

## 目录

- [准备与运行](#准备与运行)
- [统计口径](#统计口径)
- [容量与增长](#容量与增长)
- [产物与失败](#产物与失败)
- [验证与相关入口](#验证与相关入口)
- [Dev Note](#dev-note)

## 准备与运行

根 uv 环境增加可选 embedding 组；普通 RAG 不依赖该组。首次安装及模型下载需要联网：

```powershell
uv --cache-dir .cache/uv sync --locked --group embedding --no-python-downloads --python 3.11
uv --cache-dir .cache/uv run --locked --group embedding --no-python-downloads --python 3.11 python -B rag/scripts/prepare_embedding_model.py
uv --cache-dir .cache/uv run --locked --offline --group embedding --no-python-downloads --python 3.11 python -B rag/scripts/profile_embedding_corpus.py
```

下载入口读取官方 [BAAI/bge-small-zh-v1.5](https://huggingface.co/BAAI/bge-small-zh-v1.5)，将 revision 解析为固定 commit，保存完整 Safetensors 权重、Tokenizer 和 Pooling 配置至 `D:\Models\GGUF\bge-small-zh-v1.5`。这是 Hugging Face 格式，目录名不表示进行了 GGUF 转换。`--revision` 可固定版本，`--model-dir` 可改位置；已有有效清单时仅校验复用，非空且无清单的目录拒绝混写。

统计完全离线，须先准备模型。默认 `--corpus` 为 corpus/r002，`--baseline-corpus` 从 catalog 获取，`--raw-root` 从 catalog.raw_input 获取，`--model-dir` 与下载入口相同。默认输入核对 BM25 r009 与 catalog 指纹及行数；自定义语料必须保持相应 JSONL 字段及来源定位。V2 来源快照与 raw 名称、来源文件哈希须匹配。

## 统计口径

原料分列全部文件、页面文件、按 page ID 去重页面、parsed 文件及贡献语料的来源文件。旧基线原始快照缺失，不宣称其来源已由当前 raw 验证。

正文 `text` 与索引文本 `title + "\n" + text` 分别统计 Unicode 字符和 token。字符分桶为 0、1–128、129–256、257–512、513–800、801–1024、1025以上；P50/P90/P95/P99/Max 使用 nearest-rank。

Tokenizer 关闭截断和 padding，不加查询指令；token 分含／不含特殊 token，严格大于256和512才计超限。模型适配结论使用含特殊 token 的索引文本。官方模型输入上限须为512，向量维度从 config 读取。按 source_family、knowledge_type、source_version 分组，基线使用 type，缺失标签归 unknown。

正文与索引文本分别统计完全相同和 NFC＋空白折叠的重复；冗余率=(块数−唯一文本数)/块数。重复组保留 ID 和来源，不删除语料或自动合并出处，不检测语义近重复。

## 容量与增长

原始向量字节=块数×维度×元素字节数，展示 float32／float16。负载采用索引文本 UTF-8 字节加除 text/title/content 外字段的紧凑 JSON；content 中重复的结构化正文另列。数据库实际精度支持和存储编码需选库后核验。

`--growth-multipliers` 默认1、2、5、10；`--vector-overheads` 默认0、0.5、1，表示额外开销占原始向量大小的比例；`--replicas` 默认1。合计=副本数×[向量×(1+开销率)+文本与元数据]。完全相同索引文本共享向量另列理论容量。

只有一份 raw 时历史增长无法实测；source_version 仅为标签，旧基线与V2的差异也不是游戏版本增长。容量场景固定平均负载大小，不是增长预测或内存／磁盘实测；不含模型推理内存、构建峰值和查询资源，模型文件体积单列。

## 产物与失败

新结果写 `outputs/embedding_profile/rNNN/`，`--output-dir` 仅接受同用途的新目录。保存 report.md、summary.json、primary-lengths.jsonl、baseline-lengths.jsonl、duplicates.jsonl，以及记录输入／模型／源码哈希、依赖版本、状态和产物哈希的 run_manifest.json。逐块明细保留来源、长度和字节数，可重算分位数与超限比例。

缺少模型、指纹不符、非法记录、重复ID、来源缺失时非零退出，保留 failed 运行；中断保留 interrupted，均不复用编号。统计不会自动下载模型或覆盖已有结果。

## 验证与相关入口

离线合成测试：

```powershell
uv --cache-dir .cache/uv run --locked --offline --no-python-downloads --python 3.11 python -B -m unittest rag.tests.test_embedding_profile -v
```

测试不需要模型或网络；真实统计另需本地语料及模型。数据身份与输出规则见[数据管理](data.md)，BM25索引输入见[技术探针](bm25.md)，最近结果见[模块context](../context.md)。

## Dev Note

无。
