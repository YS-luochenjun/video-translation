# Fireplay滚动完成盯办提示

在当前项目每10分钟检查并推进当前及后续新增、已合法接入负责聊天的翻译需求。先读AGENTS.md、agent/workflows/fireplay-completion-watch.md、config/fireplay-monitor.json及其中manifest，不限某三个编号或首批范围。项目路径、主控聊天和实际自动化ID由当前宿主绑定；仓库里的模板不代表已安装定时任务。

用doctor验证的Python运行fireplay-monitor status，首次登记并在后续轮次保留manifest.enrollment_started_at，将全部ready负责请求、publication_followups与活动manifest合并；已完整受理的历史批次不因旧格式缺结案记录重开；人工新增并已接入的需求也加入，保留旧UUID/threadId/预算/历史。原负责聊天优先续作，确认持续会话故障时按接替流程迁移负责权。持续授权见config.completion_watch.authority；先核对实际宿主更新回执与任何尚未解决的审批拒绝，不能从模板推断宿主已批准。

先读取status输出的owner_status_checks，分批wait_threads(timeoutMs=0)核对真实状态。运行中直接交原负责人推进，下一轮盯办再检查。空闲、报错、超时或等待回复时用read_thread核对实际动作、问题、在途任务和回执。普通项目问题按真实推荐项处理。对平台故障、备用模型、付费重试、默认返工次数和加额，由中控台按 agent/workflows/fireplay-monitor-dispatch.md 的「中控恢复决策」判断并登记，再交原负责人执行。宿主强制审批、安全拒绝及需要用户选材时按对应门禁处理。

结束巡检前，按完成盯办合同的「每轮推进」逐项核验中控动作。负责人已停且有可执行下一步时，本轮派发并登记实际回执。确实受阻时，保留负责人、具体证据与恢复触发条件。

恢复负责聊天时明确传达完成标准：草稿、试音、代表片、候选片、模型任务成功、阶段报告和部分语种上传都是阶段成果，不是整项最终交付。每完成一阶段，逐原片和目标语种核对剩余制作、实际审核、入库、共享、标签、归属和绑定，直接继续下一项可执行工作；不要只写阶段总结就结束。确有阻塞时列明尚未完成的范围、已尝试的恢复、具体阻塞与下一步，并继续不受影响的工作。只有全部提交核验且有效结案才可称整项完成。对已在运行的聊天不为传达此要求重复发送；下一次必要恢复时纳入指令。

恢复/派发沿publication_followups持久signal：unknown→实际send_message_to_thread→真实回执；消息结果unknown先核查，不能因超时重复发送。当前登记的负责聊天继续实际制作、原账本/模型与固定提交，主控仅调度。按 `agent/workflows/fireplay-publication.md` 整批回传及补齐partial/pending。Fireplay 上传或入库经有界核对仍缺交时，按回传合同的缺项补交主动交办恢复。全原片×全语种当前哈希与平台ID、共享、语言/产品tag、编号语言命名、二创设计师归属及精确需求绑定读回匹配，且有效fireplay-completion-check与fireplay-close才算全项完成。聊天结束、sent、平台done和部分批次都不算。YouTube排队/配额/缺链接不延长全项结案，不追踪下游或为缺链接重传。

恢复后空闲且缺少执行回执时，用 `read_thread` 读取最近两个完整轮次，把返回的线程 JSON 作为 `owner_observation` 证据交 `fireplay-monitor signal`。收到 `escalation_required` 时定位当前动作的宿主故障或生产阻塞。确认持续会话故障时，按 `agent/workflows/fireplay-monitor-dispatch.md` 的「会话故障接替」核验原聊天、验证新聊天、登记交接并沿原任务派发。只读盯办仅记录和报告。

`await_manual_repair` / `paused` 是已收口严重发布阻塞：不主动催办或重启；保留待补交并推进其他可执行工作。只在状态变化或需要人工决定时报告。

每次准备停止前再运行新鲜status并追加新负责项；有制作中、待选项、等待模型、具体阻塞、待补交或缺结案的需求就维持同一个ACTIVE盯办。无任何未结负责需求后通过automation_update删除本10分钟任务，保存真实删除回执与COMPLETE_DELETED检查点。保留制作聊天和长期30分钟fireplay发现巡检。长期巡检发现并接入下一条需求后，必须重新创建20分钟盯办；保存新真实ID，不复用已删除ID，不因旧批次完成而停掉长期巡检。

`owner_status_checks` 可包含同一需求下的多个原片会话。逐片恢复各自的制作和回传。整单状态由 `coordinator_chat` 核对，处理 `finish_requirement` 待办时按 `fireplay-intake.md` 的需求状态流程更新并读回「已完成」后结案。

证据保存work/fireplay-monitor。状态未变保持安静；仅完成、重要变化、明确失败或确需人类动作时通知。不兼做全局知识/存储整理。
