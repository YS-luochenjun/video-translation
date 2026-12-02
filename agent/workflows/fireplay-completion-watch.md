# Fireplay在制新需求完成盯办

项目已停用 Codex Stop hook。制作聊天按持续执行合同推进，定期完成盯办负责检查真实进度、处理停滞与宿主中断后的恢复。旧会话缓存的 Stop hook 指令可静默退出。

用户要求当前及后续人工新增需求合法接入并开始执行后，每10分钟检查是否全部完成并提交；未完成继续推进，普通项目问题选择实际第一个推荐项。唯一政策及原话在config/fireplay-monitor.json.completion_watch。它独立于永久30分钟新需求巡检，也不复活历史已完成批次的盯办。

## 创建与范围

1. 首次启用时在本地manifest登记enrollment_started_at，后续轮次保留此起点及history；新机器先恢复该检查点。已完整受理的旧批次不因旧格式缺结案文件自动重开，活动manifest内项目及真实未提交项仍逐项核查。用doctor验证的Python运行 `fireplay-monitor status`，读取completion_watch。它从全部实际ready负责请求（含人工接入）、未交付待办和活动manifest生成滚动范围，完整保留已盯办但暂不可见/缺记录/更换状态的项目；缺记录不算完成。未建聊、未确认语种的排队项仍走接入门禁，不伪造制作开始。
2. `ensure_active` 时核对work/fireplay-monitor/monitor-automation-roles-current.json和config指定manifest，并用automation_update查看实际ID。活动盯办只有一个，不限首次三项或固定批次；将新编号/UUID/真实threadId/hostId追加requirements，保留既有项、证据和history，不能覆盖旧范围来宣称全部完成。
3. 没有活动任务才用automation_update创建当前主控聊天的heartbeat，每10分钟、ACTIVE。创建前保存意图；实际回执含ID且读回匹配后才将manifest.status记ACTIVE。结果unknown先核查应用现有任务，不能盲目再建。完成时保存删除回执并记COMPLETE_DELETED，后续发现新需求并真实接入负责聊天时必须重新创建下一轮；新一轮使用新真实ID，不复活旧批次记录。提示词从config指定的项目模板读取，路径和主控聊天由当前宿主绑定。项目不安装cron、不存凭据、不手写宿主调度文件。
4. 宿主自动审批拒绝定时恢复/选择权限时保留原拒绝，不通过长期巡检、另一自动化或原聊天间接执行被拒绝动作。可以采用宿主实际允许的只读盯办：manifest记mode=read_only、followup_approval_required=true，status返回observe_only；只能读状态和报告，不恢复、不发送、不选项。人类重新明确批准且宿主审查通过后才更新为owner_followup；不能因下一轮到了就自动解除此限制。

## 每轮推进

`publication_followups` 中 `action=await_manual_repair`、`signal_state=paused` 表示当前未提交语种全部已有明确发布阻塞且对应现场已本地收口。保留未完成状态和原负责聊天，不自动发送恢复消息、不占用在制名额；未受影响的语种和原片照常执行。人工明确恢复时沿原任务及原账本核对可用资产、剩余次数和空闲名额，不能把本地收口当作平台成功或自动增加返工授权。

1. 先读manifest及原授权、请求/预算/回传/parallel现场，读取status返回的owner_status_checks，分批用wait_threads(timeoutMs=0，最多8个)保存每个负责聊天的真实状态及cursor。旧manifest中的owner_running只表示历史观察，不能证明当前仍在制作。运行中不重复发送。`notLoaded`、缺少本轮状态或仅有旧游标时，用`read_thread`补取当前状态。发现需要关注、空闲、报错或原聊天结束但仍有缺项时，读取当前实际问题、选项、在途任务、未知费用及具体阻塞。
2. 普通项目提问在已授权范围内采用实际显示的第一个推荐选项，保存问题、选项、依据及真实回执。超时、重复故障、备用模型、额外返工及付费例外由中控台按[中控恢复决策](fireplay-monitor-dispatch.md#中控恢复决策)核实并登记，随后交原负责人执行。宿主强制审批或安全拒绝、扩大需求范围和必须由用户处理的选材沿对应门禁。
3. 无具体阻塞但停滞时沿原threadId恢复，按publication_followups的持久signal先unknown再实际发送、登记真实回执；unknown先对账。真实运行中只续租。重派次数耗尽且核实会话空闲或报错时，立即显示 `escalation_required`，由工作台排查这轮有没有真实工具调用、在途操作或具体质量/预算/审批缺口，并继续其他可执行项。租约及重派上限沿原配置。
   恢复消息给出当前阶段和第一个实际动作，完整政策按项目入口读取。下次正常盯办核对实际工具回执或产物，区分状态查询、实际制作及空轮。确认原聊天持续无法执行必要工具时，可按[会话故障接替](fireplay-monitor-dispatch.md#会话故障接替)建聊并迁移负责权。定时任务处于只读模式时仅记录和报告。
4. 当前登记的负责聊天继续实际制作/模型/费用/固定提交，主控负责调度。按[整批回传](fireplay-publication.md#整批回传)汇集同一原片的待交语种，现有partial/pending持续补齐。保持原位替换、逐版首尾音频、每需求共享池及单原片单写入者门禁。按[固定回传](fireplay-publication.md)实查入库、共享、名称、英文标签、设计师归属和需求绑定。
5. 巡检收尾前，逐个未结原片核对本轮动作和下一次复查依据。发现负责人已停且存在可执行工作时，本轮通过持久signal向现有负责人派发明确的首个动作，登记实际发送回执，并即时核验启动状态。负责人继续制作或回传，工作台在下轮复核工具、产物或平台回执。遇到超时、次数上限或部分交付，先决定恢复动作并交办仍可推进的范围。Fireplay 上传或入库经有界核对仍缺交时，按[缺项补交](fireplay-publication.md#缺项补交)主动交办恢复。确无可执行动作时，记录实际阻塞证据、待办负责人和可触发恢复的条件。运行中保留当前负责人和下轮复查安排，避免重复派发。

## 结案与停止

每项须有全部当前原片×全部语言实际哈希/平台ID/共享/标签/命名/归属/绑定读回，且当前fireplay-completion-check有效并fireplay-close。`completion_watch`计划核对当前content_version、UUID、绑定、completion-check及closure文件哈希；聊天idle/结束、消息sent、平台done、单批成功或临时不可见都不算全项完成。需要重新平台读回时按固定提交合同执行，不以旧摘要代替。

每轮都重新发现新增负责项并合并manifest；待付费结果、待选项、被阻塞、部分提交、已绑定但缺有效结案都属于未完成。“聊天目前不在运行”不等于没有待办。只有所有manifest范围项均核验结案且新鲜status没有新增未结负责项才返回delete_completion_watch，宿主再次核对实际范围未新增后通过automation_update删除**manifest内该ID**并保存真实回执。保留制作聊天、原预算、历史和unknown，永久fireplay仍ACTIVE。YouTube配额不足、未建任务或缺链接不延长结案，不跟踪下游或为缺链接重传。

同一 UUID 和需求编号上，平台较新的驳回状态优先于旧收件快照。驳回的原单退出自动制作和补交范围，已有绑定及结案回执继续保留。新返工单按自身授权和编号推进，依照[局部返工与素材复用](quality-feedback.md#局部返工与素材复用)选择可保留的素材。

每轮证据保存到work/fireplay-monitor；仅新增接入、全部完成、明确失败或需要人类输入时通知，同一旧阻塞保持安静。不得兼做全局知识或存储清理。

迁移安装与私有状态恢复见[换机器部署](../../docs/migration.md#fireplay滚动盯办迁移)。Git携带规则、模板与测试；应用自动化ID、真实聊天、预算、派发回执和检查点通过可信私有迁移单独恢复，缺记录先核查，不能重建预算或重复制作。
