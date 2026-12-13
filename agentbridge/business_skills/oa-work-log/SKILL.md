---
name: oa-work-log
description: 将 OA 已办和已发事项按来源合并、转换为工作日志草稿，校验来源完整性，提供预览或可信卡核对后提交。
---

# OA 事项生成工作日志

1. 从本轮请求确认日期、OA 来源和交付方式。用户只要文字时选 preview，有日期和来源即可生成。用户要求填单或核对填写卡时选 fill，使用用户明示的工时和项目，允许在填写卡内补全的字段留给本人填写。不要猜测或反复询问已给出的信息。

2. 先调用 agentbridge_task_plan_catalog（按 `system` 查一次 `summary` 获取 `catalogRevision`，仅对本轮用到的能力与转换查 `view=detail`；若摘要标记 `requiresSectionedDetail=true`，直接按 `section=input/output/planning` 分节读取，不必先试 `section=all` 或扫描无关目录页），再用当前目录支持的参数与转换提交一个持久计划。fill 将填写准备作为计划终点；从已完成的预览转填单时也使用带来源合同的计划，不从聊天中复制草稿绕过来源绑定。活动计划则沿原任务续办。

3. 按日期查询已办、已发，使用注册合并和日志草稿转换并绑定每个来源；不得用模型复述代替转换输出。

4. 来源不完整或关键查询条件无法表达时停止，不绕过计划直接 prepare。没有实际事项不能把查询操作写成用户工作成果。

5. 填写业务信息、独立授权、内部提交及权威回读由中央处理。Skill 不调用 commit/resume。

6. 登录后沿原任务续办；有活动计划时读取状态，不重复来源或写入。结果未知不重发。

### 已办和已发的计划写法

使用本轮计划目录核实以下能力、转换、输入和输出。提交工具使用 `schema_version: "agentbridge.task-plan.proposal.v2"`。单日日期写入顶层 `constraints.temporal`，使用 `{"kind":"absolute_range","start":"实际日期","end":"实际日期"}`。顶层 `goal` 描述本次用户目标。按用户选定的来源排列 `steps`，每步提供 `stepKey` 和 `kind`。

| stepKey | kind 及名称字段 | 依赖与绑定 |
| --- | --- | --- |
| done、sent | capability 的 `capabilityName` 分别为 `oa.workflow.done.list`、`oa.workflow.sent.list` | 查询条件只使用各自目录支持的参数。 |
| merge | transform 的 `transformName` 为 `merge_work_items.v1` | `dependsOn: ["done","sent"]`，`bindings.sources: {"mode":"many","items":[{"step":"done","pointer":""},{"step":"sent","pointer":""}]}`。 |
| draft | transform 的 `transformName` 为 `work_items_to_log_draft.v2` | `dependsOn: ["merge"]`，`bindings.bundle: {"mode":"single","step":"merge","pointer":""}`。preview 到此结束并原样交付返回的草稿正文。 |
| write（仅 fill） | capability 的 `capabilityName` 为 `taihua.work_log.create.prepare` | `dependsOn: ["draft"]`，`bindings.content: {"mode":"single","step":"draft","pointer":"/draft"}`，`arguments` 使用本轮实际的 `log_date` 及已给出的 `hours` 等字段。 |

只有中央实际返回本人填写卡回执后，才向用户说明卡已生成。未收到卡时如实报告原任务状态。
