"""Publish each reviewed head's final report as one MR note, then one MM summary.

The report never travels as an attachment, a host path or a "ask operations"
pointer: the author reads it in the MR they already can open. Ordering is fixed so
a half-finished cycle cannot look successful:

1. the note is created/updated and read back (author, body digest, head unchanged);
2. only then is one Mattermost summary enqueued and delivered (title, verdict,
   full head, problem count and highlights, a direct link to that note);
3. a note that already exists for the same ``(project, iid, sha)`` is reused, so
   retries, restarts and lost responses never add a second comment or a second
   summary.

Failures stay pending: the deferral record is not cleared, an administrator alert
is registered once per (MR, problem) and the next cycle retries from a read-back
instead of a blind repost.
"""
import json
import logging
import re
import time

from . import admin_alert
from . import handoff
from . import hr_handoff
from .diagnostic_reports import redact
from .gitlab_notes import (Notes, NotesHeadDrift, NotesIdentityError, NotesTooLarge,
                           NotesUnavailable, marker)
from .notice_text import clip_items, post_budget

TERMINAL_REVIEW = ('review_blocked', 'succeeded', 'reported_unverified')
DEFAULT_PROJECTS = (2080,)
MM_RESERVE = 220          # header/footer/link/mention lines around the bullets

# A PASS that also carries merge authority waits for the MRManager verdict before
# its one final notice. The wait is bounded so a stalled merge can never turn the
# author's result into silence.
MERGE_WAIT_S = 900
MERGE_QUEUE_GRACE_S = 120

# The note is the reader-facing artifact: internal routing markers and the
# acceptance fixtures that stress-test length offline must never leak into it.
DEBUG_LINE_PREFIXES = ('ROUTER_REVIEW:', 'DEBUG:', 'TRACE:', 'STDOUT:', 'STDERR:')
FIXTURE_MARKERS = ('验收填充第', '验收占位问题', 'ACCEPTANCE-REPORT-TAIL-MARKER')
SHORT_PASS = '结论：PASS（未发现需作者处理的问题）。'
DETAILS_OPEN_LIMIT = 4000


def settings(config):
    ops = config.get('gitlab_ops') or {}
    rc = ops.get('report_comment') or {}
    return {
        'enabled': rc.get('enabled') is True,
        'project_ids': [int(x) for x in (rc.get('project_ids') or DEFAULT_PROJECTS)],
        'expected_user_id': rc.get('expected_user_id'),
        'expected_username': rc.get('expected_username'),
        'service_account_required': rc.get('service_account_required') is True,
        'banner': str(rc.get('banner') or ''),
        'url': ops.get('gitlab_url'),
        'project_path': ops.get('project_path') or '',
        'read_token_env': ops.get('read_token_env'),
        'read_token_file': ops.get('read_token_file'),
        'write_token_env': ops.get('write_token_env'),
        'write_token_file': ops.get('write_token_file'),
    }


def note_key(project, iid, sha):
    return 'report.note:%s:%s:%s' % (project, iid, sha)


def fail_key(project, iid, sha):
    return 'report.fail:%s:%s:%s' % (project, iid, sha)

def summary_key(project, iid, sha):
    """Durable completion state of this head's one MM summary.

    The note and the summary are two side effects on two systems, so they keep two
    completion records. A note record alone must never read as "the result was
    delivered": that is the shape that left a published comment without any
    notification, forever."""
    return 'report.summary:%s:%s:%s' % (project, iid, sha)


def merge_result_key(project, iid, sha):
    """The merge outcome for this reviewed head, recorded by the merge thread.

    It is data, not a notification: the report cycle folds it into the same single
    final notice, so a PASS can never be announced twice ("评审通过" then "已合并")."""
    return 'report.merge:%s:%s:%s' % (project, iid, sha)


def report_owned(store, intent):
    """True when this head's final notice belongs to the report publisher."""
    projects = getattr(store, 'report_comment_projects', None) or ()
    try:
        project = int((intent or {}).get('project_id') or 0)
    except (TypeError, ValueError):
        return False
    return project in {int(x) for x in projects}


def merge_final_text(merge_text, note, task, spec):
    """The merge outcome plus the review facts a reader needs in one message."""
    lines = [str(merge_text or '').rstrip()]
    if note and note.get('url'):
        lines += ['', '被审 head：%s' % str(spec.get('head') or note.get('sha') or ''),
                  '完整报告（本 MR 评论）：%s' % note['url'],
                  '评论作者：%s｜task %s｜attempt %s'
                  % (note.get('author'), (task or {}).get('id'),
                     (task or {}).get('attempt'))]
    else:
        lines += ['', '被审 head：%s' % str(spec.get('head') or ''),
                  '完整报告：未发布（该 head 的评论已无法补写，未生成历史评论）']
    return '\n'.join(lines)


def record_merge_result(store, intent, result, text, route):
    """Fold one merge outcome into the head's single final notice.

    Written even when the comment does not exist yet: the report cycle reads it
    and sends the merged/refused/uncertain wording together with the comment link
    instead of emitting a second notice of its own."""
    project = int(intent.get('project_id') or 0)
    iid, sha = int(intent['iid']), str(intent['sha'])
    store.set_meta(merge_result_key(project, iid, sha),
                   {'result': str(result), 'text': str(text), 'at': int(time.time())})
    note = store.meta(note_key(project, iid, sha))
    if not note:
        return None      # the report cycle still owes the comment; it sends the notice
    summary = store.meta(summary_key(project, iid, sha)) or {}
    if summary.get('state') == 'sent':
        # The verdict post is already out. Update that one post in place: a second
        # result post for the same head is what this branch exists to prevent.
        return park_merge_update(store, intent, result, text, route)
    task = store.get(intent.get('task_id')) if intent.get('task_id') else None
    final = merge_final_text(text, note, task, {'iid': iid, 'head': sha})
    key = mm_key(project, iid, sha)
    outbox_id = store.enqueue_notice(route, final, key, intent.get('task_id'))
    store.set_meta(summary_key(project, iid, sha),
                   dict(summary, key=key, text=final, route=route,
                        task_id=intent.get('task_id'), project=project, iid=iid, sha=sha,
                        state='queued', outbox_id=outbox_id, merge_result=str(result)))
    return outbox_id


def _merge_intent(store, task):
    source_key = task.get('source_key')
    if not source_key:
        return None
    from .gitlab_mr_merge import _intent_key
    return store.meta(_intent_key(source_key))


def mm_key(project, iid, sha):
    return 'report-mm:%s:%s:%s' % (project, iid, str(sha)[:12])


def post_key(project, iid, sha):
    """Where the delivery layer recorded the MM post id of this head's notice."""
    return 'outbox-post:' + mm_key(project, iid, sha)


def merge_update_key(project, iid, sha):
    return 'report.merge-update:%s:%s:%s' % (project, iid, str(sha)[:12])


MERGE_UPDATES = 'report.merge-updates'


def park_merge_update(store, intent, result, text, route):
    """Record the merge outcome as an edit of the already-sent verdict post.

    The edit is durable before any network call, so a lost response, a restart or
    a failed update resumes against the same post id. Nothing here can create a
    second post for the head."""
    project = int(intent.get('project_id') or 0)
    iid, sha = int(intent['iid']), str(intent['sha'])
    task = store.get(intent.get('task_id')) if intent.get('task_id') else None
    final = merge_final_text(text, store.meta(note_key(project, iid, sha)) or {},
                             task, {'iid': iid, 'head': sha})
    record = {'key': mm_key(project, iid, sha), 'text': final, 'route': route,
              'result': str(result), 'task_id': intent.get('task_id'),
              'project': project, 'iid': iid, 'sha': sha,
              'post_id': (store.meta(post_key(project, iid, sha)) or {}).get('id'),
              'attempts': 0, 'state': 'pending', 'at': int(time.time())}
    head = merge_update_key(project, iid, sha)
    store.set_meta(head, record)
    queue = [row for row in (store.meta(MERGE_UPDATES) or []) if row != head]
    queue.append(head)
    store.set_meta(MERGE_UPDATES, queue)
    return head


def merge_update_backoff(attempts):
    """Bounded retry spacing for one unlocatable edit (never a tight loop)."""
    steps = (30, 60, 120, 300, 600, 1800)
    index = min(max(int(attempts or 1), 1), len(steps)) - 1
    return steps[index]


def _alert_unlocatable(store, record, now=None):
    """Register the one admin alert for an edit whose post cannot be found.

    This is not a comment-publication failure: the verdict post was delivered and
    its outbox row is the proof, while the *edit* is what is stuck. The payload
    therefore carries the original delivery key (the outbox key), the channel and
    thread, the post id only when one was really recorded, and the next retry, so
    ``admin_alert.render`` can separate "already sent" from "still pending" and
    never claims the result had no outbox row.

    The store deduplicates by (project, MR, problem): a repeat attempt only bumps
    the counter and keeps the latest error, so the operator is told once yet can
    still see that the condition persists. The durable record stays queued, so a
    later cycle (or an operator, once the post is back) still applies the outcome
    to the same post. Nothing here reposts, re-reviews or re-merges."""
    from . import admin_alert
    now = int(now if now is not None else time.time())
    route = record.get('route') or {}
    key = str(record.get('key') or '')
    reason = str(record.get('problem') or 'missing mm post id')
    try:
        admin_alert.enqueue(store,
                            {'project': record.get('project'), 'iid': record.get('iid'),
                             'head': record.get('sha'), 'task_id': record.get('task_id'),
                             'title': '', 'web_url': '', 'author': '',
                             'key': key, 'outbox_key': key,
                             'channel_id': route.get('channel_id'),
                             'root_id': route.get('root_id') or '',
                             'post_id': record.get('post_id'),
                             'attempts': int(record.get('attempts') or 0),
                             'next_at': int(record.get('next_at') or 0)},
                            stage='merge_update',
                            problem='merge update post not found',
                            error='edit target unavailable (%s); marker [router-delivery:%s]'
                                  ' was not found in channel %s; recorded post id: %s'
                                  % (reason, key, route.get('channel_id') or '未记录',
                                     record.get('post_id') or '无'),
                            now=now)
    except Exception:                          # noqa: BLE001 - the record above is authoritative
        logging.warning('merge update alert registration failed', exc_info=True)


def flush_merge_updates(store, update, find=None, now=None):
    """Apply pending merge outcomes to the head's existing verdict post.

    One head keeps one post: ``update(post_id, text, key, route)`` replaces that
    message's body and keeps the delivery marker. A missing post id is recovered by
    marker search (``find(route, key)``) before anything else is decided.

    A post that cannot be found is a *pending* edit, not a settled one: the record
    keeps its place in the queue with a bounded backoff, raises one deduplicated
    admin alert, and is applied to the same post as soon as the marker is visible
    again. Nothing in this path reposts, re-reviews or re-merges."""
    now = int(now if now is not None else time.time())
    queue = list(store.meta(MERGE_UPDATES) or [])
    settled, report = [], []
    for head in queue:
        record = store.meta(head)
        if not isinstance(record, dict):
            settled.append(head)
            continue
        if int(record.get('next_at') or 0) > now:
            report.append(dict(record, head=head, deferred=True))
            continue
        post_id = record.get('post_id')
        if not post_id and find is not None:
            try:
                found = find(record.get('route') or {}, record.get('key')) or {}
            except Exception as exc:                   # noqa: BLE001 - retried with backoff
                attempts = int(record.get('attempts') or 0) + 1
                record.update({'state': 'pending', 'attempts': attempts,
                               'error': type(exc).__name__,
                               'next_at': now + merge_update_backoff(attempts)})
                store.set_meta(head, record)
                report.append(dict(record, head=head))
                continue
            post_id = found.get('id')
            if post_id:
                record['post_id'] = str(post_id)
                store.set_meta(post_key(record['project'], record['iid'], record['sha']),
                               {'id': str(post_id), 'key': record['key'],
                                'channel_id': found.get('channel_id'),
                                'root_id': found.get('root_id') or '',
                                'recovered': True})
        if not post_id:
            attempts = int(record.get('attempts') or 0) + 1
            record.update({'state': 'unlocatable', 'attempts': attempts,
                           'problem': 'missing mm post id',
                           'next_at': now + merge_update_backoff(attempts)})
            _alert_unlocatable(store, record, now=now)
            store.set_meta(head, record)
            report.append(dict(record, head=head))     # stays queued: recoverable
            continue
        try:
            update(str(post_id), record['text'], record['key'], record.get('route') or {})
        except Exception as exc:                       # noqa: BLE001 - retry the same post
            attempts = int(record.get('attempts') or 0) + 1
            record.update({'state': 'pending', 'attempts': attempts,
                           'error': '%s: %s' % (type(exc).__name__, str(exc)[:200]),
                           'next_at': now + merge_update_backoff(attempts)})
            store.set_meta(head, record)
            report.append(dict(record, head=head))
            continue
        record.update({'state': 'updated', 'error': None, 'problem': None,
                       'attempts': int(record.get('attempts') or 0) + 1,
                       'next_at': 0})
        store.set_meta(head, record)
        settled.append(head)
        report.append(dict(record, head=head))
    if settled:
        store.set_meta(MERGE_UPDATES, [row for row in queue if row not in settled])
    return report


def defer_key(task_id, attempt):
    return 'report.pending:%s:%s' % (task_id, attempt if attempt is not None else 0)


def conclusion_of(summary, status):
    text = str(summary or '')
    if 'ROUTER_REVIEW: BLOCKED' in text:
        return 'BLOCKED（评审未通过，未合并）'
    if 'ROUTER_REVIEW: PASS' in text:
        return 'PASS（评审通过）'
    if status == 'review_blocked':
        return 'BLOCKED（评审未通过，未合并）'
    if status in ('succeeded', 'reported_unverified'):
        return '完成（报告未声明阻塞）'
    return str(status)


def actionable_items(summary):
    from .store import _extract_blocked_items
    rows, seen = [], set()
    for kind in ('author', 'manual', 'technical'):
        for row in (_extract_blocked_items(str(summary or ''), kind) or '').splitlines():
            row = row.strip()
            if row and row not in seen:
                seen.add(row)
                rows.append(row)
    return rows


HR_PROJECT_ID = 'hr'
HR_GITLAB_PROJECT = 2080


def is_hr_chain(task, spec=None):
    """Only the HR notification chain (project hr + MR project 2080) opts into
    structured-handoff report rendering; every other project keeps its old path."""
    if str((task or {}).get('project_id') or '') != HR_PROJECT_ID:
        return False
    mr = spec if spec is not None else (((task or {}).get('project') or {}).get('mr_review') or {})
    try:
        return int((mr or {}).get('project_id') or 0) == HR_GITLAB_PROJECT
    except (TypeError, ValueError):
        return False


def _task_event_details(store, task_id, kind):
    if store is None or not task_id:
        return []
    try:
        rows = store.db.execute(
            'SELECT detail FROM events WHERE task_id=? AND kind=? ORDER BY id',
            (task_id, kind)).fetchall()
    except Exception:                       # noqa: BLE001 - no store/no table means no evidence
        return []
    out = []
    for row in rows:
        try:
            raw = row['detail'] if isinstance(row, dict) or hasattr(row, 'keys') else row[0]
            out.append(json.loads(raw))
        except Exception:                   # noqa: BLE001 - malformed row is not evidence
            out.append(None)
    return out


def _hr_facts_from_view(view, source):
    payload = view.get('payload') or {}
    verdict = view.get('verdict')
    author = [str(x).strip() for x in (view.get('author_items') or []) if str(x).strip()]
    manual = [str(x).strip() for x in (view.get('manual_items') or []) if str(x).strip()]
    technical = [str(x).strip() for x in (view.get('technical_items') or []) if str(x).strip()]
    anomaly = None
    if verdict == 'BLOCKED' and not (author or manual or technical):
        anomaly = 'BLOCKED 判定未列出可提取的作者/人工/技术明细'
    return {'mode': 'handoff', 'source': source, 'verdict': verdict,
            'author_items': author, 'manual_items': manual,
            'technical_items': technical, 'anomaly': anomaly, 'view': view,
            'role': str(payload.get('role') or ''),
            'errors': list(view.get('errors') or [])}


def hr_facts(store, task, spec=None, settings_now=None):
    """Trusted verdict/items for the HR chain from persisted handoff evidence.

    The Router's own ``review_handoff`` event (canonical block) is re-validated
    against this task's pinned task/attempt/MR/head binding; if no event exists, a
    single terminal bound fence in the summary is validated the same way. Missing,
    invalid or misbound handoff evidence is an anomaly and is never backfilled from
    prose. Only an explicitly pre-handoff legacy report (no event, no fence and no
    version-1 handoff-era policy) keeps prose parsing."""
    task = task or {}
    spec = spec or ((task.get('project') or {}).get('mr_review') or {})
    policy = (task.get('project') or {}).get('policy') or None
    require_tests = bool((policy or {}).get('require_tests', True))
    mr = spec
    errors = []
    events = _task_event_details(store, task.get('id'), 'review_handoff')
    for detail in reversed(events):
        if not isinstance(detail, dict):
            errors.append('malformed-review_handoff-event')
            continue
        view = hr_handoff.consume_stored(
            detail.get('payload'), task_id=task.get('id'), attempt=task.get('attempt'),
            mr=mr, role='reviewer', event_verdict=detail.get('verdict'),
            require_tests=require_tests, policy=policy,
            local_gate_allowed=handoff.local_gate_allowed(mr), stored=True)
        if view['valid'] and view['verdict']:
            return _hr_facts_from_view(view, 'event')
        errors.extend(view.get('errors') or ['handoff-verdict-missing'])
    if events:
        return {'mode': 'anomaly', 'source': 'event', 'verdict': None,
                'author_items': [], 'manual_items': [], 'technical_items': [],
                'anomaly': 'review_handoff 事件无效或错绑：'
                           + '; '.join(str(x) for x in errors[:6]),
                'view': None, 'errors': errors}
    summary = str(task.get('summary') or '')
    if hr_handoff.has_handoff_candidate(summary):
        view = hr_handoff.consume_stored(
            summary, task_id=task.get('id'), attempt=task.get('attempt'), mr=mr,
            role='reviewer', require_tests=require_tests, policy=policy,
            local_gate_allowed=handoff.local_gate_allowed(mr), stored=False)
        if view['valid'] and view['verdict']:
            return _hr_facts_from_view(view, 'summary')
        details = (view.get('errors') or view.get('pass_errors') or ['verdict-missing'])[:6]
        return {'mode': 'anomaly', 'source': 'summary', 'verdict': None,
                'author_items': [], 'manual_items': [], 'technical_items': [],
                'anomaly': '报告内交接块无效或错绑：'
                           + '; '.join(str(x) for x in details),
                'view': None, 'errors': list(view.get('errors') or [])}
    policy_version = (policy or {}).get('version') if isinstance(policy, dict) else None
    marker = re.search(r'^ROUTER_REVIEW:\s*(?:PASS|BLOCKED)\b', summary, re.M) is not None
    if policy_version != 1 and marker:
        return {'mode': 'legacy', 'source': 'prose', 'verdict': None,
                'author_items': [], 'manual_items': [], 'technical_items': [],
                'anomaly': None, 'view': None, 'errors': []}
    return {'mode': 'anomaly', 'source': None, 'verdict': None,
            'author_items': [], 'manual_items': [], 'technical_items': [],
            'anomaly': '新交接缺失：绑定任务未携带可校验的 review_handoff 事件或交接块',
            'view': None, 'errors': []}


def hr_conclusion(facts):
    """Reader-facing conclusion derived only from the validated structured facts."""
    if not facts or facts.get('mode') == 'legacy':
        return None
    verdict = facts.get('verdict')
    anomaly = facts.get('anomaly')
    if verdict == 'PASS' and not anomaly:
        return 'PASS（评审通过）'
    if verdict == 'BLOCKED':
        if anomaly:
            return 'BLOCKED（问题明细提取异常，详见完整报告）'
        return 'BLOCKED（评审未通过，未合并）'
    return '问题明细提取异常（交接缺失/无效/错绑，未从正文推断结论）'


def hr_short_pass(facts):
    return bool(facts and facts.get('mode') == 'handoff'
                and facts.get('verdict') == 'PASS' and not facts.get('anomaly')
                and not (facts.get('author_items') or facts.get('manual_items')
                         or facts.get('technical_items')))


def _ensure_hr_alerts(store, task, spec, facts, now=None):
    """Dedup maintenance-thread alerts for HR anomalies / technical blockers.

    Never sent to the business channel and never counted as author problems; the
    admin_alert dedup key is (project, MR, problem), so retries only bump the count."""
    if store is None or not facts or facts.get('mode') == 'legacy':
        return []
    if not is_hr_chain(task, spec):
        return []
    context = None

    def _ctx():
        nonlocal context
        if context is None:
            context = admin_alert._task_context(task)
            context.update({'project': 'hr', 'project_id': HR_GITLAB_PROJECT,
                            'head': str((spec or {}).get('head') or context.get('head') or ''),
                            'web_url': (spec or {}).get('web_url') or context.get('web_url') or ''})
        return context

    raised = []
    anomaly = facts.get('anomaly')
    if anomaly:
        try:
            admin_alert.enqueue(store, _ctx(), stage='report_handoff',
                                problem='report_handoff_anomaly',
                                error='%s（task=%s attempt=%s）'
                                      % (anomaly, task.get('id'), task.get('attempt')),
                                now=now)
            raised.append('report_handoff_anomaly')
        except Exception:                  # noqa: BLE001 - report publication continues
            logging.warning('HR handoff anomaly alert registration failed', exc_info=True)
    tech = [str(x).strip() for x in (facts.get('technical_items') or []) if str(x).strip()]
    if tech:
        try:
            admin_alert.enqueue(store, _ctx(), stage='report_handoff',
                                problem='report_technical_blockers',
                                error='技术故障（非作者问题）%d 项：%s'
                                      % (len(tech), ' | '.join(tech)),
                                now=now)
            raised.append('report_technical_blockers')
        except Exception:                  # noqa: BLE001 - report publication continues
            logging.warning('HR technical blocker alert registration failed', exc_info=True)
    return raised


def _hr_comment_structured(facts):
    lines = []
    anomaly = facts.get('anomaly')
    author = facts.get('author_items') or []
    manual = facts.get('manual_items') or []
    tech = facts.get('technical_items') or []
    if anomaly:
        lines += ['### 问题明细提取异常', '', '> ' + str(anomaly),
                  '> 未从报告正文推断 PASS/BLOCKED 或归属事项；请平台方核对结构化交接产物。', '']
    if author:
        lines += ['### 需要作者处理（%d 项）' % len(author), '']
        lines += ['- ' + row for row in author] + ['']
    if manual:
        lines += ['### 需人工判断（非作者问题，%d 项）' % len(manual), '']
        lines += ['- ' + row for row in manual] + ['']
    if tech:
        lines += ['### 技术说明（平台/环境事实，非作者问题，%d 项）' % len(tech), '']
        lines += ['- ' + row for row in tech] + ['']
        lines += ['> 已同步维护线程告警 @user001；技术故障不计为作者问题。', '']
    if not lines:
        lines += ['### 未列出可归属事项', '', '（详见完整报告）', '']
    return lines


def _compose_hr_comment(task, spec, settings_now, facts, banner, raw_summary):
    project = int(spec.get('project_id') or 2080)
    iid = int(spec['iid'])
    sha = str(spec['head'])
    stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())
    conclusion = hr_conclusion(facts)
    report = formal_report(redact(handoff.strip_block(str(raw_summary or ''))))
    lines = [marker(project, iid, sha)]
    if banner:
        lines += ['', '> ' + str(banner).strip()]
    lines += [
        '',
        '## AgentStack 最终审核报告',
        '',
        '- 项目：%s（project %s）' % (settings_now.get('project_path') or 'n/a', project),
        '- MR：!%s「%s」' % (iid, str(spec.get('mr_title') or '')),
        '- 链接：%s' % (spec.get('web_url') or '未登记'),
        '- 被审 head：`%s`' % sha,
        '- 目标分支：%s（基线 %s）' % (spec.get('target') or 'dev', spec.get('base') or 'dev'),
        '- 任务：task %s｜attempt %s' % (task.get('id'), task.get('attempt')),
        '- 结论：%s' % conclusion,
        '- 生成时间：%s' % stamp,
    ]
    if hr_short_pass(facts):
        lines += ['', SHORT_PASS, '', marker(project, iid, sha)]
        return '\n'.join(lines)
    lines += ['']
    lines += _hr_comment_structured(facts)
    if not report:
        report = '（未提供可读报告正文，见任务 summary 与频道记录）'
    details = '<details open>' if len(report) <= DETAILS_OPEN_LIMIT else '<details>'
    details_title = ('完整脱敏审核报告' if not facts.get('anomaly')
                     else '原始报告正文（仅供排查，不作为结论/事项来源）')
    lines += [details,
              '<summary>%s</summary>' % details_title,
              '',
              report,
              '',
              '</details>',
              '',
              marker(project, iid, sha)]
    return '\n'.join(lines)


def _compose_hr_summary(task, spec, note, settings_now, banner, facts):
    project = int(spec.get('project_id') or 2080)
    iid = int(spec['iid'])
    sha = str(spec['head'])
    conclusion = hr_conclusion(facts)
    key = mm_key(project, iid, sha)
    title = str(spec.get('mr_title') or '')
    if conclusion.startswith('PASS'):
        head = '✅ MR !%s「%s」%s' % (iid, title, conclusion)
    elif conclusion.startswith('BLOCKED'):
        head = '🛑 MR !%s「%s」评审未通过，未合并' % (iid, title)
    else:
        head = '⚠️ MR !%s「%s」审核结果异常：%s' % (iid, title, conclusion)
    lines = [head, '被审 head：%s' % sha, '结论：%s' % conclusion]
    if banner:
        lines.append(str(banner).strip())
    footer = ['完整报告（本 MR 评论）：%s' % note['url'],
              '评论作者：%s｜task %s｜attempt %s'
              % (note.get('author'), task.get('id'), task.get('attempt'))]
    budget = post_budget(key) - MM_RESERVE - sum(len(x) + 1 for x in lines + footer)
    body = []
    anomaly = facts.get('anomaly')
    author = facts.get('author_items') or []
    manual = facts.get('manual_items') or []
    tech = facts.get('technical_items') or []
    if anomaly:
        body += ['问题明细提取异常：%s' % anomaly,
                 '未从报告正文推断结论或事项（详见完整报告）。']
    else:
        total = len(author) + len(manual)
        if total:
            body.append('问题 %d 项（作者 %d／人工 %d；技术故障不计入）：'
                        % (total, len(author), len(manual)))
        elif facts.get('verdict') == 'PASS':
            body.append('未发现需处理问题（作者 0／人工 0；技术故障不计入）。')
        else:
            body.append('未列出可归属事项（详见完整报告）。')
        remaining = max(200, budget) - 120
        if author:
            body.append('需作者处理（%d 项）：' % len(author))
            clipped = clip_items(author, max(160, remaining - 60))
            body.extend(clipped.splitlines())
            remaining -= len(clipped) + 40
        if manual:
            body.append('需人工判断（非作者问题，%d 项）：' % len(manual))
            clipped = clip_items(manual, max(120, remaining - 60))
            body.extend(clipped.splitlines())
    if tech:
        body.append('技术说明：%d 项平台/技术故障（非作者问题，已同步维护线程 @user001）。'
                    % len(tech))
    lines.extend(body)
    lines += footer
    return key, '\n'.join(lines)


def formal_report(summary):
    """Only what a reader needs: no internal markers, no acceptance filler,
    no blank runs and no immediately repeated line. Nothing else is dropped, so
    a real problem can never disappear from the comment."""
    rows = []
    for raw in str(summary or '').splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if stripped.startswith(DEBUG_LINE_PREFIXES) or any(x in line for x in FIXTURE_MARKERS):
            continue
        if not stripped:
            if not rows or not rows[-1].strip():
                continue
        elif rows and line == rows[-1]:
            continue
        rows.append(line)
    while rows and not rows[-1].strip():
        rows.pop()
    return '\n'.join(rows)


def is_short_pass(summary, status):
    """A PASS with no author-action items needs one line, not a report body."""
    return conclusion_of(summary, status).startswith('PASS') and not actionable_items(summary)


def compose_comment(task, spec, settings_now, banner=None, facts=None, store=None):
    """The complete sanitized report, bound to the reviewed SHA."""
    if is_hr_chain(task, spec):
        if facts is None:
            facts = hr_facts(store, task, spec, settings_now)
        if facts.get('mode') != 'legacy':
            return _compose_hr_comment(task, spec, settings_now, facts, banner,
                                       task.get('summary'))
    project = int(spec.get('project_id') or 2080)
    iid = int(spec['iid'])
    sha = str(spec['head'])
    summary = redact(str(task.get('summary') or ''))
    report = formal_report(summary)
    stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())
    lines = [marker(project, iid, sha)]
    if banner:
        lines += ['', '> ' + str(banner).strip()]
    lines += [
        '',
        '## AgentStack 最终审核报告',
        '',
        '- 项目：%s（project %s）' % (settings_now.get('project_path') or 'n/a', project),
        '- MR：!%s「%s」' % (iid, str(spec.get('mr_title') or '')),
        '- 链接：%s' % (spec.get('web_url') or '未登记'),
        '- 被审 head：`%s`' % sha,
        '- 目标分支：%s（基线 %s）' % (spec.get('target') or 'dev', spec.get('base') or 'dev'),
        '- 任务：task %s｜attempt %s' % (task.get('id'), task.get('attempt')),
        '- 结论：%s' % conclusion_of(summary, task.get('status')),
        '- 生成时间：%s' % stamp,
    ]
    if is_short_pass(summary, task.get('status')):
        lines += ['', SHORT_PASS, '', marker(project, iid, sha)]
        return '\n'.join(lines)
    if not report:
        report = '（未提供可读报告正文，见任务 summary 与频道记录）'
    # Long evidence stays collapsible; a short report stays open. Neither path
    # truncates: formal_report only removes markers/fixtures/blank repeats.
    details = '<details open>' if len(report) <= DETAILS_OPEN_LIMIT else '<details>'
    lines += ['', details,
              '<summary>完整脱敏审核报告</summary>',
              '',
              report,
              '',
              '</details>',
              '',
              marker(project, iid, sha)]
    return '\n'.join(lines)


def compose_summary(task, spec, note, settings_now, banner=None, facts=None, store=None):
    """One MM post: verdict, head, problem count/highlights, direct note link."""
    if is_hr_chain(task, spec):
        if facts is None:
            facts = hr_facts(store, task, spec, settings_now)
        if facts.get('mode') != 'legacy':
            return _compose_hr_summary(task, spec, note, settings_now, banner, facts)
    project = int(spec.get('project_id') or 2080)
    iid = int(spec['iid'])
    sha = str(spec['head'])
    summary = str(task.get('summary') or '')
    conclusion = conclusion_of(summary, task.get('status'))
    items = actionable_items(summary)
    key = mm_key(project, iid, sha)
    head = ('🛑 MR !%s「%s」评审未通过，未合并' % (iid, str(spec.get('mr_title') or ''))
            if conclusion.startswith('BLOCKED') else
            '✅ MR !%s「%s」%s' % (iid, str(spec.get('mr_title') or ''), conclusion))
    lines = [head, '被审 head：%s' % sha, '结论：%s' % conclusion]
    if banner:
        lines.append(str(banner).strip())
    lines.append('问题 %d 项：' % len(items))
    footer = ['完整报告（本 MR 评论）：%s' % note['url'],
              '评论作者：%s｜task %s｜attempt %s' % (note.get('author'), task.get('id'), task.get('attempt'))]
    budget = post_budget(key) - MM_RESERVE - sum(len(x) + 1 for x in lines + footer)
    items_text = clip_items(items, max(200, budget)) if items else '未列出可归属事项（详见完整报告）'
    lines.append(items_text)
    lines += footer
    return key, '\n'.join(lines)


def pending_tasks(store, settings_now, task_ids=None, now=None):
    """Review results whose (comment, summary) pair is not complete yet.

    Yields ``(task, spec, note_record)``: ``note_record`` is the durable comment
    completion record when the note is already published, ``None`` when the note
    still has to be written. A head is only dropped once both halves are durable
    and the summary is marked sent, so a crash in between comes back as "resume
    the summary" instead of "already done"."""
    now = int(now if now is not None else time.time())
    rows = []
    for task in store.tasks():
        if task.get('status') not in TERMINAL_REVIEW:
            continue
        if task_ids and task.get('id') not in task_ids:
            continue
        spec = (task.get('project') or {}).get('mr_review') or {}
        if not spec.get('iid') or not spec.get('head'):
            continue
        project = int(spec.get('project_id') or 0)
        if project not in settings_now['project_ids']:
            continue
        attempt = task.get('attempt')
        if not store.meta(defer_key(task['id'], attempt)):
            continue        # never comment on results finished before this mode
        iid, sha = int(spec['iid']), str(spec['head'])
        note = store.meta(note_key(project, iid, sha))
        if note:
            summary = store.meta(summary_key(project, iid, sha)) or {}
            if summary.get('state') == 'sent':
                continue    # both halves are done
        failure = store.meta(fail_key(project, iid, sha)) or {}
        if failure.get('next_at') and int(failure['next_at']) > now:
            continue
        rows.append((task, spec, note))
    return rows


def record_failure(store, task, spec, problem, error, now=None):
    now = int(now if now is not None else time.time())
    key = fail_key(int(spec.get('project_id') or 0), int(spec['iid']), str(spec['head']))
    previous = store.meta(key) or {}
    rounds = int(previous.get('rounds') or 0) + 1
    record = {'rounds': rounds, 'problem': problem, 'error': str(error)[:400],
              'at': now, 'next_at': now + min(60 * (2 ** min(rounds, 4)), 900),
              'state': 'pending'}
    store.set_meta(key, record)
    try:
        context = admin_alert._task_context(task)
        context.update({'head': str(spec.get('head')),
                        'web_url': spec.get('web_url') or context.get('web_url'),
                        'note_state': 'pending'})
        admin_alert.enqueue(store, context, stage='report_publish', problem=problem,
                            error=error, now=now)
    except Exception:                      # noqa: BLE001 - the failure record above is authoritative
        logging.warning('report alert registration failed', exc_info=True)
    return record


def publish_pending(store, notes, deliver, stopping=None, task_ids=None,
                    banner=None, settings_now=None, now=None, dry_run=False,
                    update=None, find=None):
    """One cycle: comment first, summary second, never the other way round.

    Each half keeps its own durable completion state, and the summary intent
    (route, dedup key, exact text) is stored before the outbox insert. A crash
    anywhere between the remote comment and the delivered summary therefore
    resumes as "reuse the comment, finish the summary" instead of going silent.

    Exactly one final notice leaves per head. A PASS that also carries merge
    authority waits for the MRManager verdict (MERGE_WAIT_S, or
    MERGE_QUEUE_GRACE_S while no intent exists yet) and reports it inside that
    same notice; a merge that was refused or is unconfirmed is stated as such."""
    settings_now = settings_now or settings({})
    stamp = int(now if now is not None else time.time())
    results = []
    if update is not None:
        # A merge that landed after the verdict went out is an edit, not a new post.
        # Its problems are this cycle's problems: an edit that cannot be applied is
        # not allowed to leave report_health at 'connected'.
        for flushed in flush_merge_updates(store, update, find, now=stamp):
            trouble = flushed.get('problem') or flushed.get('error')
            if flushed.get('state') in ('unlocatable', 'pending') and trouble:
                results.append({'task_id': flushed.get('task_id'), 'iid': flushed.get('iid'),
                                'sha': flushed.get('sha'), 'head': flushed.get('head'),
                                'note': 'blocked', 'problem': str(trouble)[:120]})
                break
    for task, spec, note in pending_tasks(store, settings_now, task_ids=task_ids, now=now):
        if stopping is not None and stopping.is_set():
            break
        project = int(spec.get('project_id') or 2080)
        iid = int(spec['iid'])
        sha = str(spec['head'])
        hr = is_hr_chain(task, spec)
        facts = hr_facts(store, task, spec, settings_now) if hr else None
        nkey = note_key(project, iid, sha)
        skey = summary_key(project, iid, sha)
        # A per-task banner lets an acceptance test be labelled on every surface
        # (note and summary) without editing the shared config.
        task_banner = store.meta('report.banner:' + task['id']) or banner
        route = _route(task)
        merge = store.meta(merge_result_key(project, iid, sha)) or {}
        text = None
        if note is not None:
            record = note      # the comment exists: reuse its record, never rewrite it
        else:
            body = compose_comment(task, spec, settings_now, banner=task_banner,
                                   facts=facts, store=store)
            if dry_run:
                results.append({'task_id': task['id'], 'iid': iid, 'sha': sha,
                                'note': 'dry-run', 'comment_chars': len(body)})
                continue
            record = _publish_or_adopt(notes, store, task, spec, project, iid, sha,
                                       body, now=now)
            if record.get('problem'):
                if not merge.get('text'):
                    results.append(record)
                    continue
                # The MR reached its merge outcome before this head's comment could
                # be written (or the comment can no longer be written). Never invent
                # a historical comment, but never go silent about the merge either.
                record = {'note_id': None, 'url': '', 'author': '',
                          'action': 'blocked', 'head_after': sha,
                          'problem': record['problem']}
                text = merge_final_text(merge['text'], None, task, spec)
            else:
                store.set_meta(nkey, record)      # the comment half is now durable
        if hr:
            _ensure_hr_alerts(store, task, spec, facts, now=stamp)
        prior = store.meta(skey) or {}
        key = mm_key(project, iid, sha)
        if text is None and not merge.get('text') and _pass_with_merge(task, spec, facts, store):
            base = prior.get('await_text')
            if not base:
                base = compose_summary(task, spec, record, settings_now,
                                       banner=task_banner, facts=facts, store=store)[1]
            parked = prior.get('state') == 'awaiting_merge'
            composed_at = int(prior.get('composed_at') or 0) if parked else stamp
            wait_limit = MERGE_WAIT_S if _merge_intent(store, task) else MERGE_QUEUE_GRACE_S
            if stamp - composed_at < wait_limit:
                store.set_meta(skey, {'state': 'awaiting_merge', 'key': key, 'text': base,
                                      'await_text': base, 'route': route,
                                      'task_id': task['id'], 'project': project,
                                      'iid': iid, 'sha': sha, 'composed_at': composed_at})
                results.append({'task_id': task['id'], 'iid': iid, 'sha': sha,
                                'note': record.get('action'),
                                'note_id': record['note_id'], 'note_url': record['url'],
                                'author': record['author'],
                                'head_after': record['head_after'],
                                'mm_key': key, 'mm_delivered': False,
                                'mm_state': 'awaiting-merge', 'merge_wait_s': wait_limit})
                continue
            # Bounded wait is over: report the review verdict, never a merge claim.
            text = base
            prior = {}
        if text is None:
            if merge.get('text'):
                text = merge_final_text(merge['text'], record, task, spec)
            elif prior.get('key') == key and prior.get('text'):
                # Reuse the exact text a crash left behind: never compose a second,
                # slightly different summary for the same reviewed head.
                text = prior['text']
            else:
                key, text = compose_summary(task, spec, record, settings_now,
                                            banner=task_banner, facts=facts, store=store)
                prior = {}
        sent_row = store.outbox_by_key(key)
        if sent_row and sent_row.get('sent'):
            # The post went out; only the local completion flag was lost.
            store.set_meta(skey, dict(prior, key=key, text=text, route=route,
                                      task_id=task['id'], state='sent',
                                      outbox_id=sent_row['id'],
                                      sent_at=int(time.time())))
            results.append({'task_id': task['id'], 'iid': iid, 'sha': sha,
                            'note': record.get('action'), 'note_id': record['note_id'],
                            'note_url': record['url'], 'author': record['author'],
                            'head_after': record['head_after'], 'mm_key': key,
                            'mm_delivered': True, 'mm_state': 'already-sent'})
            continue
        intent = dict(prior, key=key, text=text, route=route, task_id=task['id'],
                      project=project, iid=iid, sha=sha, state='composed',
                      composed_at=int(time.time()))
        store.set_meta(skey, intent)      # durable BEFORE the outbox insert
        outbox_id = store.enqueue_notice(route, text, key, task['id'])
        store.set_meta(skey, dict(intent, state='queued', outbox_id=outbox_id))
        if deliver is not None:
            try:
                deliver(key)
            except Exception as exc:                      # noqa: BLE001 - MM retry is separate
                record_failure(store, task, spec, 'report_summary_failed', exc, now=now)
        # The outbox row is the delivery record, not the absence of an exception:
        # a row that was never sent stays queued (or blocked) even when the
        # delivery call quietly skipped it.
        state, reason = _delivery_state(store, key, outbox_id)
        store.set_meta(skey, dict(intent, state=state, outbox_id=outbox_id,
                                  mm_state=state, mm_reason=reason,
                                  sent_at=int(time.time()) if state == 'sent' else None))
        results.append({'task_id': task['id'], 'iid': iid, 'sha': sha,
                        'note': record.get('action'), 'note_id': record['note_id'],
                        'note_url': record['url'], 'author': record['author'],
                        'head_after': record['head_after'], 'mm_key': key,
                        'mm_delivered': state == 'sent', 'mm_state': state,
                        'mm_reason': reason})
    return results


def _delivery_state(store, key, outbox_id=None):
    '''What the outbox row itself proves: ``sent``, ``blocked`` or still ``queued``.

    A caller-supplied ``deliver`` is only an attempt; the row's sent flag is the
    completion. A blocked row reports the operator-facing reason it recorded, so
    the caller can tell "not sent yet" from "not allowed to send".'''
    row = store.outbox_by_key(key)
    if row and row.get('sent'):
        return 'sent', None
    row_id = (row or {}).get('id') or outbox_id
    blocked = store.meta('outbox_blocked:' + str(row_id)) if row_id else None
    if blocked:
        return 'blocked', str(blocked)
    return 'queued', None


def _pass_with_merge(task, spec=None, facts=None, store=None):
    """A PASS verdict that also carries merge authority for this head.

    For the HR chain the verdict comes from the validated handoff facts, never from
    prose; an anomaly is never a PASS. Legacy explicitly pre-handoff HR records and
    every non-HR project keep the historical text-based check."""
    spec = spec if spec is not None else (
        ((task.get('project') or {}).get('mr_review') or {}))
    if is_hr_chain(task, spec):
        facts = facts or hr_facts(store, task, spec)
        if facts.get('mode') == 'anomaly':
            return False
        if facts.get('mode') == 'handoff':
            if facts.get('verdict') != 'PASS' or facts.get('anomaly'):
                return False
        elif facts.get('mode') == 'legacy':
            if not conclusion_of(task.get('summary'), task.get('status')).startswith('PASS'):
                return False
        else:
            return False
    elif not conclusion_of(task.get('summary'), task.get('status')).startswith('PASS'):
        return False
    from .store import _merge_authorized
    return _merge_authorized(task)


def _publish_or_adopt(notes, store, task, spec, project, iid, sha, body, now=None):
    """Adopt the note a lost response already created, else publish exactly one.

    A crash between GitLab applying the note and this process storing the record
    must not create a second comment: the marker lookup is the authority for
    "this head already has its report"."""
    find = getattr(notes, 'find', None)
    try:
        existing = find(project, iid, sha) if find is not None else None
        if existing:
            return existing
        return notes.publish(project, iid, sha, body)
    except NotesIdentityError as exc:
        problem, error = 'report_identity', exc
    except NotesHeadDrift as exc:
        problem, error = 'report_head_drift', exc
    except NotesTooLarge as exc:
        problem, error = 'report_too_large', exc
    except (NotesUnavailable, Exception) as exc:          # noqa: BLE001 - stays pending
        problem, error = 'report_publish_failed', exc
    record_failure(store, task, spec, problem, error, now=now)
    return {'task_id': task['id'], 'iid': iid, 'sha': sha, 'note': 'blocked',
            'problem': problem, 'error': str(error)[:200]}


def _route(task):
    from .store import _broadcast_route
    return _broadcast_route(task.get('reply_to') or {})
