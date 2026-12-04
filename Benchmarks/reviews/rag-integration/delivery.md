---
kind: reference
description: "记录集成本机验证与交给用户手动执行的PR和Release说明。"
---
# 集成交付

## 摘要

首次交付只完成本地集成及验证；后续用户反馈的PR检查与修复见下文。分支合并、PR和Release继续由用户操作。完整数值与命令见[验证记录](validation.json)，固定来源见[台账](sources.json)。

## 目录

- [验证记录](#验证记录)
- [CI权限修复](#ci权限修复)
- [CI检出指纹修复](#ci检出指纹修复)
- [开发线PR](#开发线pr)
- [正式线PR](#正式线pr)
- [Release草稿](#release草稿)
- [Dev Note](#dev-note)

## 验证记录

首次集成提交a565f23，Windows、Python3.11，根uv锁定环境离线运行：

| 检查 | 结果 |
| --- | --- |
| 项目检查器／RAG／Benchmark | 16／239／89项；RAG含1项HF可选依赖跳过 |
| Core-self／Core-sdk／A06／结构化及9B探针 | 5／6／26／30项，全部通过 |
| 合计 | 411项，410通过、1跳过；BM25、Embedding、SDK依赖已安装 |
| current-003 | 14份基线指纹通过 |
| 默认行为对照 | 22,822片段上110题及三题Smoke排名、分数、RAG消息、假模型HTTP载荷与工具证据均与fa31e46一致 |
| 依赖隔离 | 默认路径未导入Jieba、NumPy、Torch或LangChain |
| Core统计复算 | 三份JSON与原分支脚本输出逐项一致 |
| 原件与分支 | 56项迁入资产原哈希核对；仅7项工具／导航作登记调整，原分支头不变 |

文档同步、暂存差异格式、鉴权模式扫描、56项资产与工具的暂存哈希以及忽略规则检查均通过；未发现大型附件误入暂存。原字节报告的FROZEN提示及本地数据LOCAL提示是明确的未验证范围，不代表外部附件已可访问。HF跳过项需安装hf组另行验证；本次未改HF导出实现。

首次集成未运行真实模型或新性能实验，未验证Linux、远端CI、最终dev独立审阅及用户语义验收。日志保留本地`.cache/research-integration/`，Git只跟踪摘要和机器验证记录。

## CI权限修复

用户反馈Ubuntu CI的239项RAG检查中dry-run测试失败（17项跳过）。原因是夹具用touch创建文件但没有Unix执行位，shutil.which按真实权限拒绝；Windows本机不会触发同一失败。WSL Ubuntu Python3.12已在修改前复现相同断言。

修复只为正例夹具设置用户执行位，并增加POSIX无执行权限文件的拒绝用例；启动器实现和Windows配置不改。Windows Python3.11的240项RAG检查通过，2项跳过为HF依赖与POSIX权限用例；WSL Ubuntu Python3.12的240项通过，17项可选依赖跳过。最终运行和产品验收目标为Windows，本次Linux验证只覆盖RAG测试；远端Python3.11 CI仍待新提交复查。

## CI检出指纹修复

用户随后报告Benchmark的89项测试中场景加载错误及list失败。真实Linux新检出57a77a9已复现同样的两个失败：本机CRLF输入符合catalog，但Git原先存为LF；先前WSL直接读取Windows工作区，没有覆盖这层转换。

14e3f7a增加精确Git属性及双换行设置回归，69dca3c显式重新建立三份输入索引、存入原始CRLF字节。三份输入内容、版本、catalog和场景指纹均未改；忽略行尾差异后与57a77a9无正文差异。未放宽校验或修改运行时读取规则。

在不含本地语料、缓存或私有配置的独立Git检出中，16项项目检查、241项RAG、89项Benchmark及5／6／26／30项保留探针均无失败，文档检查通过。Windows Python3.11共413项、2跳过；WSL Ubuntu Python3.12共413项、15项可选依赖跳过。三份检出输入的字节与catalog一致；本地14份完整基线亦通过。日志位于`.cache/research-integration/ci-checkout-followup/`，远端Python3.11 CI仍待推送后检查。

## 开发线PR

源：`integration/rag-research-closeout`；目标：`dev/v0.2`。

用户已反馈该PR的CI失败；将修复提交推送至同一分支，等待新的CI结果通过后再合并：

```powershell
git push -u origin integration/rag-research-closeout
```

标题：整合RAG实验成果与评测基础设施，保持默认运行基线

描述：收尾结构化RAG、9B、BM25和Embedding研究，保留实现、测试、Trace与分析工具、技术决策及复现说明。Embedding祖先链保留完整合并历史，关联Core及验证链选择性迁入；原分支和大型附件不清理。默认current-003与LexicalIndex不变，实验不自动启用，V2构建仅生成候选。具体验证见本页，资产分类及固定来源见同目录说明和台账。

## 正式线PR

源：`dev/v0.2`；目标：`main`。

标题：将RAG研究成果与公共评测基础设施晋升至main

描述：将开发线已集成的研究资产、工具、测试及结论纳入正式仓库。默认语料和词面检索继续沿用既定基线，实验收益与失败均保留。创建本PR前须核对dev最终提交、完成独立审阅并附CI结果；本页的本机验证不等于远端CI或用户语义验收。

## Release草稿

标题：RAG实验成果集成与评测基础设施

描述：本次发布收录Benchmark、Trace及性能统计工具，保留BM25领域词表、Embedding／融合／量化／E3和结构化／9B验证实现、测试、报告与复现说明。默认语料保持current-003，检索保持LexicalIndex，实验通过独立入口使用。局部位置指标收益不等于整体回答质量提升，结构化与9B四场景完整样本未达标。原始快照、向量、权重和完整运行附件须另行取得并备份。版本号、main目标提交、CI及独立审阅记录在用户实际发布前填写。

## Dev Note

无。
