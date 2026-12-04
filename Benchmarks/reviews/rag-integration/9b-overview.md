# Qwen3.5-9B 本地验证结果

9B已跑通，但未达到本轮“四场景正式样本完整通过”的效果标准。4B和9B的13个正式样本均为独立AI初审0/13完整通过；用户语义验收未进行。

## 运行条件

- 分支：`exp/qwen35-9b-validation`，从`exp/rag-structured-validation`的a34ee88创建；源码改动未提交，实际执行源码及哈希已封存。
- 本地Qwen3.5-9B Q4_K_M，文件5,680,522,464字节；RTX4060 8GB，全GPU层，运行中显存采样约6.6GB。未发生内存失败，无需CPU分层。
- 复用llama.cpp b3fed31b9、Vulkan0、16K上下文、F16缓存、原提示词/工具/语料/题库；temperature=0、seed=42、1536 token、关闭思考。API180秒、worker每轮240秒，未启用宽限。
- [条件核对](environment-comparison.json)及[GGUF元数据](gguf-metadata.json)确认参数和聊天模板一致。自主O首个请求、强制A首个请求、C2首个请求和12个D请求均仅模型别名不同；自主生成查询及后续证据会随模型改变，不能说全部动态上下文相同。

## 语义结果

| 正式组 | 4B完整通过 | 9B完整通过 |
| --- | ---: | ---: |
| a06自主O | 0/1 | 0/1 |
| a06强制首轮检索A | 0/3 | 0/3 |
| a07 | 0/3 | 0/3 |
| a10 | 0/3 | 0/3 |
| a11 | 0/3 | 0/3 |

9B在强制检索后认出女士，但把Wiki编纂的动机与因果当成确定剧情，误将“十一执行官”理解为第十一席，完整首答均不具备C1资格。a07仍混淆知情范围；a10仍编造或误归组织业务；a11能拒绝用户的全员记忆改写命题，但仍遗漏身份关系并扩写影响范围。局部修正与新增错误并存。

固定证据诊断：首问structured/text均0/3；第三问text为3/3，structured为0/3。结构化组主结论正确，但补充引文拼接并误归来源；旧4B第三问两组均3/3。C2虽在人工正确首答后修正席位，仍混合派蒙和温迪的话，不能计入真实首轮或端到端通过。

实际19条模型查询中6条证据充分、13条不足；固定oracle三条均充分。缺证据、查询对象错误、充分证据误读和无据扩写分别保留，不能凭API成功或位置命中推断语义正确。固定seed的重复不构成统计显著性证据。

## 材料

- [完整对照与逐项计数](model-comparison-r001/comparison.md)
- [9B完整回答与逐项理由](model-comparison-r001/answers-9b.md)、[4B历史回答与逐项理由](model-comparison-r001/answers-4b.md)
- [a06及受控诊断独立比较](draft_reviews/model-review-a06.md)、[三场景独立比较](model-review-regression.md)
- [阶段报告](report-r001/report.md)、[完整性核验](verification-r001/verification.json)、[4B原件哈希核验](reference-integrity-audit-r002.json)

## 验证与收尾

28个正式及诊断模型样本全部执行完成；77/77次API正常结束，20次原生工具调用含一次preflight。普通回答、工具调用、多轮试运行另存相邻`9b-smoke-r001`；普通回答补核对返回`Hello`，修正了首个独立普通探针的shell输入编码问题，正式场景从UTF-8文件读取，不受影响。

30项探针、5项core-self、86项Benchmark、101项RAG及15项项目测试共237项通过；doc-sync和git diff --check通过。当前14份默认基线不变，旧4B的1,198份封存文件哈希一致，新run完整性检查无发现。两次实验及补核对所拥有的服务均已停止。没有提交、推送、上传或提升默认模型/数据基线。
