"""The minimal administrator alert chain for business-notice failures.

One event per (MR, problem): a repeated identical failure only bumps a counter and
keeps the latest error, so the operator is paged once instead of once per round.
Delivery reuses the existing MM transport and the fixed maintenance thread. It never
depends on the business author mapping that failed, never forwards the business
result into the maintenance DM, and a failed alert send never spawns another alert:
the alert stays pending with bounded backoff until the transport recovers.
"""
import hashlib
import re
import shlex
import time

from .notice_text import clip_lines

# Fixed maintenance destination: the operator's DM with the bot, in the exact
# control thread. ``dm_user`` must stay the human username because mm._send_one
# refuses a route whose mention username differs from ``dm_user``.
ADMIN_ROUTE = {'channel_id': '78a76938f5b3b34ec777c90f78',
               'root_id': '3de67711f4014b32e718751412',
               'dm_user': 'user001',
               'mention_id': '55de4c4070d52884fa85c0e7d1'}

PROBLEM_LABELS = {
    'authority_refused': '准备阶段被策略/授权门禁拒绝（审核未执行）',
    'no_author_mapping': '作者映射缺失（业务通知无法确定收件人）',
    'notice_invalid': '业务通知登记不完整（频道/作者映射字段缺失）',
    'route_missing': '业务路由缺失（合并结果无处投递）',
    'route_unavailable': '业务路由不可用（频道/收件人无法解析）',
    'recipient_drift': '收件人映射漂移（用户名与登记的 MM id 不一致）',
    'recipient_mismatch': '收件人与作者不一致（路由被改写）',
    'delivery_rejected': '网关拒绝投递（HTTP 403 WAF）',
    'delivery_failed': '业务通知发送失败',
    'delivery_unconfirmed': '发送结果不明（响应丢失，需按标记回读）',
    'report_identity': '审核报告评论身份不符（未写入）',
    'report_head_drift': '审核报告评论被审 SHA 已漂移（未写入）',
    'report_too_large': '审核报告超出单条评论上限（未截断、未发布）',
    'report_publish_failed': '审核报告评论发布失败（保持待发）',
    'report_summary_failed': '报告评论已发布但 MM 摘要未送达（摘要保持待发）',
    'report_handoff_anomaly': '审核报告交接缺失/无效/错绑（摘要标明问题明细提取异常）',
    'report_technical_blockers': '审核发现平台/技术故障（非作者问题）',
    'merge update post not found': 'MM 原帖更新失败（结果已发送，原帖编辑待更新）',
    'recoverable_platform_fault': '平台可恢复故障（审核未执行，作者无需处理）',
}

STAGE_LABELS = {
    'task_not_created': '任务创建前（准入被拒，业务任务未创建）',
    'prepare_refused': '准备阶段（准入被拒，审核未执行）',
    'business_notify': '审核已结束，业务结果通知投递',
    'report_publish': '审核报告 MR 评论发布',
    'report_handoff': '审核报告摘要生成（结构化交接校验与维护线程告警）',
    'merge_notice': '合并结果通知投递',
    'merge_update': '合并结果已发送｜原帖原地编辑（不重发、不重审、不重合并）',
    'recovery': '自动恢复扫描（审核已结束；任务未被重建）',
    'platform_fault': '平台可恢复故障（审核未执行；只在维护线告警）',
}

# The recovery stage is not a notice failure: what an operator must do depends on
# the reason the scan stopped, and several reasons need nothing at all.
RECOVERY_LABELS = {
    'recovery_exhausted': '自动恢复已达尝试上限',
    'recovery_stopped': '自动恢复遇到未归因错误',
}

RECOVERY_ADVICE = (
    ('live MR is not opened',
     'MR 已不是 opened（已合并或已关闭），这个未完成的任务不再恢复。',
     '无需处置。结论只针对被审提交；若该 MR 仍需评审，请重新推送提交或新建 MR。'),
    ('live MR head moved',
     '被审的旧提交已被新提交取代，旧 head 不会重审。',
     '无需处置；新 head 会作为新任务从正常入口进入审核。'),
    ('retry refused',
     '正常重试入口拒绝了这次恢复（同一 MR 仍有在途任务，或该 head 的合并意图未收口）。',
     '不需要补登记、也不需要补发通知；等在途任务收口后看下一次扫描结果。'),
    ('automatic recovery reached its',
     '自动恢复已用满尝试上限，任务仍停在原来的失败状态。',
     '人工确认准备阶段的失败原因后，用正常入口（submit-mr/retry）重新提交，'
     '或明确结束该 MR 任务；不要 flush 旧通知，也不要重跑审核。'),
)

RECOVERY_FALLBACK_ADVICE = (
    '自动恢复遇到未归因错误，已停止该任务的自动恢复。',
    '按 report/diagnostics 核对准备阶段产物、Runner 回执与 hold 状态，'
    '确认原因后再用正常入口重试；不要手工改库或补发旧通知。',
)


def recovery_advice(reason):
    text = str(reason or '')
    for prefix, decision, action in RECOVERY_ADVICE:
        if prefix in text:
            return decision, action
    return RECOVERY_FALLBACK_ADVICE

REMEDIES = {
    'authority_refused': '只读核对策略范围（作者/作者 ID/T0/目标分支/路径前缀）与 MR 当前事实；'
                         '确认后用正常入口重试，不要改快照、不要手改库。',
    'no_author_mapping': '仅 HR 通知链会自动按 GitLab 权威作者同名域账号精确查询 MM，校验唯一有效真人、'
                         '邮箱域账号一致且为目标业务频道成员后按实例/项目/作者 ID 登记复用；无法自动确认时不会投递。'
                         '先只读核对作者 GitLab/MM 身份与频道成员关系：修正账号/入群/解除冲突后系统会在有界退避后'
                         '自动续投该条未发送通知；如需人工兜底，在 project_registry 的 HR 业务频道 notice.authors '
                         '中补该 MR 作者的 MM user_id 与 username（先只读核对，不猜、不模糊匹配）。',
    'notice_invalid': '补齐 notice 的 team/channel/channel_id 与 authors 映射（一作者一条，id 与 username 必须来自只读核对）。',
    'route_missing': '为该任务补业务通知路由（业务频道或已验证的作者 DM），不要把维护线程当成业务频道。',
    'route_unavailable': '核对频道 type/name 与成员关系；频道不可用时修登记，不要改投维护线程。',
    'recipient_drift': '核对作者 MM 账号是否改名：以 /users/<id> 回读的 username 为准更新登记。',
    'recipient_mismatch': '通知路由的作者与授权书不一致，按授权书重建路由后重试。',
    'recoverable_platform_fault': '修好平台侧原因（镜像/契约/工作区准备）后按正常入口重试；'
                                   '不要通知作者、不要改 MR、不要补发旧通知。',
    'delivery_rejected': '网关 403：人工检查正文内容后重新投递，禁止盲目重试。',
    'delivery_failed': '按原始错误处理（凭据/网络/频道权限）；通知仍在 outbox 中，恢复后会重试。',
    'delivery_unconfirmed': '先按 [router-delivery:<key>] 标记回读目标线程：已存在即视为已送达，禁止再发一遍。',
    'report_identity': '只读核验 GitLab 凭据身份与评论 author：不一致时先修凭据，禁止改署名或换个人票。',
    'report_head_drift': '被审 SHA 已推进：本次结果只属于旧 SHA，等新 SHA 的审核结果，不要改写旧记录。',
    'report_too_large': '报告超过单条评论上限：先落持久全文并给出作者可访问入口，禁止截断后声称完整。',
    'report_publish_failed': '先回读该 MR 的 agentstack-report 标记评论：已存在即复用其 id，不要重复发。',
    'report_summary_failed': '评论已成功：只重发摘要（同 dedup_key），绝不重复评论、不重跑审核。',
    'report_handoff_anomaly': '核对任务的 review_handoff 事件与报告内交接块是否缺失、无效或错绑；'
                              '摘要已明确标注“问题明细提取异常”且未从正文推断结论。不要重审、'
                              '不要重新合并，也不要改删或补发旧报告评论/摘要。',
    'report_technical_blockers': '核对技术故障的原始证据（平台/环境/Runner/依赖）；技术故障不计为作者问题、'
                                 '不写入作者事项。不要通知作者个人、不要重审或重新合并。',
}


def scrub(text, limit=300):
    """Bounded, redacted error text: never carry tickets, ids or host paths outward."""
    from .diagnostic_reports import redact
    text = redact(str(text or '').strip())
    text = re.sub(r'(?i)bearer\s+\S+', 'Bearer [REDACTED]', text)
    text = re.sub(r'(?i)(?:fh_u_|sk-|mm_pat_|mcp_)[A-Za-z0-9_.-]+', '[REDACTED]', text)
    text = re.sub(r'(?i)(token|password|secret|authorization)([\s":=]+)[^\s,;]+',
                  r'\1=[REDACTED]', text)
    text = re.sub(r'[A-Za-z0-9_-]{40,}', '[REDACTED-ID]', text)
    return clip_lines(text, limit,
                      marker='（其余 %d 行已省略，完整原因见本机日志）')


def classify(exc):
    """Map a failure to one stable problem class (the alert dedup dimension)."""
    message = str(exc or '').lower()
    if 'registered business channel' in message or 'author mapping needs' in message:
        return 'notice_invalid'
    if message.startswith('author mapping') or 'no verified mm identity' in message:
        return 'no_author_mapping'
    if 'drifted' in message:
        return 'recipient_drift'
    if 'does not match the bound author' in message:
        return 'recipient_mismatch'
    if 'cannot resolve mm' in message:
        return 'route_unavailable'
    if 'could not be verified' in message:
        return 'delivery_unconfirmed'
    if 'http 403 waf' in message or 'waf rejection' in message:
        return 'delivery_rejected'
    return 'delivery_failed'


def enqueue(store, context, *, stage, problem, error, now=None):
    """Register one alert for (project, MR iid, problem); repeats only count."""
    topic = '%s:%s:%s' % (context.get('project') or 'hr', context.get('iid') or '-', problem)
    dedup_key = 'admin-alert-' + hashlib.sha1(topic.encode('utf-8')).hexdigest()[:16]
    payload = dict(context)
    payload['problem'] = problem
    payload['stage'] = stage
    payload['error'] = scrub(error)
    return store.enqueue_admin_alert(topic=topic, dedup_key=dedup_key, stage=stage,
                                     problem=problem, payload=payload,
                                     task_id=context.get('task_id'),
                                     project=context.get('project'),
                                     mr_iid=context.get('iid'),
                                     last_error=scrub(error), now=now)


def _project_label(value):
    """A project label safe to publish: a registered id, never a host path."""
    text = str(value or '').strip()
    if text and len(text) <= 64 and '/' not in text and '\\' not in text:
        return text
    return 'hr'


def _task_context(task, label=None):
    project = (task or {}).get('project') or {}
    spec = project.get('mr_review') or {}
    grant = project.get('business_authorization') or spec.get('business_authorization') or {}
    return {'project': label or _project_label(project.get('id')
                                               or (task or {}).get('project_id')),
            'iid': spec.get('iid'), 'title': spec.get('mr_title') or '',
            'web_url': spec.get('web_url') or '', 'head': spec.get('head') or '',
            'base': spec.get('base') or '', 'author': grant.get('author') or '',
            'task_id': (task or {}).get('id'),
            'attempt': (task or {}).get('attempt')}


def enqueue_route_failure(store, binding, grant, exc, now=None):
    """The authorization could not be turned into a route (task not created yet)."""
    context = {'project': _project_label(binding.get('path')), 'iid': binding.get('iid'),
               'title': binding.get('mr_title') or '', 'web_url': binding.get('web_url') or '',
               'head': binding.get('head') or '', 'base': binding.get('base') or '',
               'author': (grant or {}).get('author') or '',
               'task_id': None, 'attempt': None}
    return enqueue(store, context, stage='task_not_created',
                   problem=classify(exc), error=exc, now=now)


def enqueue_notice_failure(store, item, task, exc, now=None):
    """A business notice failed to deliver; record one alert for this MR.

    Non-business rows (no task, or a task without a business grant) are not
    alerts: there is no business result to report and no route to repair.
    """
    context = _task_context(task)
    if not context.get('iid'):
        return None
    context['task_id'] = item.get('task_id') or context.get('task_id')
    context['outbox_key'] = item.get('dedup_key') or ''
    context['target'] = item.get('reply_to') or {}
    return enqueue(store, context, stage='business_notify',
                   problem=classify(exc), error=exc, now=now)


def enqueue_merge_route_missing(store, intent, now=None):
    """A merged MR carries no delivery channel; the result has nowhere to go."""
    task = store.get(intent.get('task_id')) if intent.get('task_id') else None
    context = _task_context(task)
    # No outbox row exists for a result that never had a route (gitlab_mr_merge only
    # writes the key after the route check), so this alert carries no outbox_key:
    # nothing may claim a flush target that does not exist.
    context.update({'iid': intent.get('iid') or context.get('iid'),
                    'title': intent.get('mr_title') or context.get('title') or '',
                    'web_url': intent.get('web_url') or context.get('web_url') or '',
                    'head': intent.get('sha') or context.get('head') or '',
                    'task_id': intent.get('task_id') or context.get('task_id')})
    return enqueue(store, context, stage='merge_notice', problem='route_missing',
                   error='merge intent carries no delivery channel', now=now)


# ``--config``/``--runtime`` belong to the top-level parser: a command that puts them
# after the subcommand is rejected by argparse (rc2), and a command without
# ``--runtime`` silently falls back to ``./.runtime``, i.e. possibly another store.
CONFIG_SLOT = '<config.json>'
RUNTIME_SLOT = '<runtime>'
REMOTE_NOTE = ('本机命令里的 %s / %s 必须换成本候选库的配置与 runtime 目录；'
               '省略 --runtime 会静默落到当前目录的 .runtime，可能读写别的库。'
               % (CONFIG_SLOT, RUNTIME_SLOT))

# What an operator must do by hand when no automatic retry entry can be honest.
MANUAL = {
    'prepare_refused': '审核未执行：确认策略范围与 MR 事实后走正常入口重试；'
                       '不要补发业务通知，也不要重跑审核。',
    'business_notify': '业务结果未送达作者：用已核验的渠道人工告知，或补齐登记后由原流程重新产生通知；'
                       '不要重跑审核。',
    'merge_notice': '合并结果没有可投递的业务路由：补齐业务通知登记或人工告知；'
                    '不要重跑审核或合并。',
    'platform_fault': '审核未执行：修好平台侧原因后走正常入口重试；'
                      '作者侧无需任何处理，不要向其发失败消息。',
}


def _cli(rest):
    return 'python3 -m router.cli --config %s --runtime %s %s' % (CONFIG_SLOT, RUNTIME_SLOT, rest)


def _submit_mr_command(payload):
    """The one resubmission entry: only for a failure that happened before the task."""
    parts = ['submit-mr',
             '--project', shlex.quote(str(payload.get('project') or 'hr')),
             '--iid', str(payload.get('iid') or '<iid>'),
             '--head', shlex.quote(str(payload.get('head') or '<head>')),
             '--base', shlex.quote(str(payload.get('base') or '<base>')),
             '--repo', '<repo>', '--staging-root', '<staging-root>',
             '--authorization', '<grant.json>']
    if payload.get('title'):
        # Verbatim title, shell-quoted: never stripped, never interpolated raw.
        parts += ['--title', shlex.quote(str(payload['title']))]
    if payload.get('web_url'):
        parts += ['--mr-url', shlex.quote(str(payload['web_url']))]
    return _cli(' '.join(parts))


def _facts(store, payload):
    """Persistent facts the advice must rest on, read at render time."""
    facts = {}
    key = str(payload.get('outbox_key') or '')
    if store is None or not key:
        return facts
    row = store.outbox_by_key(key)
    if row is None:
        facts['outbox'] = 'missing'
    else:
        facts['outbox'] = 'sent' if row.get('sent') else 'pending'
        facts['outbox_task'] = row.get('task_id')
    return facts


def retry_command(stage, payload, problem, facts=None):
    """Recovery commands that match this stage and the rows that actually exist.

    Before the task exists there is nothing but a resubmission. Afterwards the
    business result already exists: only the one unsent notice may be retried, and
    only when its outbox row is really there. A result that never got a route has no
    row, so it gets manual handling instead of an invented flush key.
    """
    facts = facts or {}
    if stage == 'prepare_refused':
        return '\n'.join([
            '# 准备阶段被策略/授权门禁拒绝：审核没有执行，也没有业务通知可恢复。',
            '# 先只读核对 MR 当前事实与登记范围（作者/作者 ID/T0/目标分支/路径前缀），',
            '# 确认后走正常入口重试（两条入口都会先做只读回读）：',
            _submit_mr_command(payload),
            REMOTE_NOTE])
    if stage == 'task_not_created':
        return '\n'.join([_submit_mr_command(payload),
                          '# 失败发生在任务创建前：补好登记后只重新提交；此时没有业务通知可恢复，',
                          '# 不要动审核队列，也不要 flush 任何通知。'])
    key = str(payload.get('outbox_key') or '')
    state = facts.get('outbox')
    lines = ['# 任务已创建、审核已结束：只恢复这一条业务通知，不重新审核、不重新合并。']
    if not key:
        lines.append('# 本次失败没有产生业务通知记录（无 outbox key），不能用 notices-flush。')
        lines.append('# 需人工处置：' + MANUAL.get(stage, '按原始错误人工处理。'))
    elif state == 'pending':
        lines.append(_cli('notices-flush --key ' + shlex.quote(key)))
        lines.append('# --key 是原 outbox 行的精确 dedup_key；照抄，不要改成子串或省略。')
    elif state == 'sent':
        lines.append('# outbox 中这条通知已发送成功（sent=1），不要重发；'
                     '先按 [router-delivery:%s] 回读目标线程确认。' % key)
    elif state == 'missing':
        lines.append('# outbox 中没有 key=%s 的记录，不能用 notices-flush 猜测或重建。'
                     % shlex.quote(key))
        lines.append('# 需人工处置：' + MANUAL.get(stage, '按原始错误人工处理。'))
    else:
        lines.append('# 渲染时未携带状态库：先核对这条通知是否仍未发送，再决定是否补发；'
                     'sent=1 的通知绝不能重发。')
    lines.append(REMOTE_NOTE)
    return '\n'.join(lines)


def _render_recovery(alert, payload, problem, iid):
    """A recovery alert: the real reason, its consequence, and only real actions.

    It never reuses the business-notice remedies: a stopped recovery is not a failed
    notification, and telling the operator to repair a recipient mapping or flush a
    notice would be inventing work. Title/link/author come from the task's own trusted
    binding; anything missing is reported as *not read back* rather than guessed.
    """
    reason = alert.get('last_error') or payload.get('error') or '未知'
    decision, action = recovery_advice(reason)
    head = str(payload.get('head') or '')
    label = RECOVERY_LABELS.get(problem, problem)
    lines = ['[管理员告警] %s｜%s' % ('MR !%s' % iid if iid else '自动恢复', label),
             '项目：%s' % (payload.get('project') or 'hr'),
             'MR：%s' % ('!' + str(iid) if iid else '未绑定'),
             '标题：%s' % (payload.get('title') or '未回读（不猜测）'),
             '链接：%s' % (payload.get('web_url') or '未回读（不猜测）'),
             '提交者：%s' % (payload.get('author') or '未核验'),
             '被审提交：%s' % ((head[:12] + '（结论只对被审 SHA 有效）') if head else '未核验'),
             '任务：%s' % (('task %s｜attempt %s' % (payload.get('task_id'),
                                                    payload.get('attempt')))
                          if payload.get('task_id') else '未创建'),
             '业务阶段：%s' % STAGE_LABELS.get('recovery'),
             '触发原因：%s' % reason,
             '结论：%s' % decision,
             '处置：%s' % action,
             '重复次数：%d（同一 MR/同一原因只提醒一次）' % int(alert.get('occurrences') or 1),
             '说明：自动恢复不重跑审核、不新建合并意图，也不代表 MR 已合并；'
             '本告警不要求补发业务通知。']
    return '\n'.join(lines)


def _render_merge_update(alert, payload, problem, iid, store):
    """An in-place edit that cannot be applied: the notice went out, the edit did not.

    The old wording reported this as a comment/publication failure and claimed the
    result had no outbox row at all. Both are wrong: the verdict post was delivered
    (its outbox row is the record) and what is pending is the edit of that same
    post. So the message states the delivered half and the pending half, the
    original key, the channel/thread, the post id only when one is really known,
    the actual failure and the next retry — and it never advises re-reviewing,
    re-merging or reposting anything."""
    facts = _facts(store, payload)
    state = facts.get('outbox')
    key = str(payload.get('key') or '')
    if state == 'sent':
        delivered = '已发送（outbox 键 %s，sent=1；本条是原帖编辑，不重发）' % (key or '未记录')
    elif state == 'pending':
        delivered = '尚未发送（outbox 键 %s，sent=0；它送达后才轮到这次编辑）' % (key or '未记录')
    elif state == 'missing':
        delivered = 'outbox 中查不到该键（只表示无法核对发送状态，不代表要重发）'
    else:
        delivered = '未携带状态库，无法核对 outbox（只表示本轮无法确认，不代表要重发）'
    post_id = str(payload.get('post_id') or '')
    attempts = max(int(payload.get('attempts') or 0), 1)
    next_at = int(payload.get('next_at') or 0)
    when = (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_at))
            if next_at else '由下一轮扫描决定')
    channel = str(payload.get('channel_id') or '未记录')
    root = str(payload.get('root_id') or '')
    lines = [
        '[管理员告警] %s｜MM 原帖更新失败（编辑待更新）'
        % ('MR !%s' % iid if iid else '合并结果编辑'),
        '项目：hr（project=%s）' % (payload.get('project') or '2080'),
        'MR：%s' % ('!' + str(iid) if iid else '未绑定'),
        '被审提交：%s' % ((str(payload.get('head'))[:12] + '（结论只对该 SHA 有效）')
                     if payload.get('head') else '未核验'),
        '任务：%s' % (('task %s｜attempt %s' % (payload.get('task_id'),
                                               payload.get('attempt')))
                    if payload.get('task_id') else '未关联任务'),
        '原结果通知：%s' % delivered,
        '本次原地编辑：待更新（第 %d 次未应用；下次重试 %s）' % (attempts, when),
        '原键：%s' % (key or '未记录'),
        '频道：%s' % channel,
        '线程：%s' % (('root %s' % root) if root else '主时间线（无 root）'),
        'post ID：%s' % (post_id or '未知（原帖 id 未记录，且按标记在频道内未命中；如实标明）'),
        '实际故障：%s' % (alert.get('last_error') or payload.get('error') or '未知'),
        '结论：原结果通知已送达，只有“合并结果”这半句还没写回原帖；'
        '不需要重发结果帖、不需要重跑审核、也不需要重新合并。',
        '核查与恢复：',
        '1) 在 %s 检索 [router-delivery:%s] 是否仍在（帖子被删除、移出可见范围或权限'
        '收紧都会让标记检索失效）。' % (channel, key or '<key>'),
        '2) 帖子仍在：下一轮会按同一 post 原地更新（退避重试），无需人工补发；'
        '看 report.merge-updates 记录何时变 updated。',
        '3) 帖子已被删除：该 head 的合并结果无法以编辑方式送达，人工告知作者即可；'
        '不要新发第二条结果帖，也不要重跑审核或合并。',
        '重复次数：%d（同一 MR/同一问题只提醒一次）' % int(alert.get('occurrences') or 1),
        '说明：本告警只说明“编辑”这一步没落地，不代表 MR 被合过或没合过；'
        '不指引重审、合并或补发，outbox 中原结果 sent=1 时绝不重发。',
    ]
    return '\n'.join(lines)


def _render_handoff(alert, payload, problem, iid):
    """A review-handoff alert: structured facts failed validation or only technical.

    It stays on the maintenance thread and never asks for a re-review, a re-merge,
    or an edit/duplicate of an already published report comment or summary.
    """
    head = 'MR !%s' % iid if iid else '审核报告摘要'
    if problem == 'report_technical_blockers':
        advice = ('核对技术故障的原始证据（平台/环境/Runner/依赖），并在维护线程跟进平台侧原因；'
                  '技术故障不计为作者问题，业务摘要只保留技术说明。')
        meaning = ('说明：本次仅为技术故障提醒，不是作者责任；本告警仅发送到维护线程并提醒 @user001，'
                   '不重审、不重新合并、不改写旧报告评论或已发摘要，也不在业务频道扩散到其他成员。')
    else:
        advice = ('核对任务的 review_handoff 事件与报告内交接块是否缺失、无效或错绑，'
                  '查明问题明细提取异常的原因；摘要已明确标注“问题明细提取异常”，'
                  '且未从报告正文推断 PASS/BLOCKED 或作者事项。不重审、不重新合并，'
                  '也不改删或补发旧报告评论/摘要。')
        meaning = ('说明：报告交接缺失/无效/错绑，结论未从正文推断；本告警仅发送到维护线程并提醒 @user001，'
                   '不向业务频道扩散，也不改写已发布旧通知。')
    lines = [
        '[管理员告警] %s｜%s' % (head, PROBLEM_LABELS.get(problem, problem)),
        '项目：%s（project=%s）' % (payload.get('project') or 'hr',
                                 payload.get('project_id') or 2080),
        'MR：%s%s' % ('!' + str(iid) if iid else '未绑定',
                      ('｜' + payload['title']) if payload.get('title') else ''),
        '链接：%s' % (payload.get('web_url') or '未登记（不要猜测）'),
        '提交者：%s' % (payload.get('author') or '未登记'),
        '被审提交：%s' % ((str(payload.get('head'))[:12] + '（结论只对该 SHA 有效）')
                     if payload.get('head') else '未核验'),
        '任务：%s' % (('task %s｜attempt %s' % (payload.get('task_id'),
                                               payload.get('attempt')))
                    if payload.get('task_id') else '未关联任务'),
        '业务阶段：%s' % STAGE_LABELS.get('report_handoff'),
        '具体问题：%s' % (alert.get('last_error') or payload.get('error') or '未知'),
        '处置建议：%s' % advice,
        '重复次数：%d（同一 MR/同一问题只提醒一次）' % int(alert.get('occurrences') or 1),
        meaning,
    ]
    return '\n'.join(lines)


def render(alert, store=None):
    """One alert message: facts, the exact failure, what to fix, how to retry."""
    payload = alert.get('payload') or {}
    problem = alert.get('problem') or payload.get('problem') or 'delivery_failed'
    stage = alert.get('stage') or payload.get('stage') or 'business_notify'
    iid = alert.get('mr_iid') or payload.get('iid')
    if stage == 'recovery':
        return _render_recovery(alert, payload, problem, iid)
    if stage == 'merge_update':
        return _render_merge_update(alert, payload, problem, iid, store)
    if stage == 'report_handoff':
        return _render_handoff(alert, payload, problem, iid)
    head = 'MR !%s' % iid if iid else '业务通知'
    lines = ['[管理员告警] %s｜%s' % (head, PROBLEM_LABELS.get(problem, problem)),
             '项目：%s（project=%s）' % (payload.get('project') or 'hr', 2080),
             'MR：%s%s' % ('!' + str(iid) if iid else '未绑定',
                          ('｜' + payload['title']) if payload.get('title') else ''),
             '链接：%s' % (payload.get('web_url') or '未登记（不要猜测）'),
             '提交者：%s' % (payload.get('author') or '未登记'),
             '任务：%s' % (('task %s｜attempt %s' % (payload.get('task_id'),
                                                    payload.get('attempt')))
                          if payload.get('task_id') else '未创建（失败发生在任务创建前）'),
             '业务阶段：%s' % STAGE_LABELS.get(stage, stage),
             '具体问题：%s' % (alert.get('last_error') or payload.get('error') or '未知'),
             '需补的登记项：%s' % REMEDIES.get(problem, '按原始错误处理。'),
             '补好后的重试命令：', retry_command(stage, payload, problem, _facts(store, payload)),
             '重复次数：%d（同一 MR/同一问题只提醒一次）' % int(alert.get('occurrences') or 1),
             '说明：本告警只表示业务通知链路失败，不代表 MR 已合并或未合并；'
             '不要据此改写业务结论，也不要扩散到其他成员或频道。']
    if stage == 'platform_fault':
        lines[-1] = ('说明：平台侧可恢复故障，MR 未被评审；修好平台侧原因后走正常入口重试，'
                     '不要通知作者，不要改 MR，不要补发旧通知。')
    return '\n'.join(lines)


def backoff(attempts, now=None):
    """Bounded retry schedule for an undelivered alert (cap 15 minutes)."""
    now = int(now if now is not None else time.time())
    return now + min(60 * (2 ** max(0, int(attempts or 0))), 900)


def deliver(store, client, stopping=None, now=None):
    """Send due alerts once each; failures stay pending with backoff, never recurse."""
    failures = []
    for alert in store.pending_admin_alerts(now=now):
        if stopping is not None and stopping.is_set():
            break
        try:
            client.send(dict(ADMIN_ROUTE), render(alert, store), alert['dedup_key'])
        except Exception as exc:
            # The alert itself is not allowed to generate another alert; only its
            # own retry schedule moves.
            store.admin_alert_failed(alert['id'], scrub(exc),
                                     backoff(alert.get('attempts'), now), now=now)
            failures.append(exc)
        else:
            store.admin_alert_sent(alert['id'], now=now)
    return failures
