# Fireplay 命名、标签及平台结案

总入口见 [fireplay-intake](fireplay-intake.md)。

## 上传命名与标签

用户2026-11-18要求后续视频上传采用截图规则，并明确“修改到项目中”。唯一配置源为`config/fireplay-intake.json.publication.upload_metadata`；此规则替代上文及旧知识中的“编号-语言”名称和中文二创tag要求，设计师归属与二创属性继续保留。2026-11-19补充，品类、PID、DID和产品tag等内容如果无法从真实回执中取得，保留为空并继续上传，不能因为元数据查不到而停住制作或提交；语言tag仍以实际目标语种为准，所有已写入的tag必须为英文。

- 素材名作为YouTube标题，按`语言 品类 PID DID 需求编号`用空格分隔。语言采用规范locale；“年月日-编号”直接使用完整需求编号，不另拼日期。多原片仅在末尾需求编号后加`-1`、`-2`区分。
- tag包含规范语言、完整需求编号、可核验的1至2词英文产品名、实际运营PID和每位设计师DID。多个PID或DID分别写为独立标签，保留已核验编号的原始格式。二创额外使用`derivative`标签，平台创作类型仍为`derivative`。需求编号tag始终为原需求编号，不带多原片后缀。
- Agent从真实需求/成员/平台映射取得品类、运营PID和所有设计师DID，保存查询证据；PID保持字符串及前导零，不从需求组名或登录身份猜测，不把飞书用户ID当DID。缺映射时继续查询，仍无法取得时将对应标题字段和tag留空，不填D0/NA，也不阻断上传。
- 新批次在`fireplay-return`前按需求组调用`studio_get_team_info`，把真实响应填入`material_metadata.requester_pid_receipt`。执行器用`requesterIds`匹配`members[].user_id`并读取该成员的`pid`数组。设计师由当前执行人排除罗晨钧、邹彬后确定。真实用户ID归属路径需要先从 Fireplay `tool_catalog` 读取 `designer_did_query` 的合同，再逐位通过 `tool_read` 按姓名查询DID。将响应填入`material_metadata.designer_did_receipts`，由设计师用户ID索引。执行器按`items[].designerId`匹配并读取DID。已核验的`attribution.designer_dids`继续支持命名归属路径。
- PID/DID 可以提前查，默认在首批成片审核后、执行 `fireplay-return` 前取得。先看 `fireplay-status` 的 `return_context`。同需求、同内容、同组、同提出人及同执行人共享已核验回执。`reuse_requester_pid_receipt` 为真时省略 PID 回执，`reusable_designer_did_user_ids` 所列用户省略 DID 回执。后续语种、原片和补交沿用这些回执，只查询缺项。共享范围变化后重新核验。
- 回传准备区分未查询与已查询无结果。适用的查询必须提交真实响应，权限或服务失败可提交真实错误回执。仍无法确认的用户在 `identity_tag_evidence` 中记录缺项，其他已核验编号照常入标签，视频继续提交。提交汇报披露缺项。之后查到真实 DID 时，按已绑定的精确素材 ID 追加缺失标签并逐条读回。单个编号或多个用 `+` 连接的编号写入对应标题字段。平台入库解析使用的 `_D288_#` 后缀用于归属。
- 例如已核验品类GAME、PID07、DID D288与D299时，西语名称为`es GAME 07 D288+D299 SHE-20261118-039-1`，tags为`es`、`Candy Crush`、`SHE-20261118-039`、`derivative`、`07`、`D288`、`D299`。此例的身份值仅为格式演示。
- 标题及本批已登记的标签按上文使用现有官方回执核验，需要补证时读取 `material_detail`。省略的可选字段不参与核验。已发起外部操作的冻结 return 批次继续使用原名称、标签与操作身份恢复，包含 unknown 和部分回传。新批次及尚未发起任何外部操作的批次在准备回传时采用当前规则。

## 平台路由与结案

Fireplay 平台负责 YouTube 上传。网页使用普通素材上传，MCP 只提交素材入库参数。旧 import 为 unknown 但已入库时，恢复原确切 material_id 和保存的响应，交 receipt 继续核验。保留原操作和历史回执。

精确素材ID、源/成片SHA256、字节数和绑定回执共同确认身份；相同名称或相似缩略图不足以判定重复。跨聊天同需求的不同原片不得按名称批量删除、替换或重绑；SHE多聊天实测来源见[七组复盘](../../knowledge/curation/seven-source-review-20261027.json)。

Fireplay 受理后，核验全部素材的入库、共享、名称、标签、归属和需求绑定，再按[提交知识](../../knowledge/rules/fireplay-completion-recovery-v5.md)收尾。报告实际 Fireplay 交付结果。经验按知识技能归纳，保留必要证据、未知费用和质量异议，逐 run 执行 `maintain --close`。
