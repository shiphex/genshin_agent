---
kind: reference
description: "说明派蒙角色台词的重复构建、来源校验、分支读取和训练监督预览。"
---
# 角色台词构建与训练预览

## 摘要

本模块交付可重复运行的提取脚本与训练读取器。读取共享冻结快照，生成保留场景、分支和出处的派蒙角色台词数据；再按有效路径预览多轮监督，正文无需按每次目标重复保存。仅用Python标准库，通过根项目uv运行，不依赖RAG或修改爬虫。

本轮不运行LoRA、不下载模型、不接入tokenizer或训练框架，也不固定训练／验证／测试划分。当前问题与验证见[模块context](context.md)。

## 目录

- [构建与校验](#构建与校验)
- [数据结构与来源](#数据结构与来源)
- [训练预览](#训练预览)
- [验证与限制](#验证与限制)
- [相关入口](#相关入口)
- [Dev Note](#dev-note)

## 构建与校验

从仓库根目录运行；环境准备见[开发说明](../docs/development.md#python环境)。以下以`r001`示例，校验和预览时须替换为`build`返回的实际`output_dir`；失败运行也保留编号：

```powershell
uv --cache-dir .cache/uv run --locked --offline --no-python-downloads --python 3.11 python -B -m roleplay build
uv --cache-dir .cache/uv run --locked --offline --no-python-downloads --python 3.11 python -B -m roleplay verify roleplay/outputs/paimon/r001
```

`build --raw-root`默认指向`data/raw/genshin_wiki_data_20260605_261106`，扫描魔神任务、角色任务（含部族纪闻）和活动任务。任务索引、分类及parsed用于发现候选页和数量对照；`pages`中冻结WikiText是正文、顺序和分支依据。全量候选清单包含缺页、非任务正文、无派蒙及解析未决状态，不能只统计成功页面。

输出默认分配`outputs/paimon/rNNN/`，可用`--output-dir`指定新目录。已存在目录、原始数据内写入及来源错配拒绝；失败产物保留失败状态，不提升任何RAG或角色数据基线。`verify --raw-root`可指定相同快照的新位置，校验以输入身份、哈希和实际内容为准。

## 数据结构与来源

| 产物 | 内容 |
| --- | --- |
| `nodes.jsonl` | 原文节点：对白、当下环境、选项或注释；记录说话人、类型、状态和来源 |
| `scenes.jsonl` | 场景与`flow`；节点ID串联共同前文，嵌套choice保存互斥选项及其独立回应 |
| `pages.jsonl`、`issues.jsonl` | 候选页分类、未决结构、缺失依赖和隔离原因 |
| `summary.json`、`report.md` | 页面、台词、节点质量标记、场景状态、分支与未决数量，明确统计分母 |
| `manifest.json`、`source/` | 输入与产物哈希、配置、数据格式版本、实际执行源码指纹及副本 |

来源保存页面ID、完整标题、快照相对原文件、RFC 6901 Pointer、WikiText哈希及解码字符串的零基半开字符范围`[start,end)`。已解析节点通过显示规则重放正文与说话人；未决节点只核对原位置，不将原始片段冒充已重放正文。没有修订ID时保留空值，不联网补齐。来源性质区分Wiki摘录与注释，不将Wiki记录自动声明为官方事实。

节点`resolved`只表示该节点的结构与显示解析完成，不保证能进入安全预览：前置屏障、场景条件和所选路径仍可能隔离它。`node_quality_flags`统计全库节点标记，一条节点可有多个标记；`scene_statuses`按场景计数，两者不能当作同一分母。纯系列模板属于元信息页，单独分类，不记为正文解析失败。

正文按来源节点保存一次，真实不同位置的相同句子保留位置关系；相同来源引用共用节点。场景和分支只引用ID，不预先展开选项的笛卡尔积。标题和任务简介不自动注入输入，任务描述模板默认待核验，不直接充当当下环境。原始分条保留，连续同角色发言的预览合并可逆，旁白、选项、条件或结构变化打断合并。

下面是`flow`的结构示意，省略场景身份与来源字段；实际ID由原位置稳定生成。共同前文、分支回应、共同后文均通过节点ID引用：

```json
{
  "flow": [
    "node_before",
    {
      "choice_id": "choice_1",
      "options": [
        {"option_id": "option_a", "node_id": "node_option_a", "condition": null, "flow": ["node_reply_a"]},
        {"option_id": "option_b", "node_id": "node_option_b", "condition": null, "flow": ["node_reply_b"]}
      ]
    },
    "node_after"
  ]
}
```

解析限定于已支持的标题、对白、人物对话、剧情容器及明确选择关系。折叠额外对话独立保存；依赖外层分支的额外对话保留条件并暂不预览。明确的空／荧tabber按旅行者条件保存，条件分支的`node_id`为空，不制造玩家选项台词；纯媒体单独登记，其他未知结构隔离。任务、场景、分支和重复关系供后续分组划分使用，不因文本相同就跨情境删除。

## 训练预览

```powershell
uv --cache-dir .cache/uv run --locked --offline --no-python-downloads --python 3.11 python -B -m roleplay preview roleplay/outputs/paimon/r001 --mode scene --seed 0 --traveler 空
uv --cache-dir .cache/uv run --locked --offline --no-python-downloads --python 3.11 python -B -m roleplay preview roleplay/outputs/paimon/r001 --mode single-turn --context-turns 3
```

默认`scene`模式按种子为可用场景选一条有效路径，互斥回应不会串接；遇到屏障前的派蒙正文可作为监督目标。`--traveler 空|荧`默认空，是可修改的探针配置；它贯穿整个预览运行，确保各场景的明确性别条件一致，不构成永久角色身份要求。`single-turn`仅监督当前一次完整发言，`--context-turns`默认最多取三次前置发言组，也用于切段重叠；设为0允许无前文，历史派蒙台词只作上下文。共同前文在不同预览中可能重复，不承诺训练重复率为1.00×。

system仅提供派蒙身份；输入使用公开对白、所选选项和已解析的当下环境。标题、章节或容器指明的内心、场外及未决条件向下继承，先隔离受限场景；路径中的内心、视角切换、未决结构或注释形成屏障，停止该场景后续预览，不删除后继续拼接。已知水平线与折叠边界另分场景。环境与标题判定仍是保守规则，不能当作已完成人工可知范围核验。不添加推断的性格、情绪或价值观标签，不跨场景或向目标前缀加入后文。

`--max-chars`设置包含system、换行和说话人标签的字符预算，不是token预算。切段保留完整发言，重叠历史不重复监督；单个目标过长时报告而不截断，缺少前文时保留标记。`preview --raw-root`与校验命令一样接受快照搬移位置。输出默认写到新的`outputs/preview/rNNN/`，也可指定`--output-dir`；包含`examples.jsonl`、summary、report及带源码副本的manifest，写入失败保留失败状态。

样例的`mask_level`为`character_spans`，`segments`记录节点引用、输入正文区间和是否监督，`supervised_spans`逐节点给出目标在渲染文本中的字符范围。所选选项与访问统计只计入实际输出窗口，目标后的选项不登记为已访问；未访问分支单独报告。`barrier_flag_counts`只统计本次采样路径遇到的首个屏障标记，不代表全库缺口；其后被阻断的内容不再逐项计入。

监督范围只包含派蒙目标正文；system、环境、其他角色、说话人标签和历史重叠不标记。字符区间尚未映射成模型token labels，不能替代chat template、终止符或模型因果注意力验证。后续训练适配应分别验证loss mask和因果可见性，不能只凭mask推断没有后文泄漏。

`validate_example(example, nodes, *, expected_target_node_ids=None)`按源节点重建segment及监督位置，拒绝同句错位。双参数检查内部一致性；生成必传目标集合检查漏标，并核对安全路径全部目标，仅豁免经预算核实的超长发言。

## 验证与限制

```powershell
uv --cache-dir .cache/uv run --locked --offline --no-python-downloads --python 3.11 python -B -m unittest discover -s roleplay/tests -v
```

合成测试不需要快照或模型。真实构建另核对来源重放、输入哈希未变、结构引用和派蒙监督范围；输入或产物损坏应失败。未支持结构必须进入报告，不能从覆盖分母消失。parsed台词数量仅作对照，不证明原页完整恢复；来源、结构、预览检查与用户语义验收分别登记。

HTML注释与`<nowiki>`等长隔离，保留偏移；未闭合时隔离至页末并报告，正文nowiki形成屏障。非剧情章节及子章节不提取，离开其范围后恢复；无章节的剧情容器仍支持。容器内未支持的章节标题隔离整段及派生场景，标题解析失败保持未决；不实现完整MediaWiki解释器。

Git保留源码、测试和本文档，`outputs/`派生数据与报告只保留本地。新克隆须另行提供冻结快照。当前脚本可重建数据，不恢复历史人工核验，也不证明模型已学到派蒙性格或行为倾向。

构建与预览分阶段执行，各自封存实际源码；二者及当前实现不要求相同，应分别核对对应manifest和源码副本，不能用当前文件替代历史执行依据。

## 相关入口

- [项目架构](../docs/architecture.md)：角色数据与RAG的独立职责。
- [模块context](context.md)：最近验证与未决范围。
- [开发流程](../docs/development.md)：检查与交付约定。

## Dev Note

无。
