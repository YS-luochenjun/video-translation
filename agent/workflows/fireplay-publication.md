# Fireplay 上传、绑定及恢复

总入口见 [fireplay-intake](fireplay-intake.md)。

## 就绪、部分提交与unknown

同一成片先完成实际视听审核，再用该版已有观察和证据做发布裁定。已记录的普通瑕疵沿用原影响判断，达到已有停止条件时记录 `best_available` 并继续提交。回传、上传、绑定和超时恢复读取已冻结的成片哈希、归档清单及裁定。成片或审核依据改变、有新增严重发现或有效异议时，处理受影响版本。平台传输超时沿原回执核对实际上传状态，按已有恢复规则处理。

远程主备音频复核均因模型调用故障失败时，按[音频异常交付](../contracts/audio.md#独立配音与转写)使用已生成的完整 TTS 并正式归档、继续回传；不等待模型恢复或强制本地复核。

新需求及驳回返工（包括直接修复旧附件和自定义合成）在代表片扩语种前、实际成片发布审核时执行[新制作与返工的双域审核](../contracts/quality.md#新制作与返工的双域审核)及[标题与转场审核](../contracts/quality-visual.md#标题与转场审核)。驳回返工的声音和画面按[局部返工与素材复用](quality-feedback.md#局部返工与素材复用)处理。实际发现的缺陷按影响优先级、有界返工和既有发布政策处理。

质量通过的完整正式 outputs 直接回传。有限预算、返工次数或能力内已做到最好的完整成品，普通瑕疵也可提交。用同一成片已有的实际视听观察填写 `fireplay-publication-review CODE SPEC`，记录完整翻译、必需配音、可观看判断、缺陷影响和 `best_available` 的停止原因及包内证据。成片哈希和审核依据未变且无新增异议时，沿用该次观察。内部 revise、评分低或普通瑕疵数量不单独阻断。大面积撕裂、无法观看、严重主体损坏、漏译、缺必需配音或有效质量异议仍阻断对应版本。旧普通问题否决可用 `reassess_under_current_policy` 追加裁定并保留原决定。不能重编码伪造新版本来绕过旧判断。模板见 `agent/templates/fireplay-publication-review.json`。共用底片的共同缺陷集中修复，每个语种的配音、译字和排版都需检查。

次要界面切镜残影按[视觉标准](../contracts/quality-visual.md#默认实用视觉标准)审核。符合容差时在 `assessment.defects` 写 `kind:"secondary_ui_cut_residue"`、`severity:"minor"`、`instance_id`、秒数 `interval:[起点,终点]` 和实际观察 `description`。逐项确认 `nonessential_ui`、`momentary_at_cut`、`target_text_present_and_readable`、`no_legible_source_word`、`no_normal_playback_impact` 均为 `true`，在 `assessment.evidence` 引用包内 `final.mp4`。有对应去字观察时，仍按实际填写 `source_text_removed` 和 `visible_coverup`。无可见遮盖的该类残影可走普通瑕疵发布，并保留内部质量结论。

固定提交持续授权及用户原话统一维护于config/fireplay-publication.json.submission_consent，由fireplay-chat、fireplay-status和巡检恢复消息带入。它包括对应需求组共享，不逐成片、批次或需求再问是否上传/共享。调用时附真实授权来源及当前精确成片/组范围，不新增确认表单。宿主明确拒绝或要求本次人工确认时仍须保留真实拒绝，说明具体操作与原因，不换工具绕过；请求人类处理前先核对当前及原负责聊天是否已有人类明确确认相同范围。项目持续授权不冒充宿主批准或成片质量通过。

1. 刷新summary/brief并register，执行material_sharing_departments获取真实可选组。需求deptId可能带od-前缀，选择接口实际返回且匹配需求组的ID。准备spec：`video_index`、`packages:[{video_index,locale,package:"outputs/..."}]`、`sharing_receipt:实际组列表响应`、`authority:{authorization_ref,source_quote,actions:["upload","import","bind"]}`。按[设计师归属规则](../../knowledge/rules/fireplay-designer-attribution-v3.md)读取当前执行人：排除罗晨钧、邹彬，其余人员作为设计师，用当前tool_catalog查requirement_field_options_query，include_members=true、member_ids=真实执行人ID，按next_offset翻页并核对feishuUserId/username；部分/空目录继续查证，不要求用户提供ID。spec附designer_receipt原响应可自动采用已授权真实用户ID归属路径，或使用已核验DID；多人全部填写，无其他人员才可留空。标二创并按下述当前规则追加英文derivative tag，按实际工具预览/执行及权限合同落库并读回，不能把预览当成功。product_tag依据真实标题/描述/原片提炼1至2词，locale使用规范别名。
2. 执行 `fireplay-return CODE SPEC`核验包manifest、源/成片哈希、语种、真实质量和异议。本批只交已合格语种时显式 `partial:true`；其余记pending_locales。通常在批次绑定核验后追加新就绪语种，沿同一return-N.json复用旧upload/import/verify编号，旧bind留binding_history。新spec仅列未提交语种。unknown或未绑定的旧批次保留原包及操作。所有旧包的文件上传均已明确暂缓且无待绑定素材时，可追加其他就绪语种。旧包均已核验绑定或处于文件上传已核验、原入库结果未知的状态，且无未知绑定时，可用 `append_pending_locales:true` 追加未提交语种。沿原批次对账未知入库，先推进并累积绑定已核验语种。未知语种留在pending_locales，对账成功后沿原编号完成核验、绑定。按[全项交付规则](../../knowledge/rules/fireplay-complete-delivery-v3.md)继续所有pending。`fireplay-status` 显示实际原片及语种覆盖和整单校验门禁。`completion_gate.can_close=true` 时按需求状态流程结案。绑定读回已生成整单检查，涵盖全部原片、语种、成片哈希和素材ID。

   用户另行明确同意使用已核验的平台用户ID时，可在本次attribution填`designer_ids`、`identity_route=verified_user_id`及单独的`identity_authorization_ref`。ID须属于当前需求执行人，展示标题的DID仍按下述真实映射填写。批量入库回执核验后，用默认 `fireplay-dispatch CODE --video N --execute` 合并同一回传批次内已入库、尚未发起归属写入的素材，一次 `material_attribution_update` 写入相同的设计师名单和创作类型。只有一项就绪时继续单项写入。批量回执用 `fireplay-receipt CODE 批次ID FILE --video N` 登记，`response` 放原始写回结果，`verification` 放各素材的真实 `material_detail` 响应数组。身份、归属、名称、共享和标签齐全时复用同一次读回。遇部分成功或结果未知，按 `pending_material_ids` 查对应素材，后续可仅用 `verification` 补登记真实读回。已核验项沿用原回执，未核验项保留待处理状态，整批写入只发一次。

   用户明确授权替换一个已核验语种的绑定时，完整且已结算的原片回传可用单包 `partial:true` 和 `repair_revision:{authority:"user",authorization_ref,source_quote,reason,previous_outbox_sha256,replace_material_id}`。归档原回传，仅重开该语种；其他素材和已核验操作原样复用。绑定调用 `requirement_replace_materials` 前核对真实可见的原绑定；读回必须同时确认新版及其余语种仍在、旧版已解绑。保留旧素材库记录。
3. 多语种按[整批回传](#整批回传)派发。`fireplay-dispatch` 加 `--execute` 先登记unknown并准备参数，宿主核对当前工具合同后实际执行一次。用 `fireplay-receipt CODE OPERATION FILE --video N` 按 operation.id 登记回执，批量入库按实际 `item_index` 分项核验。批次部分成功时，失败或缺失项保留unknown并进入待补清单，已核验项继续归属和绑定。补齐后累积绑定并保留前次回执。同一原片的绑定写入须先核对当前在途绑定。未知上传与入库适用[缺项补交](#缺项补交)，未知绑定及其他写入沿原操作对账。不自行补无依据的confirmed参数。仅文件上传unknown且尚未入库时，可由 `fireplay.defer_unknown_upload` 登记用户明确不重传的决定或Agent基于真实超时回执的暂缓观察（authority、authorization_ref、source_quote），保留原unknown操作和全部包/编号，仅继续本批其他语种。暂缓语种留在pending_locales；绑定只含已核验语种，不把部分回传报告为全部完成，也不自动恢复或重发暂缓上传。
4. 已冻结的包沿原上传路线恢复。单个文件或明确需要单项恢复时用普通派发，可用 `--package-index N` 精确选择冻结包。显式 `upload_route: bytes` 使用 `material_r2_upload_from_bytes`，实际 Base64 参数文件不打印。单条、批量和补入库均通过普通 MCP 素材参数入库，提供实际 `shared_dept_id` 及英文标签，省略 `VedioSouce`。网页路线使用普通素材上传。YouTube 上传由 Fireplay 平台协调。

   逐语种检查已审核历史成片的包内素材详情。已有可用 YouTube 链接，且名称、英文标签、共享组、设计师归属和视频资源符合本次提交时，普通派发返回只读 `reuse-N`。宿主执行一次 `material_detail`，以 `{response:实际读回或连接错误}` 登记回执。核对通过后与同批新入库素材一起绑定原素材 ID，沿用其 YouTube 链接。绑定读回使用当前 `delivery` 视图，直绑素材的 YouTube 视频 ID 必须与已审核版本一致。核验通过后按素材首次绑定日期计入本次需求的复用交付。

   详情核对不符或读取失败时，该语种走原 MP4 回传。若平台明确拒绝使用旧素材，用原操作 ID 登记原始拒绝 `response` 和新鲜的 `delivery` 读回 `verification`。只有读回确认未绑定、且能定位到被拒绝的复用素材时，才回退对应语种。后续按派发返回的操作 ID 登记回执。结果未知的绑定沿原操作对账。

5. 普通 MCP 入库有明确逐项成功及真实素材 ID，并且请求已发送正确名称、共享和标签时，执行器复用入库回执。已有完整归属读回时也复用该回执。回执缺失、警告或字段冲突时通过 `material_detail` 补查对应素材，必要时按真实ID修正并重读。绑定使用真实素材ID；在同一需求读回本批素材时同时检查整单覆盖。平台要求选材时展示 selection URL 并等待。绑定后各run写 `external-submission.json` 并引用持久回执。

### 译版关联

每条新入库素材至少带一个实际语言标签，无法辨识语言时带需求已知的国家标签。视频优先按真实配音、字幕或画面文案确定语言。项目的 `fireplay_materials.verify_tags` 会在素材详情读回时拦截缺少目标语言标签的版本。

新译版入库和标签、共享、设计师归属读回通过后，调用 `material_translation_bind`。参数只传至少两个不同的素材 ID，通常是新译版 ID与同一内容任一已有版本 ID。成功状态包括 `created`、`extended` 和 `unchanged`，必须保存 `translation_group_id`、完整 `material_ids`、`added_material_ids` 及原始回执哈希。仅提供完整 YouTube 链接时，若 `material_translation_lookup` 只返回一个组，程序可从该组自动选择一个已核验素材作为锚点。若返回多个组，必须显式指定组或锚点，不能把不同组猜测合并。版本关联成功后，才把新译版作为当前需求的最终素材交付。

若返回 `conflict`，平台整批不写入。保留冲突组及其素材 ID、原始回执和本次请求，状态记为 `manual_review`。不要拆分请求绕过冲突、不要改动原有分组，也不要把当前需求绑定成功误报为译版关联成功。

### 缺项补交

按 `config/fireplay-publication.json.completion` 执行。交付优先于去重。遇 Fireplay 瞬时错误或超时，先按平台反馈短暂退避。用原操作、冻结成片、资源 ID 和需求绑定做一轮有界核对。找到匹配的素材 ID 就沿原回执核验、补绑。已有核验文件而原入库仍未知且确实缺交时，允许承担重复入库风险。每个冻结语种按配置额外单条补入库一次。其他就绪项继续；原响应、批次、既有绑定和补交记录全部保留。

用 `fireplay-receipt` 先保存原始瞬时失败回执。即使命令将其判为失败，仍会保存回执。运行 `fireplay-dispatch CODE --video N --retry-import LOCALE SPEC --execute`。`SPEC.reconciliation` 包含 `original_operation`（原单项 ID）、`resource_id`、`video_sha256`、`checked_at`、`outcome`（`not_found` 或 `inconclusive`）及 `evidence:[{path,sha256}]`（保存的实际资源查询与需求绑定读回）。工具登记后按返回的单项原参数调用 Fireplay，并以新 operation.id 登记回执，再核验归属、标签、共享和绑定。迟到的原批次结果保留在原回执，单独核查出现的重复素材。补交耗尽且仍有缺口时交中控处理。

原回执为 `MCP_R2_VIDEO_HEAD_FAILED` 时，完整 GET 原公开资源并核对冻结成片哈希。在 `reconciliation.resource_get` 记录 `url`、`http_status:200` 和 `video_sha256`，并将实际下载文件纳入 `evidence`。满足其余补入库条件后沿原资源执行一次有界补入库。

文件上传实际超时且缺少 PUT 回执时，先从原操作的 `presign` 记录读取公开资源。完整 GET 返回 HTTP 200 且字节数、SHA256 匹配冻结成片时，沿原 `upload-N` 登记 `transfer`，填写 `http_method:"GET"`、`url`、`http_status`、`completed:true`、`bytes` 和 `sha256`，并带上原尝试号和适用的批次 ID。随后复用该资源入库。GET 返回 404 或核对不明时，沿 `fireplay-retry-upload` 有界补传。已登记预签名资源的尝试须随 `timeout_evidence` 提交 `reconciliation`，其中 `upload_attempt`、`resource_id`、`url` 必须匹配原记录，附实际 GET 的 `checked_at`（含时区）、`http_method`、`http_status`、`completed`，并在读到完整资源时附 `bytes` 和 `sha256`。连接失败时记录 `http_status:null` 和 `completed:false`。历史未登记资源的尝试按原回执恢复。

已保存预签名但在发送 PUT 前中断时，从原执行记录确认当前尝试未发出 PUT，且原执行者已停止。保存含 `upload_attempt`、`resource_id` 和 `put_dispatched:false` 的真实观察。读取同一资源，GET 明确返回 404 后，将观察文件路径作为 `unstarted_put_evidence` 连同 `reconciliation` 提交给 `fireplay-retry-upload`。仅缺少 PUT 回执不能证明未发送。两种恢复共用原授权和补传上限。

自动重传用完后，若核对发现没有可复用资源或入库记录，且用户另行明确授权补传一次，在 `fireplay-retry-upload` 规格中附本次 `authority`（用户原话及新的授权引用）、当前尝试的恢复证据和 `one_time_retry:{code,video_index,locale,video_sha256,attempt}`。只为该冻结成片增加一次尝试，旧尝试与绑定记录继续保留。

正常回传以批次为单位复用已发现的 MCP 工具合同，不逐素材重新查工具定义、需求组或成员目录。需要刷新需求时先取真实 summary；若 UUID 和 updatedAt 均与登记一致，可直接以 `{"summary":实际新响应}` 执行 `fireplay CODE --snapshot FILE`，自动复用原 brief 和附件回执，不更改任何原始时间戳；版本变化才重新读取完整视图。`fireplay-status` 的 `return_context` 显示同需求、同内容、同组及同执行人的共享/成员回执是否可复用；可用时下一批 spec 省略对应 receipt，成员目录超过原有效期仍刷新。保留平台实际预览/确认要求和未知写入恢复，不因减少查询而绕过。平台受理后不等待或追踪 YouTube。

### 整批回传

按原片汇集本次所有待交语种。审核期间并行准备需求组、执行人和命名字段，待各语种实际成片完成审核及发布裁定后，一次登记整批。其余语种仍在正常制作、审核或可继续的局部修复时，继续推进到整批就绪。确有独立阻塞、平台批量限制或明确交付时限时，记录原因，将当前可交语种合成一个批次先提交，其余后续补交。已发起的历史批次沿原操作恢复。

新登记或追加的批次仍有未纳入回传的语种时，`fireplay-return` 的规格须同时填写 `partial:true` 与 `partial_reason`。`partial_reason.kind` 使用 `independent_blocker`、`platform_batch_limit` 或 `delivery_deadline`，`partial_reason.detail` 写清受影响语种、实际阻塞或限制，以及本次需要先交的依据。程序在 `partial_submissions` 保存理由和本次提交、暂留的语种。最后一批补齐所有尚未登记回传的语种时，沿原回传记录追加，继续用 `partial:true` 标记语种子集。已登记批次的重放和原操作恢复沿用既有回执。

常规多语种批次使用 `--batch-presign --execute` 一次申请上传地址，各 MP4 按平台反馈和网络容量并行 PUT 并逐项留回执。待整批传输确认或逐项定位传输异常后，对已确认的文件用 `--batch-import --execute` 一次入库，随后复用同批归属写回和核验结果并统一绑定。只有单项待处理时使用普通派发。遇限流或超时先退避、对账，仅恢复缺项，按实际平台反馈调整后续批次。批量入库回显剥离归属后缀时按冻结的展示名称核验。

本地 MCP `localizer_fireplay` 对应操作为 `batch_presign` 和 `batch_import`，实际派发用 `mode: "execute"`。

同一轮有两个以上未派发的预签名包时，用 `fireplay-dispatch CODE --video N --batch-presign --execute` 一次登记并取得整批 MCP 参数及文件映射。下一批只派发尚未派发的包。按返回的文件名与字节数匹配预签名项。单条和批量预签名均先用每包 `upload-N` 登记 `{upload_attempt, video_sha256, response}`，批量另带 `presign_batch_id`，并用派发文件映射中的 `sha256` 填写 `video_sha256`。`response` 仅提供资源 ID、公开资源 URL 和实际文件映射，临时签名地址只用于传输。收到 `presigned` 回执后才 PUT。重登同一回执时返回 `needs_reconciliation`，传输结果不明则先 GET 原资源。随后沿同一 `upload-N` 提交 `{upload_attempt, transfer}` 及适用的批次 ID，记录 HTTP 状态、完成标记、实际字节数和成片 SHA256，核验通过后该项才可入库。某项超时按[缺项补交](#缺项补交)恢复，同时推进其他已确认项。

需求正文中原有的 YouTube 备注随需求快照保留。入库与交付以 Fireplay 的素材、共享、归属和需求绑定回执为准。

