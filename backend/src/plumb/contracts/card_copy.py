"""Single-source bilingual copy & localization for interactive cards and system templates.

Zero reverse imports and zero ``sqlite3`` dependency: depends strictly on Python stdlib,
``plumb.contracts.i18n``, and ``plumb.contracts.ui_stream``. Never uses ASCII or CJK character
heuristics that could erase dynamic HTTP status codes, retry timers, or non-ASCII punctuation.
"""

from __future__ import annotations

from dataclasses import replace
import re

from plumb.contracts.i18n import is_en, tr
from plumb.contracts.ui_stream import CardAction, PendingInteractionCard

_DIALOGUE_ERR_ZH = '本次回答未完成：'
_DIALOGUE_ERR_EN = 'Reply interrupted before completion: '

_SYSTEM_COPY_PAIRS: tuple[tuple[str, str], ...] = (
    ('本次回复未能完成', 'Reply interrupted before completion'),
    ('需要补充更明确的意图', 'Please clarify your intent'),
    ('开始新的安全研究', 'Start new security research'),
    ('确认后才会执行该操作；下方仍可继续聊天。', 'Action runs only after your confirmation; chat stays open below.'),
    ('需要你补充外部环境或凭据信息', 'External environment or credential info needed'),
    ('当前检查缺少必要外部条件，已暂停重试等待补充。', 'Check paused awaiting required external prerequisite.'),
    ('回答已取消；原消息仍可重试或忽略。', 'Reply cancelled; the original message can still be retried or skipped.'),
    ('回答已输出，但尚未记录完整输入评估；可重试或忽略原消息。', 'Reply emitted without complete input assessment; retry or skip the message.'),
    ('回答执行清理尚未确认。', 'Reply execution cleanup is not yet confirmed.'),
    ('回答等待已取消。', 'Pending reply wait was cancelled.'),
    ('本会话的回复协调器仍在处理输入。', 'The dialogue coordinator for this conversation is still processing input.'),
    ('正在处理本会话明确请求的研究动作。', 'Applying the explicitly requested research action for this conversation.'),
    ('对话协调器在执行启动前中断，本轮未启动；可明确重试原消息。', 'Dialogue coordinator interrupted before launch; retry the original message.'),
    ('对话协调器在执行中断后已确认子进程退出；可明确重试原消息。', 'Dialogue coordinator confirmed subprocess exit after interruption; retry the original message.'),
    ('对话协调器在执行注册前中断，本轮未启动；可明确重试原消息。', 'Dialogue coordinator interrupted before registration; retry the original message.'),
    ('收到较新的输入，旧动作未执行；Lead 将结合最新消息重新判断原请求。', 'Newer input arrived before this action ran; Lead will re-evaluate with your latest message.'),
    ('本轮包含多个研究动作，尚未执行；请明确要先执行哪一项，其余请求仍保留。', 'Multiple research actions were proposed; specify which one to execute first.'),
    ('动作处理进程已退出，执行结果尚未确认；请先查看任务现状，再明确下一步。', 'Action worker exited with unconfirmed outcome; inspect task status before deciding next step.'),
    ('开始研究需要明确的范围和读取授权。', 'Starting research requires an explicit target scope and read authorization.'),
    ('解析后的远程目标与原始输入不一致；请明确研究目录。', 'Resolved remote target differed from input; clarify the target directory.'),
    ('已编辑或撤回的原消息仅保留为历史；请重试当前消息或发送新输入。', 'Edited or withdrawn message is kept as history; retry the current message or send new input.'),
    ('用户明确忽略本条未处理输入。', 'Operator explicitly skipped this unhandled input.'),
    ('研究已结束；补充保留为对话上下文，不会自动进入后续任务。', 'Research has ended; follow-up is retained as conversation context without auto-entering future tasks.'),
    ('当前任务为单专家调试运行，没有自动 Leader 评估；内容仅保存为备注。', 'Single-specialist debug run has no automatic Lead assessment; input saved as note only.'),
    ('会话尚未关联研究任务；输入由对话处理。', 'Conversation has no linked research task yet; handled in dialogue.'),
    ('尚未关联研究任务；补充保留在本会话中。', 'No research task linked yet; follow-up is retained in this conversation.'),
    ('研究已结束或授权已停止；补充仅保留为原任务的对话上下文。', 'Research has ended or authorization stopped; follow-up is retained as conversation context only.'),
    ('历史记录未保存暂停触发来源，无法判断具体入口。', 'Pause trigger source was not recorded in historical ledger.'),
    ('收到对话中的明确暂停请求。', 'Explicit pause requested in conversation.'),
    ('收到 /pause 命令。', 'Received /pause command.'),
    ('收到退出命令；退出前暂停并清理研究。', 'Exit requested; pausing and cleaning up research before exit.'),
    ('主界面收到 Esc 暂停输入。', 'Received Esc pause input.'),
    ('快捷控制栏收到暂停请求。', 'Pause requested from interrupt control bar.'),
    ('收到中断输入（Ctrl-C 或 SIGINT）。', 'Interrupt received (Ctrl-C or SIGINT).'),
    ('收到 Ctrl-D 退出输入；退出前暂停并清理研究。', 'Received Ctrl-D EOF; pausing and cleaning up research before exit.'),
    ('终端输入已关闭；暂停并清理研究。', 'Terminal input closed; pausing and cleaning up research.'),
    ('终端异常退出；暂停并清理研究。', 'Terminal exited unexpectedly; pausing and cleaning up research.'),
    ('终端界面已结束；暂停并清理研究。', 'Terminal session ended; pausing and cleaning up research.'),
    ('终端状态读取异常；暂停并清理研究。', 'Terminal observer error; pausing and cleaning up research.'),
    ('当前宿主正在关闭；暂停其负责的研究。', 'Host shutting down; pausing owned research.'),
    ('协调器中断并暂停在途研究以执行安全清理。', 'Coordinator interrupted; pausing active research for safe cleanup.'),
    ('协调器捕获不可局部隔离的内部异常，触发安全暂停以保护共享状态。', 'Coordinator caught an unisolated internal error; pausing safely.'),
    ('会话执行发生不可局部隔离异常，触发任务暂停并清理在途会话。', 'Unisolated session execution error; pausing task and cleaning up active sessions.'),
    ('Lead 编排发生异常，触发任务暂停并清理在途会话。', 'Lead orchestration error; pausing task and cleaning up active sessions.'),
    ('模型服务商配额已耗尽，自动暂停研究等待配额重置或切换服务商。', 'Model provider quota exhausted; research auto-paused awaiting reset or provider switch.'),
    (
        '本地状态数据库写锁连续繁忙超时，系统已保护性暂停研究；本轮已归档产物与清理回执不受影响，锁释放后执行 /continue 即可无损继续。',
        'Local state DB write lock stayed busy across retries; research was protectively paused with committed records intact. Run /continue to resume.',
    ),
    (
        '本地状态数据库写锁连续繁忙超时，系统已保护性暂停研究；已提交记录完好保留，锁释放后执行 /continue 将在核对准入后从断点继续。',
        'Local state DB write lock stayed busy across retries; research was protectively paused with committed records intact. Run /continue to reverify gates and resume.',
    ),
    ('实验节点命令清理回执未确认，内核自动挂起任务并保留执行归属等待清理核对。', 'Lab cleanup receipt unconfirmed; task suspended awaiting cleanup verification.'),
    ('调用方未提供暂停触发来源。', 'Pause requested without explicit caller source.'),
    ('模型服务商限流恢复中，等待错峰启动。', 'Model provider rate limit recovering; pacing next launch.'),
    ('任务接管恢复；动态研究前需重新检查服务就绪。', 'Task recovered via takeover; service readiness must be reverified before dynamic research.'),
    ('任务暂停；恢复动态研究前需重新检查服务就绪。', 'Task paused; service readiness must be reverified before resuming dynamic research.'),
    ('任务暂停或停止；恢复动态研究前需重新检查服务就绪。', 'Task paused or stopped; service readiness must be reverified before dynamic research.'),
    ('暂停恢复；继续动态研究前需重新检查服务就绪。', 'Resumed from pause; service readiness must be reverified before dynamic research.'),
    ('存储写入连续超时触发保护暂停；恢复动态研究前需重新检查服务就绪。', 'Protective pause on DB write busy; service readiness must be reverified before dynamic research.'),
    ('配额耗尽触发自动暂停；恢复动态研究前需重新检查服务就绪。', 'Auto-paused on quota exhaustion; service readiness must be reverified before dynamic research.'),
    ('本地强制脱离退出；恢复动态研究前需重新检查服务就绪。', 'Local forced detach; service readiness must be reverified before dynamic research.'),
    ('控制面存在高频重规划，进展偏慢。', 'High-frequency control-plane replanning observed; progress is slow.'),
    ('最近存在瞬时故障或重试信号，需要关注稳定性。', 'Recent transient faults or retry signals observed; monitor stability.'),
    ('存在未确认清理项，继续前需先完成清理核对。', 'Unconfirmed cleanup items remain; verify cleanup before continuing.'),
    ('用户明确请求继续后，按原合同重新核对准入。', 'Run /continue to re-evaluate admission under the original contract.'),
    ('按执行归属核对清理回执，确认后重新核对准入。', 'Verify cleanup receipts by execution owner before re-evaluating admission.'),
    ('等待所绑定的上游或精确独审责任结算。', 'Awaiting bound upstream work or independent review settlement.'),
    ('宿主修复当前协议或控制条件，保留原合同与审核责任。', 'Host will resolve control protocol condition while preserving the contract.'),
    ('任务已明确停止；原授权不可复用，需新建有授权的任务。', 'Task was explicitly stopped; start a new authorized task to continue research.'),
    ('先由现有恢复入口核对执行归属与清理；确认后仍需明确请求继续。', 'Reconcile execution ownership and cleanup first, then explicitly run /continue.'),
    (
        '共享实验节点存在归属其他任务的未确认清理，需先核对所属任务的节点清理；确认清理后可明确请求 /continue。',
        'Shared lab node has unconfirmed cleanup owned by another task; reconcile that task first, then run /continue.',
    ),
    (
        '补齐对应条件后可明确请求 /continue；宿主将重新核对授权、材料和清理门。',
        'Resolve the listed conditions and run /continue; host will reverify authorization, materials, and cleanup gates.',
    ),
    ('材料或环境已变化，由前置责任方重新取得绑定观测。', 'Materials or lab state changed; upstream owner must re-acquire bound observations.'),
    ('由前置责任方补齐原工单要求的材料或观测。', 'Upstream owner must supply the materials or observations required by the contract.'),
    ('宿主解除回执指明的条件后，按原合同重新核对准入。', 'Host will clear the refusal condition and re-evaluate admission under the original contract.'),
    ('当前工单尚未完成原验收。', 'Work order has not completed its acceptance contract yet.'),
    (
        '宿主按原材料合同核对可用来源；材料条件变化后重新评估当前工单，不以新工单重置同一故障。',
        'Host will recheck material sources under the original contract once material availability changes.',
    ),
    (
        '由当前研究责任方说明原标准的未决条件与下一步；未执行不算阴性。',
        'Specialist must document open conditions and next steps under the original criteria; unexecuted is never negative.',
    ),
    (
        '本轮已归档产物与外部清理回执均已确认安全；确认恢复卡片或执行 /continue 即可从当前断点继续剩余工单。',
        'Committed research records remain intact; approve the recovery card or run /continue to resume remaining work orders.',
    ),
    (
        '已提交的研究记录完好保留；执行 /continue（或确认恢复卡片）将在核对清理与准入门后从当前断点继续剩余工单。',
        'Committed research records remain intact; run /continue (or approve the recovery card) to reverify cleanup and admission gates and resume remaining work orders.',
    ),
    (
        '模型正常结束轮次但未返回有效结构化输出，自动换新线程重试已耗尽；确认模型服务商状态后可执行 /continue 重试。',
        'Model ended turn with empty structured output and fresh-thread retries were exhausted; verify provider health and run /continue.',
    ),
    (
        '上游模型返回了无法无损修复的损坏 JSON，自动换新线程重试已耗尽；确认模型服务商/网关稳定后可执行 /continue 重试。',
        'Model returned malformed JSON beyond lossless repair and fresh-thread retries were exhausted; verify provider stability and run /continue.',
    ),
    ('核对所列执行归属及清理回执，未知清理保持阻塞。', 'Verify listed execution owners and cleanup receipts; unconfirmed cleanup stays blocked.'),
    ('须先核对所属任务的节点清理；确认清理不会自动继续本任务。', 'Reconcile node cleanup on the owning task first; cleanup does not auto-resume this task.'),
    ('按当前阻塞原因重新核对研究与交付责任；事实快照不解除执行门。', 'Review current blocker and delivery obligations; blocked snapshot does not clear execution gates.'),
    ('宿主修复文件发布并按原来源重试；报告与原 Goal 的验收结论不因此改写。', 'Host will repair file publication and retry from original artifacts without altering Goal verdicts.'),
    ('0day 导出受阻。', '0-day export blocked.'),
    ('核对 0day 导出诊断并按规范路径/来源重跑发布；报告与原 Goal 的验收结论不因此改写。', 'Check 0-day export diagnostics and retry publication; formal report and Goal verdicts remain unchanged.'),
    ('存在未确认的远端实验节点清理回执，任务保持挂起等待清理核对与环境复验。', 'Unconfirmed remote lab cleanup receipts remain; task stays suspended awaiting cleanup verification.'),
    ('任务在存在未解决执行故障时暂停，恢复前需先核对执行与清理状态。', 'Task paused with unresolved execution faults; verify execution and cleanup state before resuming.'),
    ('任务已阻塞，当前工单暂停调度。', 'Task is blocked; scheduling paused for this work order.'),
    ('任务已失败，当前工单停止调度。', 'Task failed; scheduling stopped for this work order.'),
    ('任务已暂停。', 'Task is paused.'),
    ('任务正在暂停并核对清理。', 'Task is pausing and verifying cleanup.'),
    ('任务已停止。', 'Task is stopped.'),
    ('任务正在停止并核对清理。', 'Task is stopping and verifying cleanup.'),
    ('等待交付纠正会话。', 'Awaiting delivery format repair session.'),
    ('交付纠正会话正在执行。', 'Delivery format repair session is running.'),
    ('交付纠正会话尚待结算，等待核对执行与清理状态。', 'Delivery format repair session awaits settlement and cleanup check.'),
    ('机械检查已通过，等待独立审核。', 'Mechanical checks passed; awaiting independent review.'),
    ('前置事实已取得；本专家报告仍按原准出验收。', 'Prerequisite facts recorded; specialist report still awaits exit verification.'),
    ('等待 Lead 判断当前输入的影响，或完成对应环境调查/复验的精确准入。', 'Awaiting Lead impact assessment or readiness verification admission.'),
    ('宿主修复协议后按原准入重新评估。', 'host will re-evaluate admission once the protocol condition is resolved.'),
    ('仅做清理核对的恢复不会自动继续研究；清理确认前不能释放执行所有权。继续研究需要另行请求，明确停止的任务不能复用原授权。', 'Cleanup reconciliation alone does not auto-resume research; execution ownership stays locked until cleanup is confirmed. Stopped tasks require a new authorization.'),
    ('当前处于停止与清理阶段；running 记录保留执行所有权，不代表仍在研究。', 'Stopping and verifying cleanup; running records retain execution ownership and do not imply active research.'),
    ('同一实验节点上其他任务的操作清理未确认；本任务的节点调用受阻。', 'Unconfirmed cleanup from another task on the same lab node is blocking node calls for this task.'),
    ('旧操作仍归属于原任务；本任务的工单与会话按自身记录显示，不承担旧操作的清理所有权。', 'Prior operations remain owned by their original task; this task does not assume their cleanup ownership.'),
    ('执行归属或清理结果尚待核对；任务仍按持久状态显示，原记录继续保留执行所有权。', 'Execution ownership or cleanup outcome awaits verification; durable records retain execution ownership.'),
    ('操作或会话清理未确认；任务仍按持久状态显示，等待故障与清理结算；running 记录保留执行所有权。', 'Operation or session cleanup is unconfirmed; awaiting fault and cleanup settlement while running records retain ownership.'),
    ('实验节点命令清理回执未确认。', 'Lab node command cleanup receipt is unconfirmed.'),
    ('执行故障后的清理尚未确认；没有用户停止请求记录。', 'Post-fault cleanup is unconfirmed; no operator stop request was recorded.'),
    ('执行归属或清理结果尚待核对。', 'Execution ownership or cleanup outcome awaits verification.'),
    ('任务已暂停。', 'Task paused.'),
    ('正在暂停；等待在途会话退出。', 'Pausing; waiting for session exit.'),
    ('当前工作区已配置实验节点或外部服务工具，必须使用 --transport app-server（不能使用 --transport exec）。', 'Configured lab/service tools require --transport app-server.'),
    ('当前工作区已配置实验节点或外部服务工具，必须使用 PLUMB_CODEX_TRANSPORT=app-server。', 'Configured lab/service tools require PLUMB_CODEX_TRANSPORT=app-server.'),
    ('PLUMB_CODEX_TRANSPORT 仅支持 exec 或 app-server。', 'PLUMB_CODEX_TRANSPORT must be exec or app-server.'),
    ('原生 Goal 能力探测要求使用 --transport app-server。', 'Native goal probes require --transport app-server.'),
    ('已按 --transport exec 运行；每段回复完成后显示。', 'Running with --transport exec; replies display once each turn finishes.'),
    ('已按 PLUMB_CODEX_TRANSPORT=exec 运行；每段回复完成后显示。', 'Running with PLUMB_CODEX_TRANSPORT=exec; replies display once each turn finishes.'),
    ('当前安装的 Codex CLI 不支持原生多轮 Goal 协议（thread/goal/*）；请升级 Codex CLI（>= 0.166）或在纯本地场景传 --transport exec。', 'Installed Codex CLI does not implement native goal RPCs (thread/goal/*); upgrade Codex CLI (>= 0.166) or pass --transport exec where supported.'),
    ('当前安装的 Codex CLI 在 --strict-config 下拒绝了 -c features.goals=true；请升级 Codex CLI（>= 0.166）以启用原生 Goal 模式。', 'Installed Codex CLI rejected -c features.goals=true under --strict-config; upgrade Codex CLI (>= 0.166) to use native goal execution.'),
    ('检测到 Codex 配置文件（如 ~/.codex/config.toml）包含 --strict-config 不识别的字段或语法错误；请移除未知字段（或使用干净的 CODEX_HOME）后执行 /continue 恢复。', 'Codex configuration (e.g. ~/.codex/config.toml) contains fields or syntax rejected by --strict-config; remove unknown fields or use a clean CODEX_HOME, then run /continue.'),
    ('检测到 codex 启动脚本覆盖了 CODEX_HOME，导致 rollout 写入外部目录；请将包装脚本中的 export CODEX_HOME=... 改为 export CODEX_HOME="${CODEX_HOME:-...}"。', 'Codex launcher script overrode CODEX_HOME and wrote rollout files outside the isolated directory; update export CODEX_HOME=... in the wrapper script to export CODEX_HOME="${CODEX_HOME:-...}".'),
    ('任务已取消。', 'Task cancelled.'),
    ('已请求停止；等待在途会话退出。', 'Operator stop; waiting for session exit.'),
    ('执行清理回执未确认；等待在途会话退出。', 'Execution cleanup is unconfirmed; waiting for session exit.'),
    ('等待调度。', 'Queued for dispatch.'),
    ('等待工作区并发容量。', 'Waiting for workspace concurrency capacity.'),
    ('等待本任务并发容量。', 'Waiting for per-task concurrency capacity.'),
    ('等待模型服务商并发容量。', 'Waiting for model provider concurrency capacity.'),
    ('输入或运行环境已变化，需重新取得对应观测。', 'Inputs or runtime environment changed; re-acquire the bound observation.'),
    ('等待 Lead 处理新消息；现有专家继续，未解决的输入可重试或忽略。', 'Waiting for Lead to process new messages; active specialists continue.'),
    ('等待目标服务通过实际就绪检查，再开始动态研究。', 'Waiting for target service to pass live readiness verification before dynamic research.'),
    ('等待材料准备完成并确认文件可读取，再开始静态研究。', 'Waiting for material preparation and readable file verification before static research.'),
    ('等待材料准备完成，再制定安装或复用方案。', 'Waiting for material preparation before planning deployment or reuse.'),
    ('等待当前材料重新读取并确认可用，再继续环境准备或安装。', 'Waiting to re-read and verify current materials before continuing lab setup.'),
    ('等待安装或复用方案补齐运行方式、产品要求与环境兼容性检查，再执行部署准备。', 'Waiting for setup plan to complete runtime mode, product requirements, and compatibility checks.'),
    ('等待兼容性准备与实际环境观测确认，再执行安装或复用方案。', 'Waiting for compatibility setup and live environment observations before deployment.'),
    ('等待独立专家核验本次准出条件。', 'Waiting for independent specialist review of exit-gate criteria.'),
    ('等待环境重新通过实际就绪检查。', 'Waiting for lab environment to re-pass live readiness verification.'),
    ('上游材料已接纳，等待宿主装配所需制品后继续原工单。', 'Upstream materials accepted; waiting for host artifact assembly to continue work order.'),
    ('前置事实已取得，待宿主装配结果后继续原工单。', 'Prerequisite facts acquired; waiting for host result assembly to continue work order.'),
    ('远程研究需要在 plumb.json 配置并授权 ECS；不会改查本地副本。', 'Remote research requires an authorized ECS node configured in plumb.json; local copies will not be inspected instead.'),
)
_EXACT_TO_EN = {zh: en for zh, en in _SYSTEM_COPY_PAIRS} | {en: en for _zh, en in _SYSTEM_COPY_PAIRS}
_EXACT_TO_ZH = {en: zh for zh, en in _SYSTEM_COPY_PAIRS} | {zh: zh for zh, _en in _SYSTEM_COPY_PAIRS}

_SAVE_FAILURES = (
    ('对话归档保存失败：', 'Failed to save dialogue archive: '),
    ('对话服务商失败回执保存失败：', 'Failed to save dialogue provider failure receipt: '),
    ('对话结果回执保存失败：', 'Failed to save dialogue turn receipt: '),
    ('对话运行态结算保存失败：', 'Failed to save dialogue runtime settlement: '),
    ('本地状态数据库写入瞬时繁忙超时（非目标或协议错误）：', 'Local state DB write lock timed out (transient storage contention, not a target fault): '),
    ('Lead 模型空响应（正常结束但无有效结构化输出）：', 'Lead model returned empty structured output: '),
    ('Lead 模型输出 JSON 损坏且格式修复无法证明语义完整保留：', 'Lead model returned malformed JSON beyond lossless repair: '),
    ('Lead 规划阻塞：', 'Lead planning blocked: '),
    ('任务控制状态：', 'Task control state: '),
    ('任务能力准入受阻：', 'Task capability admission blocked: '),
    ('宿主修复协议后按原准入重新评估。', 'host will re-evaluate admission once the protocol condition is resolved.'),
    ('本地存储写锁繁忙，等待退避后重试：', 'Local DB write lock busy; waiting for backoff retry: '),
    ('模型服务商限流，等待冷却后继续：', 'Model provider rate limited; waiting for cooldown: '),
    ('服务商传输链路中断，等待恢复后继续：', 'Provider transport interrupted; waiting to retry: '),
    ('执行器协议超时，等待退避后重试：', 'Executor protocol timed out; waiting for backoff retry: '),
    ('工具参数校验连续失败，等待退避后新开干净线程重试：', 'Repeated tool argument errors; waiting to retry on a clean thread: '),
    ('启动失败，等待退避后重试：', 'Startup failed; waiting for backoff retry: '),
    ('执行清理回执未确认；等待在途会话退出。 ', 'Execution cleanup is unconfirmed; waiting for session exit. '),
    ('运行摘要保存失败：', 'Failed to record run summary: '),
    ('运行快照保存失败：', 'Failed to save run snapshot: '),
    ('待落库收尾回执写入失败：', 'Failed to persist pending settlement receipt: '),
    ('执行失败：', 'Execution failed: '),
    ('本地状态库写锁持续繁忙，事务未能启动。', 'Repository write lock remained busy; no transaction was started.'),
    ('本地状态库在 COMMIT 阶段持续写忙并已安全回滚（事务未提交）。', 'Repository write lock remained busy during COMMIT and rolled back (transaction_started=True).'),
)
# Only split at a known system suffix. Provider errors can contain their own punctuation.
_SAVE_BOUNDARY = re.compile(
    r'(?:；|; )(?=' + '|'.join(re.escape(p) for pair in _SAVE_FAILURES for p in pair) + ')'
)
_QUOTA_ZH_RE = re.compile(r'^模型服务商 (\S+) 配额已耗尽，熔断至 ([0-9: -]+) 后继续(?:（(.*)）)?。$', re.DOTALL)
_QUOTA_PAUSE_ZH_RE = re.compile(
    r'^模型服务商 \(([^)]+)\) 配额已耗尽，任务已自动暂停（预计重置/可探测时间：([^；]+)；原因：(.*)）。$',
    re.DOTALL,
)
_QUOTA_EN_RE = re.compile(r'^Model provider (\S+) quota exhausted; circuit open until ([0-9: -]+)(?: \((.*)\))?\.$', re.DOTALL)
_COOL_ZH_RE = re.compile(r'^模型服务商 (\S+) 限流，冷却至 ([0-9: -]+) 后继续。$')
_COOL_EN_RE = re.compile(r'^Model provider (\S+) rate limited; cooling down until ([0-9: -]+)\.$')
_PACE_ZH_RE = re.compile(r'^模型服务商 (\S+) 限流恢复中，等待错峰启动。$')
_PACE_EN_RE = re.compile(r'^Model provider (\S+) rate limit recovering; pacing next launch\.$')
_SPIN_ZH_RE = re.compile(r'^Lead 与研究专家会话比偏高（(\d+:\d+)），控制面存在高频重规划。$')
_ZERO_RES_ZH_RE = re.compile(r'^部署已就绪，但非环境研究专家尚未执行（等待未执行工单：(.+)）。$')
_DUP_WAIT_ZH_RE = re.compile(r'^存在重复的未执行等待工单（(.+)）。$')
_EMPTY_WARN_ZH_RE = re.compile(r'^Lead 会话 (\S+) 正常退出但未输出有效结构化内容（空响应）。$')
_MAL_WARN_ZH_RE = re.compile(r'^Lead 会话 (\S+) 输出的 JSON 损坏且格式修复无法证明内容保留。$')
_HIST_WARN_ZH_RE = re.compile(r'^历史规划故障 (\S+) （([^）]+)）已解除。$')
_STATUS_SNAP_ZH_RE = re.compile(r'^当前任务状态为 (\S+)；此快照不授予继续执行权限。$')
_ENV_GATE_RUN_ZH_RE = re.compile(r'^宿主环境或材料准入门满足后自动放行调度（当前门禁：(.+)）。$')
_ENV_GATE_PAUSED_ZH_RE = re.compile(r'^当前任务处于 (\S+) 状态，调度已暂停；执行 /continue 恢复任务并在准入门（(.+)）满足后继续调度。$')
_PEER_NODE_ZH_RE = re.compile(r'^共享实验节点存在归属其他任务（([^）]+)）的未确认清理操作，本任务不承担其清理所有权。$')
_LAB_OP_UNCLEAN_ZH_RE = re.compile(r'^实验节点操作 (\S+) 清理回执未确认。$')
_RES_WAIT_ZH_RE = re.compile(r'^等待共享实验资源：(.+)$')
_TOOL_ARG_SUMMARY_ZH = ' | 上次工具参数报错摘要: '
_TOOL_ARG_SUMMARY_EN = ' | Last tool argument error summary: '


def _translate_zh_regex_template(text: str) -> str | None:
    if m := _QUOTA_ZH_RE.match(text):
        det = f' ({m.group(3)})' if m.group(3) else ''
        return f'Model provider {m.group(1)} quota exhausted; circuit open until {m.group(2)}{det}.'
    if m := _QUOTA_PAUSE_ZH_RE.match(text):
        return (
            f'Model provider ({m.group(1)}) quota exhausted; task auto-paused '
            f'(estimated reset / probe window: {m.group(2)}; reason: {m.group(3)}).'
        )
    if m := _COOL_ZH_RE.match(text):
        return f'Model provider {m.group(1)} rate limited; cooling down until {m.group(2)}.'
    if m := _PACE_ZH_RE.match(text):
        return f'Model provider {m.group(1)} rate limit recovering; pacing next launch.'
    if m := _SPIN_ZH_RE.match(text):
        return f'High Lead-to-specialist session ratio ({m.group(1)}); frequent control-plane replanning.'
    if m := _ZERO_RES_ZH_RE.match(text):
        return f'Lab ready, but non-env research orders have not run yet (waiting: {m.group(1)}).'
    if m := _DUP_WAIT_ZH_RE.match(text):
        return f'Duplicate unexecuted waiting work orders ({m.group(1)}).'
    if m := _EMPTY_WARN_ZH_RE.match(text):
        return f'Lead session {m.group(1)} exited cleanly with empty structured output.'
    if m := _MAL_WARN_ZH_RE.match(text):
        return f'Lead session {m.group(1)} returned malformed JSON beyond lossless repair.'
    if m := _HIST_WARN_ZH_RE.match(text):
        return f'Historical planning fault {m.group(1)} ({m.group(2)}) resolved.'
    if m := _STATUS_SNAP_ZH_RE.match(text):
        return f'Task status is {m.group(1)}; this snapshot does not grant execution authority.'
    if m := _ENV_GATE_RUN_ZH_RE.match(text):
        return f'Host will release scheduling once readiness gate passes (gate: {translate_system_text(m.group(1), lang="en")}).'
    if m := _ENV_GATE_PAUSED_ZH_RE.match(text):
        return f'Task is {m.group(1)} with scheduling paused; run /continue to resume once gate ({translate_system_text(m.group(2), lang="en")}) passes.'
    if m := _PEER_NODE_ZH_RE.match(text):
        return f'Shared lab node has unconfirmed cleanup owned by sibling task ({m.group(1)}); this task does not assume its cleanup ownership.'
    if m := _LAB_OP_UNCLEAN_ZH_RE.match(text):
        return f'Lab node operation {m.group(1)} cleanup receipt is unconfirmed.'
    if m := _RES_WAIT_ZH_RE.match(text):
        return f'Waiting for shared lab resource: {m.group(1)}'
    return None


def _translate_template_text(text: str, *, want_en: bool) -> str | None:
    target_lang = 'en' if want_en else 'zh'
    for pfx in (_DIALOGUE_ERR_ZH, _DIALOGUE_ERR_EN):
        if text.startswith(pfx):
            tail = translate_system_text(text[len(pfx):], lang=target_lang)
            return (_DIALOGUE_ERR_EN if want_en else _DIALOGUE_ERR_ZH) + tail
    for zh, en in _SAVE_FAILURES:
        source, target = (zh, en) if want_en else (en, zh)
        if text.startswith(source):
            tail = text[len(source):]
            return target + (translate_system_text(tail, lang=target_lang) if tail else '')
        if text.startswith(target):
            tail = text[len(target):]
            if tail:
                tr_tail = translate_system_text(tail, lang=target_lang)
                if tr_tail != tail:
                    return target + tr_tail
    if want_en:
        return _translate_zh_regex_template(text)
    if m := _QUOTA_EN_RE.match(text):
        det = f'（{m.group(3)}）' if m.group(3) else ''
        return f'模型服务商 {m.group(1)} 配额已耗尽，熔断至 {m.group(2)} 后继续{det}。'
    if m := _COOL_EN_RE.match(text):
        return f'模型服务商 {m.group(1)} 限流，冷却至 {m.group(2)} 后继续。'
    if m := _PACE_EN_RE.match(text):
        return f'模型服务商 {m.group(1)} 限流恢复中，等待错峰启动。'
    return None


def _translate_one_segment(part: str, *, want_en: bool, table: dict[str, str]) -> str:
    if want_en and _TOOL_ARG_SUMMARY_ZH in part:
        head, tail = part.split(_TOOL_ARG_SUMMARY_ZH, 1)
        return _translate_one_segment(head, want_en=True, table=table) + _TOOL_ARG_SUMMARY_EN + tail
    if not want_en and _TOOL_ARG_SUMMARY_EN in part:
        head, tail = part.split(_TOOL_ARG_SUMMARY_EN, 1)
        return _translate_one_segment(head, want_en=False, table=table) + _TOOL_ARG_SUMMARY_ZH + tail
    hit = table.get(part) or _translate_template_text(part, want_en=want_en)
    if hit:
        return hit
    if want_en and '。 ' in part:
        subparts = part.split('。 ')
        rebuilt = []
        changed = False
        for idx, sub in enumerate(subparts):
            piece = sub + '。' if idx < len(subparts) - 1 else sub
            tr_piece = table.get(piece) or _translate_template_text(piece, want_en=True)
            if tr_piece:
                changed = True
                rebuilt.append(tr_piece)
            else:
                rebuilt.append(piece)
        if changed:
            return ' '.join(rebuilt)
    return part


def translate_system_text(raw: str | None, *, lang: str | None = None) -> str:
    """Translate known Plumb fixed copy while preserving 100% of external errors & punctuation."""
    text = '' if raw is None else str(raw)
    if not text:
        return ''
    want_en = is_en(lang=lang)
    table = _EXACT_TO_EN if want_en else _EXACT_TO_ZH
    separator = '; ' if want_en else '；'
    return separator.join(
        _translate_one_segment(part, want_en=want_en, table=table)
        for part in _SAVE_BOUNDARY.split(text)
    )


def localize_dialogue_error_text(
    text: str,
    *,
    partial_reply_text: str | None = None,
    error_reason: str | None = None,
    lang: str | None = None,
) -> str:
    """Project a ``dialogue_error`` body in current language while keeping streamed partial prefix intact."""
    prefix = tr(_DIALOGUE_ERR_ZH, _DIALOGUE_ERR_EN, lang=lang)
    if error_reason is not None:
        partial = partial_reply_text or ''
        return (partial + '\n\n' if partial else '') + prefix + translate_system_text(error_reason, lang=lang)
    raw = text or ''
    for pfx in (_DIALOGUE_ERR_ZH, _DIALOGUE_ERR_EN):
        if raw.startswith(pfx):
            return prefix + translate_system_text(raw[len(pfx):], lang=lang)
    head, sep, tail = raw.rpartition('\n\n')
    if sep:
        for pfx in (_DIALOGUE_ERR_ZH, _DIALOGUE_ERR_EN):
            if tail.startswith(pfx):
                return head + '\n\n' + prefix + translate_system_text(tail[len(pfx):], lang=lang)
    for pfx in (_DIALOGUE_ERR_ZH, _DIALOGUE_ERR_EN):
        marker = '\n\n' + pfx
        idx = raw.rfind(marker)
        if idx >= 0:
            return raw[:idx] + '\n\n' + prefix + translate_system_text(raw[idx + len(marker):], lang=lang)
    return raw


def _action_name_label(action_name: str) -> str:
    return {
        'start': tr('启动研究', 'Start Research'),
        'continue': tr('继续研究', 'Continue Research'),
        'pause': tr('暂停研究', 'Pause Research'),
        'stop': tr('停止任务', 'Stop Task'),
    }.get(action_name, action_name)


def _localize_action(action: CardAction, *, action_label: str = '') -> CardAction:
    aid = action.action_id
    if aid == 'authorize_confirm':
        lbl = tr('同意并开始研究', 'Authorize & Start')
    elif aid == 'authorize_edit':
        lbl = tr('修改授权目录', 'Edit Read Roots')
    elif aid in ('authorize_cancel', 'dismiss_message'):
        is_skip = action.key == 'd' and not action_label and aid == 'dismiss_message' and action.label in ('跳过这条', 'Skip', '跳过此条')
        lbl = tr('跳过这条', 'Skip') if is_skip else tr('暂不执行', 'Not Now')
    elif aid == 'proposal_apply':
        lbl = tr(f'确认{action_label}', f'Confirm {action_label}')
    elif aid == 'external_input_fill':
        lbl = tr('填写补充信息', 'Supply Input')
    elif aid == 'retry_message':
        lbl = tr('重试回复', 'Retry Reply')
    elif aid == 'resume_pending_reply':
        lbl = tr('继续生成回复', 'Resume Reply')
    elif aid == 'continue_research':
        lbl = tr('继续剩余工单', 'Continue Work Orders')
    elif aid == 'dismiss_task_recovery':
        lbl = tr('稍后手动 /continue', 'Later (/continue)')
    else:
        lbl = action.label
    return replace(action, label=lbl)


def build_authorization_card(
    *,
    card_id: str,
    goal_text: str,
    metadata: dict,
    cancel_action_id: str = 'dismiss_message',
    priority: int = 10,
) -> PendingInteractionCard:
    clean_goal = translate_system_text(goal_text or '') or tr('开始新的安全研究', 'Start new security research')
    return PendingInteractionCard(
        card_id=card_id,
        kind='authorization',
        title=tr('需要你授权读取目录', 'Authorize Local Read Scope'),
        summary=tr(f'Plumb 请求开始研究：{clean_goal}', f'Plumb requests permission to start: {clean_goal}'),
        detail_lines=(
            tr(
                '在你同意前不会读取本地代码，也不会启动测试环境；下方仍可先聊天问清楚。',
                'No local files are read and no lab runs until you approve; you can keep chatting below.',
            ),
        ),
        actions=(
            CardAction('enter', tr('同意并开始研究', 'Authorize & Start'), 'authorize_confirm', primary=True),
            CardAction('e', tr('修改授权目录', 'Edit Read Roots'), 'authorize_edit'),
            CardAction('d', tr('暂不执行', 'Not Now'), cancel_action_id, destructive=True),
        ),
        metadata=metadata,
        priority=priority,
    )


def external_input_form_copy(
    meta: dict,
    *,
    fallback_title: str = '',
    fallback_prompt: str = '',
) -> tuple[str, str]:
    raw_eid = str(meta.get('expert_id') or '').strip()
    expert_id = tr('专家', 'specialist') if raw_eid in ('', '专家', 'specialist') else raw_eid
    title = tr(f'专家需要你补充信息（{expert_id}）', f'Specialist Needs External Input ({expert_id})')
    req_texts = meta.get('req_texts')
    sep = tr('；', '; ')
    if isinstance(req_texts, (list, tuple)):
        items = [translate_system_text(str(x)) for x in req_texts if x]
        prompt = (
            sep.join(items)
            if items
            else tr('需要你补充外部环境或凭据信息', 'External environment or credential info needed')
        )
    else:
        raw_req = str(meta.get('required_input') or fallback_prompt or '')
        prompt = translate_system_text(raw_req) or tr(
            '需要你补充外部环境或凭据信息',
            'External environment or credential info needed',
        )
    return (title or fallback_title), prompt


def build_external_input_card(
    *,
    card_id: str,
    expert_id: str,
    req_texts: tuple[str, ...],
    reason_texts: tuple[str, ...],
    metadata: dict,
    priority: int = 20,
) -> PendingInteractionCard:
    meta = {**metadata, 'expert_id': expert_id, 'req_texts': req_texts, 'reason_texts': reason_texts}
    title, summary = external_input_form_copy(meta)
    sep = tr('；', '; ')
    reasons = [translate_system_text(str(x)) for x in reason_texts if x]
    rsn = (
        sep.join(reasons)
        if reasons
        else tr('当前检查缺少必要外部条件，已暂停重试等待补充。', 'Check paused awaiting required external prerequisite.')
    )
    meta.setdefault('required_input', summary)
    meta.setdefault('reason', rsn)
    return PendingInteractionCard(
        card_id=card_id,
        kind='external_input',
        title=title,
        summary=summary,
        detail_lines=(
            tr(f'原因：{rsn}', f'Reason: {rsn}'),
            tr('填写后将提交给 Plumb 统一评估并安排复查。', 'Submitted input goes to Plumb for assessment & scheduling.'),
        ),
        actions=(CardAction('enter', tr('填写补充信息', 'Supply Input'), 'external_input_fill', primary=True),),
        metadata=meta,
        priority=priority,
    )


def build_proposal_card(
    *,
    card_id: str,
    action_name: str,
    summary_text: str,
    proposal_reason: str,
    metadata: dict,
    priority: int = 30,
) -> PendingInteractionCard:
    action_label = _action_name_label(action_name or 'start')
    detail_text = translate_system_text(proposal_reason) if proposal_reason else tr(
        '确认后才会执行该操作；下方仍可继续聊天。',
        'Action runs only after your confirmation; chat stays open below.',
    )
    return PendingInteractionCard(
        card_id=card_id,
        kind='proposal',
        title=tr(f'等待你确认：{action_label}', f'Approval Needed: {action_label}'),
        summary=summary_text or action_label,
        detail_lines=(detail_text,),
        actions=(
            CardAction('enter', tr(f'确认{action_label}', f'Confirm {action_label}'), 'proposal_apply', primary=True),
            CardAction('d', tr('暂不执行', 'Not Now'), 'dismiss_message', destructive=True),
        ),
        metadata=metadata,
        priority=priority,
    )


def build_reply_issue_card(
    *,
    card_id: str,
    is_failed: bool,
    summary: str,
    reason: str | None,
    metadata: dict,
    priority: int | None = None,
) -> PendingInteractionCard:
    default_reason = (
        tr('本次回复未能完成', 'Reply interrupted before completion')
        if is_failed
        else tr('需要补充更明确的意图', 'Please clarify your intent')
    )
    clean_reason = translate_system_text(reason) if (reason and str(reason).strip()) else default_reason
    return PendingInteractionCard(
        card_id=card_id,
        kind='reply_failure' if is_failed else 'clarification',
        title=tr('上一条消息回复中断', 'Previous Reply Interrupted') if is_failed else tr('这条请求需要再明确一下', 'Clarification Needed'),
        summary=summary,
        detail_lines=(clean_reason,),
        actions=(
            CardAction('enter', tr('重试回复', 'Retry Reply'), 'retry_message', primary=True),
            CardAction('d', tr('跳过这条', 'Skip'), 'dismiss_message', destructive=True),
        ),
        metadata=metadata,
        priority=(40 if is_failed else 45) if priority is None else priority,
    )


def build_reply_resume_card(
    *,
    card_id: str,
    summary: str,
    is_waiting: bool,
    wait_reason: str,
    metadata: dict,
    priority: int = 38,
) -> PendingInteractionCard:
    if is_waiting:
        title = tr('待回复消息已暂停等待', 'Pending Reply Paused (Quota / Capacity Wait)')
        clean_wait = translate_system_text(wait_reason.strip()) if wait_reason and wait_reason.strip() else ''
        detail_lines = (
            *((clean_wait,) if clean_wait else ()),
            tr('配额恢复、扩容或条件就绪后，按回车继续生成回复。', 'Once quota or capacity recovers, press Enter to resume reply.'),
        )
    else:
        title = tr('检测到历史会话未完成的待回复消息', 'Unfinished Reply from Resumed Conversation')
        detail_lines = (
            tr(
                '恢复历史会话时默认只读打开，不会自动触发模型回复；确认后继续回答。',
                'Resumed sessions open read-only without auto-calling the model; confirm to generate reply.',
            ),
        )
    return PendingInteractionCard(
        card_id=card_id,
        kind='reply_resume',
        title=title,
        summary=summary,
        detail_lines=detail_lines,
        actions=(
            CardAction('enter', tr('继续生成回复', 'Resume Reply'), 'resume_pending_reply', primary=True),
            CardAction('d', tr('跳过这条', 'Skip'), 'dismiss_message', destructive=True),
        ),
        metadata=metadata,
        priority=priority,
    )


def _recovery_card_copy(
    reason_code: str,
    *,
    queue_zh: str,
    queue_en: str,
    archived_output_confirmed: bool,
    cleanup_verified: bool,
) -> tuple[str, str]:
    if reason_code in ('repository_busy', 'repository_busy_exhausted'):
        title = tr('本地状态库写入瞬时繁忙 · 可从断点继续', 'Local DB Write Busy · Ready to Resume')
        arch_zh = '本轮输出已落盘归档且已提交记录完整保留' if archived_output_confirmed else '已提交的研究记录完整保留'
        arch_en = (
            'Current turn output is archived on disk and committed records are intact'
            if archived_output_confirmed
            else 'Committed research records remain intact'
        )
        clean_zh = '，已登记清理回执已核实' if cleanup_verified else '，且当前无未确认的已登记清理阻塞'
        clean_en = ', and tracked cleanup receipts are verified' if cleanup_verified else ', with no unconfirmed tracked cleanup blockers'
        return title, tr(f'{arch_zh}{clean_zh}{queue_zh}。', f'{arch_en}{clean_en}{queue_en}.')
    if reason_code == 'provider_quota_exhausted':
        return (
            tr('模型服务商配额冷却已到期 · 可继续研究', 'Provider Quota Cooldown Ready · Resume Research'),
            tr(
                f'配额探测窗口已就绪，可从已提交断点继续推进研究{queue_zh}。',
                f'Quota probe window is ready; resume research from the committed checkpoint{queue_en}.',
            ),
        )
    title = tr('规划轮次遇到模型瞬时输出异常 · 可继续重试', 'Transient Planner Output Fault · Ready to Retry')
    if cleanup_verified:
        return title, tr(
            f'已登记清理回执已核实，可新开干净规划轮次继续推进{queue_zh}。',
            f'Tracked cleanup receipts are verified; start a clean planning turn to continue{queue_en}.',
        )
    return title, tr(
        f'当前无未确认的已登记清理阻塞，可新开干净规划轮次继续推进{queue_zh}。',
        f'No unconfirmed tracked cleanup blockers; start a clean planning turn to continue{queue_en}.',
    )


def build_task_recovery_card(
    *,
    card_id: str,
    reason_code: str,
    pending_count: int = 0,
    waiting_count: int = 0,
    archived_output_confirmed: bool = False,
    cleanup_status: str = 'unknown',
    metadata: dict,
    priority: int = 25,
) -> PendingInteractionCard:
    open_total = max(0, int(pending_count)) + max(0, int(waiting_count))
    queue_zh = f'（剩余 {pending_count} 待调度 / {waiting_count} 等重试/前置工单完好保留）' if open_total else ''
    queue_en = f' ({pending_count} pending / {waiting_count} waiting work orders intact)' if open_total else ''
    title, summary = _recovery_card_copy(
        reason_code,
        queue_zh=queue_zh,
        queue_en=queue_en,
        archived_output_confirmed=archived_output_confirmed,
        cleanup_verified=(cleanup_status == 'confirmed'),
    )
    detail_lines = (
        tr(
            '按 Enter 立即恢复调度（或输入 /doctor 查看 SQLite 锁诊断，下方仍可继续聊天）。',
            'Press Enter to resume scheduling (or run /doctor for SQLite lock diagnostics; chat stays open).',
        ),
    )
    return PendingInteractionCard(
        card_id=card_id,
        kind='task_recovery',
        title=title,
        summary=summary,
        detail_lines=detail_lines,
        actions=(
            CardAction('enter', tr('继续剩余工单', 'Continue Work Orders'), 'continue_research', primary=True),
            CardAction('d', tr('稍后手动 /continue', 'Later (/continue)'), 'dismiss_task_recovery', destructive=True),
        ),
        metadata=metadata,
        priority=priority,
    )


def _relocalize_reply_or_clarification(card: PendingInteractionCard, meta: dict) -> PendingInteractionCard:
    is_failed = card.kind == 'reply_failure'
    raw_reason = str(meta.get('reason') or (card.detail_lines[0] if card.detail_lines else '') or '')
    rebuilt = build_reply_issue_card(
        card_id=card.card_id,
        is_failed=is_failed,
        summary=card.summary,
        reason=raw_reason,
        metadata=meta,
        priority=card.priority,
    )
    actions = tuple(
        replace(
            a,
            label=(
                tr('重试回复', 'Retry Reply') if a.action_id == 'retry_message'
                else tr('跳过这条', 'Skip') if a.action_id == 'dismiss_message'
                else _localize_action(a).label
            ),
        )
        for a in card.actions
    )
    return replace(card, title=rebuilt.title, detail_lines=rebuilt.detail_lines, actions=actions)


def _relocalize_external_input(card: PendingInteractionCard, meta: dict) -> PendingInteractionCard:
    title, summary = external_input_form_copy(meta, fallback_title=card.title, fallback_prompt=card.summary)
    reason_texts = meta.get('reason_texts')
    sep = tr('；', '; ')
    if isinstance(reason_texts, (list, tuple)):
        items = [translate_system_text(str(x)) for x in reason_texts if x]
        rsn = sep.join(items) if items else tr('当前检查缺少必要外部条件，已暂停重试等待补充。', 'Check paused awaiting required external prerequisite.')
    else:
        rsn = translate_system_text(str(meta.get('reason') or ''))
    actions = tuple(_localize_action(a) for a in card.actions)
    details = (
        tr(f'原因：{rsn}', f'Reason: {rsn}'),
        tr('填写后将提交给 Plumb 统一评估并安排复查。', 'Submitted input goes to Plumb for assessment & scheduling.'),
    )
    return replace(card, title=title, summary=summary, detail_lines=details, actions=actions)


def _relocalize_proposal(card: PendingInteractionCard, meta: dict) -> PendingInteractionCard:
    action_name = str(meta.get('action') or 'start')
    action_label = _action_name_label(action_name)
    raw_prop_reason = str(meta.get('proposal_reason') or (card.detail_lines[0] if card.detail_lines else '') or '')
    raw_summary = str(meta.get('text') or card.summary or '')
    known_labels = {'启动研究', 'Start Research', '继续研究', 'Continue Research', '暂停研究', 'Pause Research', '停止任务', 'Stop Task'}
    clean_summary = action_label if (not raw_summary or raw_summary in known_labels) else translate_system_text(raw_summary)
    rebuilt = build_proposal_card(
        card_id=card.card_id, action_name=action_name, summary_text=clean_summary,
        proposal_reason=raw_prop_reason, metadata=meta, priority=card.priority,
    )
    actions = tuple(_localize_action(a, action_label=action_label) for a in card.actions)
    return replace(card, title=rebuilt.title, summary=rebuilt.summary, detail_lines=rebuilt.detail_lines, actions=actions)


def _relocalize_reply_resume(card: PendingInteractionCard, meta: dict) -> PendingInteractionCard:
    is_waiting = meta.get('reply_status') == 'waiting' or '等待' in card.title or 'Quota' in card.title
    rebuilt = build_reply_resume_card(
        card_id=card.card_id, summary=card.summary, is_waiting=is_waiting,
        wait_reason=str(meta.get('wait_reason') or ''), metadata=meta, priority=card.priority,
    )
    actions = tuple(
        replace(a, label=tr('跳过这条', 'Skip') if a.action_id == 'dismiss_message' else _localize_action(a).label)
        for a in card.actions
    )
    return replace(card, title=rebuilt.title, detail_lines=rebuilt.detail_lines, actions=actions)


def localize_pending_card(card: PendingInteractionCard) -> PendingInteractionCard:
    """O(1) pure-memory re-localization of built-in system cards on ``/lang`` hot switch."""
    kind = getattr(card, 'kind', '')
    meta = card.metadata if isinstance(getattr(card, 'metadata', None), dict) else {}
    if kind in ('reply_failure', 'clarification'):
        return _relocalize_reply_or_clarification(card, meta)
    if kind == 'authorization':
        rebuilt = build_authorization_card(
            card_id=card.card_id, goal_text=str(meta.get('text') or ''),
            metadata=meta, priority=card.priority,
        )
        actions = tuple(_localize_action(a, action_label='auth') for a in card.actions)
        return replace(card, title=rebuilt.title, summary=rebuilt.summary, detail_lines=rebuilt.detail_lines, actions=actions)
    if kind == 'proposal':
        return _relocalize_proposal(card, meta)
    if kind == 'external_input':
        return _relocalize_external_input(card, meta)
    if kind == 'task_recovery':
        rebuilt = build_task_recovery_card(
            card_id=card.card_id,
            reason_code=str(meta.get('reason_code') or 'repository_busy'),
            pending_count=int(meta.get('pending_count', 0) or 0),
            waiting_count=int(meta.get('waiting_count', 0) or 0),
            archived_output_confirmed=bool(meta.get('archived_output_confirmed')),
            cleanup_status=str(meta.get('cleanup_status') or 'unknown'),
            metadata=meta, priority=card.priority,
        )
        actions = tuple(_localize_action(a) for a in card.actions)
        return replace(card, title=rebuilt.title, summary=rebuilt.summary, detail_lines=rebuilt.detail_lines, actions=actions)
    if kind == 'reply_resume':
        return _relocalize_reply_resume(card, meta)
    return card
