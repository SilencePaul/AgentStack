"""Durable queue. Every mutation is serialized in a SQLite write transaction."""
import json
import logging
import re
import math
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .handoff import normalise_policy
from .model_policy import for_role
from .notice_text import MAX_POST_CHARS, clip_items, clip_lines


# Notification-shape helpers: turn verbose reviewer/tool output into a
# one-glance verdict + actionable items so the channel reader can tell
# PASS / BLOCKED / env-failure without opening the report.
_ENV_FAILURE_MARKERS = (
    'no space left on device', 'workspace git operation failed',
    'workspace preparation failed', 'workspace_preparing',
    'winerror 112', 'winerror 267', 'cannot determine git ancestry',
    'unable to write file', 'unable to create file',
    # Recoverable platform faults (2026-12-14 rule): the stack digest moved
    # under a dispatch, the staged-checkout contract was missing, or the
    # worker could not start. The MR was never judged, so these are operator
    # news only -- never a failed verdict the author must act on.
    'isolation stack digest mismatch', 'dispatch is bound to another stack',
    'staged checkout requires', 'workspace handoff failed',
    'worker start failed', 'runner project registry required',
)


def _looks_like_env_failure(summary):
    s = (summary or '').lower()
    return any(k in s for k in _ENV_FAILURE_MARKERS)


# A preparation refusal is an admission decision: the MR was never reviewed, so it
# is neither an environment fault nor a delivery failure and must never be
# announced as one (nor may its author be told to "retrigger" anything).
_POLICY_REFUSAL_MARKERS = (
    'outside the approved author scope', 'outside the approved scope',
    'predates the approved t0', 'authority scope', 'approved scope requires',
    'authorising policy requires', 'derived authorization requires',
    'no verified mm identity registered for author',
    'project paused by standing instruction',
)


def _looks_like_policy_refusal(summary):
    s = (summary or '').lower()
    return any(k in s for k in _POLICY_REFUSAL_MARKERS)


# --- Verdict attribution -----------------------------------------------------
# A reviewer can declare the *category* of a BLOCKED verdict on the verdict line
# itself (`结论：BLOCKED（证据缺口，非代码缺陷）`). That declaration is the only
# attribution the output contract carries, so it decides who owns the gap -- but
# only when no blocking item actually demands an MR-side change. Anything that
# still looks like a code/test/doc/commit action keeps the author verdict, so a
# business defect can never be laundered into a technical notice by vocabulary.
_VERDICT_DECLARATION_RE = re.compile(
    r'(?:结论|判定|verdict)\s*[：:]?\s*\*{0,2}\s*(?:ROUTER_REVIEW\s*[：:]?\s*)?BLOCKED'
    r'\s*\*{0,2}\s*[（(]([^）)]{1,120})[)）]', re.IGNORECASE)
_NON_CODE_DEFECT_RE = re.compile(
    r'(非代码缺陷|证据缺口|环境事实|执行环境|平台侧|平台方|Router\s*侧|权限缺证|缺证)',
    re.IGNORECASE)
# An item counts against the author only if it demands a change to something
# inside the MR: an action verb *and* an MR-side object. Naming a directory or a
# test while explaining a missing pipeline result is not such a demand.
_AUTHOR_CHANGE_DEMAND_RE = re.compile(
    r'(补|修正|修改|订正|移动|删除|新增|重做|重写|调整|添加|撤回|改名|重命名|拆分|应改|改为)',
    re.IGNORECASE)
_AUTHOR_SIDE_OBJECT_RE = re.compile(
    r'(代码|逻辑|实现|接口|字段|样式|组件|配置项|用例|单测|测试|文档|注释|描述|标题|文件名'
    r'|目录|位置|提交|revert|脚本|产物|工件|命名|拼写)',
    re.IGNORECASE)
# The reviewer's own advisory marker: never the reason a verdict is BLOCKED.
_NON_BLOCKING_ITEM_RE = re.compile(r'(非阻塞|【建议)', re.IGNORECASE)


def _verdict_declares_non_code_defect(summary):
    """True when the reviewer labels the BLOCKED verdict itself not a code defect."""
    for found in _VERDICT_DECLARATION_RE.finditer(str(summary or '')):
        if _NON_CODE_DEFECT_RE.search(found.group(1)):
            return True
    return False


def _is_author_action_item(line):
    return bool(_AUTHOR_CHANGE_DEMAND_RE.search(line) and _AUTHOR_SIDE_OBJECT_RE.search(line))


def _actionable_items(items):
    return [x for x in items if not _is_positive_line(x)
            and not _NON_BLOCKING_ITEM_RE.search(x)]


def _author_action_items(items):
    """Blocking items the author can still settle inside the MR."""
    return [x for x in _actionable_items(items) if _is_author_action_item(x)]


def _platform_evidence_items(summary):
    """Items nobody but the platform can produce (CI/pipeline/permission/env gaps)."""
    from .diagnostic_reports import redact
    sections, _ = _parse_review_sections(summary)
    kept = [x for x in sections['technical'] if not _is_positive_line(x)]
    for line in _actionable_items(sections['author'] + sections['manual']):
        if not _is_author_action_item(line):
            kept.append(line)
    return redact(clip_items(kept, 6000)) if kept else ''


# --- Review-report section parsing -------------------------------------------
# Reviewer reports are structured: baseline/evidence sections are positive
# context, "需作者处理" lists real business blocks, and "需人工/Lead 判断" lists
# decisions that are explicitly NOT the author's fault. Classification and
# extraction must respect that structure instead of keyword-sniffing the whole
# document, otherwise a positive baseline bullet or a secondary manual section
# hijacks the verdict.
_MD_HEADER_RE = re.compile(r'^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$')
_ITEM_RE = re.compile(r'^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$')
_HEADER_KEYWORDS_RE = re.compile(
    r'(需(?:要)?作者|作者(?:处理|修复|行动)|待作者|需人工|人工判断|'
    r'人工[/／]\s*Lead|Lead\s*判断|请人裁定|人裁定|人工定性|非作者责任|'
    r'技术|环境|Router\s*侧|平台方|Actionable|Action\s*items|'
    r'待处理|处理事项|需处理|BLOCKED|infrastructure)',
    re.IGNORECASE,
)


def _header_label(line):
    """Return the section header text if *line* opens a labelled section.

    Handles markdown headings (## 四、需作者处理) and inline labels ending in a
    colon (需要作者处理：). A list item such as '- **x**：...' is never a header."""
    m = _MD_HEADER_RE.match(line)
    if m:
        return m.group(1).strip()
    if _ITEM_RE.match(line):
        return None
    s = line.strip()
    if s.endswith('：') or s.endswith(':'):
        label = s[:-1].strip().strip('*').strip()
        if label and len(label) <= 60 and _HEADER_KEYWORDS_RE.search(label):
            return label
    return None


def _section_kind(header):
    """Map a section header to author / manual / technical (None = neutral)."""
    h = header or ''
    if re.search(r'(需人工|人工判断|人工[/／]\s*Lead|Lead\s*判断|请人裁定|人裁定|'
                 r'人工定性|非作者责任)', h, re.IGNORECASE):
        return 'manual'
    if re.search(r'(需(?:要)?作者|作者(?:处理|修复|行动)|待作者|Actionable|Action\s*items|'
                 r'待处理|处理事项|需处理|BLOCKED)', h, re.IGNORECASE):
        return 'author'
    if re.search(r'(技术|环境|Router\s*侧|平台方|infrastructure|'
                 r'证据缺口|未能独立验证|无法独立验证|未能核实|无法核实|待核实|'
                 r'无法验证|未能验证|无法取得|无法观测|未证实|不当作结论|不作为结论)',
                 h, re.IGNORECASE):
        return 'technical'
    return None


def _parse_review_sections(summary):
    """Split a review report into verdict-role sections.

    Returns ({kind: [item lines]}, present_kinds). Only bullet/numbered items are
    collected; free prose inside a section is ignored."""
    sections = {'author': [], 'manual': [], 'technical': []}
    present = set()
    current = None
    for line in str(summary or '').splitlines():
        label = _header_label(line)
        if label is not None:
            current = _section_kind(label)
            if current:
                present.add(current)
            continue
        if current is None:
            continue
        m = _ITEM_RE.match(line)
        if m:
            sections[current].append(m.group(1).strip())
    return sections, present


def _explicit_section_items(summary, kind):
    """Items from an explicit section of *kind* only (no whole-document fallback)."""
    from .diagnostic_reports import redact
    sections, present = _parse_review_sections(summary)
    if kind not in present:
        return ''
    kept = [x for x in sections[kind] if not _is_positive_line(x)]
    return redact(clip_items(kept, 6000)) if kept else ''


def _explicit_section_text(summary, kind, limit=600):
    """Whole text of an explicit section of *kind*, prose included.

    `_parse_review_sections` only keeps bullets, but a reviewer's evidence gap is
    usually written as a paragraph ('sandbox has no node_modules, gate exit 127,
    CI job log 404'). A mixed verdict needs those sentences verbatim, otherwise
    platform-owned facts silently become the author's problem."""
    from .diagnostic_reports import redact
    kept, current, seen = [], None, False
    for line in str(summary or '').splitlines():
        label = _header_label(line)
        if label is not None:
            if current == 'technical' and kind == 'technical':
                break
            current = _section_kind(label)
            if current == kind:
                seen = True
            continue
        if current != kind:
            continue
        s = line.strip()
        if s and not _is_positive_line(s):
            kept.append(s)
    if not seen or not kept:
        return ''
    return redact('\n'.join(kept)[:limit])


def _classify_blocked(summary):
    """Business refusal vs technical/infrastructure vs manual judgment.

    A real author-action section wins over a secondary '需人工判断' section, so a
    business BLOCKED never degrades into '需人工判断（非作者问题）'. Explicit
    infrastructure failures still classify as technical. So does a BLOCKED the
    reviewer *declares* to be an evidence gap / non-code defect, but only while
    no blocking item demands an MR-side change: the author keeps the verdict
    whenever there is something left for the author to do. Only when the report
    has no structure do we fall back to keyword sniffing."""
    s = summary or ''
    sections, present = _parse_review_sections(s)
    author_items = [x for x in sections['author'] if not _is_positive_line(x)]
    manual_items = [x for x in sections['manual'] if not _is_positive_line(x)]
    if _looks_like_env_failure(s):
        return 'technical'
    if _verdict_declares_non_code_defect(s) and not manual_items \
            and not _author_action_items(author_items):
        return 'technical'
    if author_items:
        return 'author'
    if manual_items:
        return 'manual'
    if 'technical' in present:
        return 'technical'
    # No explicit structure: legacy keyword scan.
    if re.search(r'(权限|Router\s*侧|平台方|环境异常|工具错误|无法读取|infrastructure|'
                 r'permission\s+denied|workspace)', s, re.IGNORECASE):
        return 'technical'
    if re.search(r'(人工判断|需人工|需确认|需求语义|语义疑点|由人决定|人工决定|无法自动判定|SOP)',
                 s, re.IGNORECASE):
        return 'manual'
    return 'author'


def _superseded_by_newer_head(db, task_id, source_key):
    """True when a different head-SHA event for the same MR already exists.

    Polling submits one task per (iid, sha); when the MR head moves, the old
    queued/running task is doomed to fail the SHA guard. If a successor event
    already landed (or already reviewed this MR), the old failure carries no
    information: suppress its notification and let the successor speak.
    Only gitlab-mr source keys are considered; anything else is never quieted."""
    if not (source_key or '').startswith('gitlab-mr:'):
        return False
    prefix = source_key.rsplit(':', 1)[0] + ':'
    row = db.execute(
        "SELECT 1 FROM tasks WHERE source_key LIKE ? AND source_key<>? AND id<>? "
        "AND status IN ('queued','running','succeeded','reported_unverified') LIMIT 1",
        (prefix + '%', source_key, task_id)).fetchone()
    return row is not None


# Statuses after which a task workspace copy is no longer needed.
TERMINAL_STATUSES = ('succeeded', 'reported_unverified', 'failed', 'timed_out',
                     'interrupted', 'cancelled', 'review_blocked',
                     'cleanup_unproven')


# A bullet counts as actionable only if it flags a problem. Positive evidence
# ("13 passed", "no regression", "compliant") should not appear in the
# "需要作者处理" list even though the reviewer wrote it in the same report.
_ACTIONABLE_RE = re.compile(
    r'(STALE|落后|冲突|阻塞|不可|未通过|未回归?缺|缺(?:测试|少|失)|问题|风险|'
    r'失败|错误|BLOCKED|需(?:要)?(?:作者)?(?:处理|修复|行动|补)|待(?:修|补|处理)|'
    r'不合规|不通过|not\s+pass|fail(?:ed|ure|s)?\b|missing\b|conflict\b|'
    r'behind\b|stale\b|block(?:ed)?\b)',
    re.IGNORECASE,
)


def _broadcast_route(reply_to):
    """Verdict broadcasts belong on the channel main timeline: drop root_id so
    delivery posts top-level. Question/answer routes keep their root elsewhere."""
    return {k: v for k, v in reply_to.items() if k != 'root_id'}

def _merge_authorized(task):
    """Whether a task carries merge authority, including a rebuilt snapshot.

    ``save_workspace`` rebuilds the project snapshot and the derived
    ``merge_eligible`` bit comes back False; the durable admission fact is the
    task-scoped grant, re-checked against the MR still pinned in the snapshot."""
    spec = (task.get('project') or {}).get('mr_review') or {}
    if spec.get('merge_eligible'):
        return True
    from .business_grant import task_grant
    return task_grant(task, 'merge_mr') is not None


def _merge_takes_over(task, status, summary):
    """True when the merge pipeline will carry this verdict to the reader.

    Suppressing the interim review notice is only safe when the same validated
    PASS that merge admission consumes is on record: a technical failure whose
    prose merely mentions PASS, or an unevidenced handoff, keeps its own notice."""
    if status not in ('succeeded', 'reported_unverified') or not _merge_authorized(task):
        return False
    project = task.get('project') or {}
    spec = project.get('mr_review') or {}
    policy = project.get('policy') or {}
    from .handoff import consume, local_gate_allowed, staged_tree
    view = consume(str(summary or ''), task_id=task.get('id'),
                   attempt=task.get('attempt'), mr=spec, required=True,
                   local_gate_allowed=local_gate_allowed(spec),
                   require_tests=policy.get('require_tests', True), policy=policy,
                   tree=staged_tree(project))
    payload = view.get('payload') or {}
    return bool(view['valid'] and view['verdict'] == 'PASS'
                and payload.get('role') == 'reviewer')


# Statuses that end an attempt without an adopted verdict: whatever the body says
# about PASS was never accepted, so it must not be pasted into a notice as a result.
_UNADOPTED_STATUSES = ('failed', 'timed_out', 'timeout', 'interrupted', 'cancelled',
                       'cleanup_unproven')

_HANDOFF_FENCE_RE = re.compile(r'```[ \t]*router-handoff[\s\S]*?(?:```|$)', re.IGNORECASE)
_VERDICT_LINE_RE = re.compile(
    r'^\s*(?:\*{0,2}ROUTER_REVIEW\s*[：:]|\*{0,2}(?:PASS|BLOCKED)\s*\*{0,2}\s*$)')


def _unadopted_body(summary, budget):
    """Bounded text for an attempt that finished without an adopted verdict.

    The fenced handoff and every ROUTER_REVIEW line are removed, so a PASS nobody
    accepted can never read as this MR's result; the remaining context is whole
    lines only, and the full record stays behind the /diag report pointer."""
    from .diagnostic_reports import redact
    text = _HANDOFF_FENCE_RE.sub('\n', str(summary or ''))
    kept, dropped = [], 0
    for line in text.splitlines():
        if _VERDICT_LINE_RE.search(line):
            dropped += 1
            continue
        kept.append(line)
    body = re.sub(r'\n{3,}', '\n\n', '\n'.join(kept)).strip()
    body = clip_lines(redact(body), max(200, int(budget))) if body else ''
    note = '（本次尝试没有完成，其中的 ROUTER_REVIEW 结论未被采纳，不作为评审结果）'
    if dropped:
        body = (body + '\n' + note) if body else note
    return body or note


def _notice_class(status, summary):
    """The delivery class of one finished attempt at one head.

    Identical outcomes at the same head are the same news (three retries of one
    preparation failure must not post three notices); a different outcome is its
    own class, so a real verdict is never suppressed by an earlier failure."""
    s = str(summary or '')
    if _looks_like_policy_refusal(s):
        return 'policy-refused'
    if status in ('succeeded', 'reported_unverified'):
        return 'succeeded'
    if _looks_like_env_failure(s):
        return 'env-failure'
    if 'ROUTER_REVIEW: BLOCKED' in s:
        return 'blocked-' + _classify_blocked(s)
    if 'ROUTER_REVIEW: PASS' in s:
        return 'unadopted-pass'
    return str(status or 'failed')


def _notice_key(task, status, summary):
    """One notice per (project, MR, reviewed head, outcome class).

    The old key was per attempt, so three retries of the same preparation failure
    posted three identical notices into the channel. A task without a pinned MR
    keeps the attempt-scoped key: two unrelated dev tasks must never collide."""
    spec = (task.get('project') or {}).get('mr_review') or {}
    iid = str(spec.get('iid') or '')
    head = str(spec.get('head') or '').lower()
    if not iid or not head:
        return 'task:%s:attempt:%s' % (task['id'], task.get('attempt') or 0)
    project = re.sub(r'[^A-Za-z0-9_-]', '-', str(task.get('project_id') or 'task'))
    return 'notice:%s:%s:%s:%s' % (project, iid, head[:12], _notice_class(status, summary))


def _status_notice_text(task, subject, status, summary, mr_spec):
    """The one interim status line an owned task would otherwise post.

    The report body is reduced on whole lines, never sliced mid-sentence, and the
    title, verdict, reviewed SHA and MR link always survive: a notice that stops
    halfway through an item reads as if the rest never happened."""
    from .diagnostic_reports import redact
    text = (f"项目 {task['project_id']}\n任务 {task['id']}\n状态 {status}\n"
            f"通过 /diag report {task['id']} 查询脱敏报告和工具报错。")
    if task['reply_to'].get('final_only'):
        tail = ' @ ' + mr_spec['head'][:12] if mr_spec else ''
        header = f"{subject}{tail} · {status}\n"
        link = str((mr_spec or {}).get('web_url') or '')
        budget = max(600, MAX_POST_CHARS - len(header) - len(link) - 200)
        if status in _UNADOPTED_STATUSES:
            text = (header + _unadopted_body(summary, max(400, budget - 200))
                    + '\n\n完整记录：/diag report ' + task['id'])
        else:
            text = header + clip_lines(redact(summary), budget)
        if link:
            text += '\n' + link
    return text


# Apps whose MR review traffic lives in a business channel the author reads. For
# them a real Router-side block is a business fact about that MR and must reach
# that channel; every other app keeps its existing operator-DM-only route.
_CHANNEL_TECHNICAL_APPS = frozenset({'d365-nano'})


_POSITIVE_RE = re.compile(
    r'((?:无|没有|零)(?:新增)?(?:冲突|风险|问题|阻塞|回归|红)|未发现|'
    r'已通过|全部通过|测试通过|PASS\b|all\s+(?:tests?\s+)?pass(?:ed)?|'
    r'no\s+(?:conflict|risk|regression|issue)|compliant|符合要求|满足要求|无需修改)',
    re.IGNORECASE,
)
_HARD_NEG_RE = re.compile(
    r'(失败|错误|阻塞|缺失|需要作者|需作者|待修|待补|不通过|不可合并|not\s+pass|'
    r'fail(?:ed|ure)?\b|missing\b|block(?:ed)?\b|需(?:要)?(?:作者)?(?:处理|修复|行动|补))',
    re.IGNORECASE,
)


def _is_positive_line(line):
    """True for a positive evidence line such as 无冲突 / 零冲突 ✓ / 测试通过.

    Positive phrases and a bare check mark are stripped first, then we look for a
    real residual failure: '无冲突，但单测失败' stays, '零冲突 ✓' is dropped."""
    if not _POSITIVE_RE.search(line) and '✓' not in line:
        return False
    residual = _POSITIVE_RE.sub('', line).replace('✓', '')
    return not _HARD_NEG_RE.search(residual)


def _extract_blocked_items(summary, kind='author'):
    """Pull the reviewer's actionable items out of a ROUTER_REVIEW report.

    When the report has an explicit section for *kind* (author/manual/technical),
    that section is authoritative: baseline/evidence sections and the other roles'
    sections are never mixed in. Only structureless reports fall back to scanning
    bullets. Positive evidence (无冲突/零冲突 ✓/通过/PASS) is never an action."""
    from .diagnostic_reports import redact
    text = str(summary or '')
    sections, present = _parse_review_sections(text)
    if kind in present:
        kept = [x for x in sections[kind] if not _is_positive_line(x)]
        # Explicit author items are the whole point of the notice: keep them
        # complete rather than clipping a later block into an evidence gap.
        return redact(clip_items(kept, 6000)) if kept else ''
    for pat in (
        r'需\s*要?\s*作者\s*(?:处理|修复|行动)[^\n:：]{0,20}[:：]\s*(.+?)(?=\n\s*(?:-{3,}|={3,}|ROUTER_REVIEW|$))',
        r'(?:Actionable|Action items|待处理|处理事项|需处理)[^\n:：]{0,20}[:：]\s*(.+?)(?=\n\s*(?:-{3,}|={3,}|ROUTER_REVIEW|$))',
        r'BLOCKED[^\n:：]{0,20}[:：]\s*(.+?)(?=\n\s*(?:-{3,}|={3,}|ROUTER_REVIEW|$))',
    ):
        m = re.search(pat, text, re.DOTALL | re.IGNORECASE)
        if m:
            body = m.group(1).strip()
            if body:
                kept = [ln.strip() for ln in body.splitlines()
                        if ln.strip() and not _is_positive_line(ln)]
                if not kept:
                    return ''
                return redact(clip_items(kept, 6000))
    lines = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        m = _ITEM_RE.match(s)
        if m:
            item = m.group(1).strip()
            if re.match(r'^[a-f0-9]{12,}\b', item, re.IGNORECASE):
                continue
            if re.search(r'[a-f0-9]{20,}', item):
                continue
            # Keep only items that flag a problem; drop positive evidence
            # ("passed", "no regression", "零冲突 ✓") so the notification
            # reads as an action list, not a review recap.
            if _is_positive_line(item):
                continue
            if not _ACTIONABLE_RE.search(item):
                continue
            lines.append(item)
    return redact(clip_items(lines, 6000)) if lines else ''


class Store:
    def __init__(self, path, common_rules=''):
        self.common_rules = common_rules
        # Operator MM username for infrastructure alerts (DM instead of channel
        # broadcast). Set by serve from config mm.ops_dm_user; None keeps the
        # legacy reply-to-thread behavior.
        self.ops_dm = None
        # Convention workspace dir root (<runtime>/workspaces) so reclaim can
        # still find review copies whose preparation failed before checkout_root
        # was recorded. Set by serve; None disables the fallback.
        self.workspace_root = None
        # Resolved operator DM endpoint {'username','user_id','channel_id'} set
        # by serve once the DM channel exists. When present, waiting_input
        # questions go to that DM (answering stays possible only there).
        self.ops_dm_profile = None
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), timeout=30, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, config TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
          goal TEXT NOT NULL, status TEXT NOT NULL, source_key TEXT UNIQUE, reply_to TEXT,
          project TEXT NOT NULL, rules_snapshot TEXT NOT NULL, summary TEXT, evidence TEXT,
          created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT,
          detail TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, task_id TEXT, reply_to TEXT NOT NULL,
          text TEXT NOT NULL, dedup_key TEXT UNIQUE, sent INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS admin_alerts(id INTEGER PRIMARY KEY, topic TEXT NOT NULL UNIQUE,
          dedup_key TEXT NOT NULL UNIQUE, task_id TEXT, project TEXT, mr_iid INTEGER,
          stage TEXT NOT NULL, problem TEXT NOT NULL, payload TEXT NOT NULL,
          occurrences INTEGER NOT NULL DEFAULT 1, attempts INTEGER NOT NULL DEFAULT 0,
          last_error TEXT, next_attempt_at INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL, sent_at INTEGER);
        CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS mr_threads(project_id INTEGER NOT NULL,
          iid INTEGER NOT NULL, channel_id TEXT NOT NULL, root_id TEXT NOT NULL UNIQUE,
          author_id TEXT, first_key TEXT, created_at TEXT NOT NULL,
          PRIMARY KEY(project_id, iid));
        ''')
        with self.transaction():
            columns = {r[1] for r in self.db.execute('PRAGMA table_info(tasks)')}
            if 'continuation' not in columns:
                self.db.execute('ALTER TABLE tasks ADD COLUMN continuation TEXT')
            if 'attempt' not in columns:
                self.db.execute('ALTER TABLE tasks ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0')
            if 'original_user_goal' not in columns:
                self.db.execute('ALTER TABLE tasks ADD COLUMN original_user_goal TEXT')
            has_planning = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='planning'").fetchone()
            if has_planning:
                self.db.execute("UPDATE tasks SET original_user_goal=COALESCE((SELECT goal FROM planning WHERE planning.id=substr(tasks.source_key,6,32)),goal) WHERE original_user_goal IS NULL")
            else:
                self.db.execute('UPDATE tasks SET original_user_goal=goal WHERE original_user_goal IS NULL')

    @contextmanager
    def transaction(self):
        # RLock is held throughout, so another thread cannot share this transaction.
        # Savepoints let public mutation methods compose into one atomic command.
        with self.lock:
            nested = self.db.in_transaction
            savepoint = 'nested_' + uuid.uuid4().hex
            self.db.execute('SAVEPOINT ' + savepoint if nested else 'BEGIN IMMEDIATE')
            try:
                yield
                self.db.execute('RELEASE SAVEPOINT ' + savepoint if nested else 'COMMIT')
            except BaseException:
                if nested:
                    self.db.execute('ROLLBACK TO SAVEPOINT ' + savepoint)
                    self.db.execute('RELEASE SAVEPOINT ' + savepoint)
                else:
                    self.db.execute('ROLLBACK')
                raise

    def close(self):
        with self.lock:
            self.db.close()

    def add_project(self, project_id, path, rules='', context='', model=None, timeout=1800, idle_timeout=300):
        model = model or for_role('development')
        path = Path(path).resolve(strict=True)
        if not path.is_dir():
            raise ValueError('Project path must be a directory')
        if not isinstance(project_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', project_id):
            raise ValueError('Project id must be a safe slug of 1-64 characters')
        if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in (timeout, idle_timeout)):
            raise ValueError('Project id and positive timeouts required')
        config = dict(id=project_id, path=str(path), rules=rules, context=context,
                      model=model, timeout=timeout, idle_timeout=idle_timeout)
        with self.transaction():
            for p in self.projects():
                other = Path(p['path'])
                if path == other or path in other.parents or other in path.parents:
                    raise ValueError('Project directories must be distinct and non-overlapping')
            self.db.execute('INSERT INTO projects VALUES (?,?)', (project_id,json.dumps(config)))
        return config

    def update_project(self, project_id, rules=None, context=None, model=None, timeout=None, idle_timeout=None, agent_profiles=None, workspace_mode=None, concurrency=None, policy=None):
        changes = dict(workspace_mode=workspace_mode, concurrency=concurrency, rules=rules, context=context, model=model, timeout=timeout, idle_timeout=idle_timeout, agent_profiles=agent_profiles, policy=policy)
        if workspace_mode is not None and workspace_mode not in ('shared', 'git', 'copy'):
            raise ValueError('Unknown workspace mode')
        if concurrency is not None and (type(concurrency) is not int or not 1 <= concurrency <= 8):
            raise ValueError('Team concurrency must be 1-8')
        for key in ('timeout', 'idle_timeout'):
            value = changes[key]
            if value is not None and not (isinstance(value, (int, float)) and math.isfinite(value) and value > 0):
                raise ValueError('Timeouts must be finite positive numbers')
        if changes['policy'] is not None:
            # One policy standard: the same normaliser the handoff validator applies, so a
            # row can never carry an unexplained "no CI" that the run would silently accept.
            try:
                changes['policy'] = normalise_policy(changes['policy'])
            except ValueError as exc:
                raise ValueError('Project policy rejected: ' + str(exc)) from exc
        with self.transaction():
            row = self.db.execute('SELECT config FROM projects WHERE id=?', (project_id,)).fetchone()
            if row is None:
                raise ValueError('Unknown project: ' + project_id)
            config = json.loads(row[0])
            config.update({k:v for k,v in changes.items() if v is not None})
            if config.get('workspace_mode', 'shared') == 'shared' and config.get('concurrency', 1) > 1:
                raise ValueError('Parallel tasks require isolated workspaces')
            self.db.execute('UPDATE projects SET config=? WHERE id=?', (json.dumps(config), project_id))
            return config

    def remove_project(self, project_id):
        """Delete a registered project. Refuses while any of its tasks are still
        active so a running/pending execution is never orphaned; historical task
        snapshots keep their embedded project copy and remain auditable."""
        if not isinstance(project_id, str) or not project_id:
            raise ValueError('Project id required')
        active = ('queued', 'running', 'waiting_input', 'awaiting_approval')
        with self.transaction():
            row = self.db.execute('SELECT config FROM projects WHERE id=?', (project_id,)).fetchone()
            if row is None:
                raise ValueError('Unknown project: ' + project_id)
            if self.db.execute('SELECT 1 FROM tasks WHERE project_id=? AND status IN (?,?,?,?) LIMIT 1',
                               (project_id,) + active).fetchone():
                raise ValueError('Project has active tasks; resolve them before removal')
            self.db.execute('DELETE FROM projects WHERE id=?', (project_id,))
            return json.loads(row[0])

    def projects(self):
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute('SELECT config FROM projects ORDER BY id')]

    @staticmethod
    def decode(row):
        if row is None:
            return None
        result = dict(row)
        for key in ('project','reply_to','evidence','continuation'):
            if key in result and result[key] is not None:
                result[key] = json.loads(result[key])
        return result

    _ONE_MR_KEY = 'admission:one_mr'
    _ONE_MR_ACTIVE = ('queued', 'running', 'waiting_input', 'awaiting_approval')

    @staticmethod
    def _one_mr_iid(source_key, mr_iid=None):
        if isinstance(mr_iid, int) and mr_iid > 0:
            return mr_iid
        if isinstance(source_key, str) and source_key.startswith('gitlab-mr:'):
            parts = source_key.split(':')
            if len(parts) >= 6 and parts[-2].isdigit():
                return int(parts[-2])
        return None

    def _one_mr_save(self, guard):
        self.db.execute('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                        (self._ONE_MR_KEY, json.dumps(guard)))

    def _one_mr_admit(self, source_key, task_id, mr_iid=None):
        """Persistent single-MR admission lock (opt-in via metadata admission:one_mr).

        State machine armed -> locked -> closed. Runs inside the caller's
        transaction before the task INSERT, so a refusal leaves no task row.
        """
        guard = self.meta(self._ONE_MR_KEY)
        if not isinstance(guard, dict) or guard.get('state') not in ('armed', 'locked', 'closed'):
            return
        state = guard['state']
        if state == 'closed':
            raise ValueError('One-MR admission is closed; refusing new work')
        iid = self._one_mr_iid(source_key, mr_iid)
        if iid is None:
            raise ValueError('One-MR admission requires a gitlab-mr source key')
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        if state == 'armed':
            guard = dict(guard, state='locked', locked_iid=iid,
                         locked_source_key=source_key, locked_task_id=task_id,
                         locked_at=now)
            self._one_mr_save(guard)
            return
        if guard.get('locked_iid') != iid:
            raise ValueError('One-MR admission already locked to MR !' + str(guard.get('locked_iid')))
        row = self.db.execute('SELECT status FROM tasks WHERE id=?',
                              (guard.get('locked_task_id'),)).fetchone()
        if row is None or row['status'] not in self._ONE_MR_ACTIVE:
            raise ValueError('One-MR admission is closed; refusing new work')
        guard = dict(guard, locked_source_key=source_key, locked_task_id=task_id,
                     locked_at=now)
        self._one_mr_save(guard)

    def _one_mr_settle(self, task_id):
        guard = self.meta(self._ONE_MR_KEY)
        if not isinstance(guard, dict) or guard.get('state') != 'locked':
            return
        if guard.get('locked_task_id') != task_id:
            return
        guard = dict(guard, state='closed', closed_task_id=task_id,
                     closed_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        self._one_mr_save(guard)

    def submit(self, project_id, goal, source_key=None, reply_to=None, original_user_goal=None, *, git_target=None, git_remote=None, _maintenance=False):
        registry=getattr(self,'project_registry',None)
        if registry and registry.entry(project_id).get('workflow')=='maintenance' and not _maintenance:
            raise ValueError('Maintenance requires its dedicated authenticated intake')
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 100000:
            raise ValueError('Goal must contain 1-100000 characters and not be blank')
        original_user_goal = goal if original_user_goal is None else original_user_goal
        if not isinstance(original_user_goal, str) or not original_user_goal.strip() or len(original_user_goal) > 100000:
            raise ValueError('Original user goal must contain 1-100000 nonblank characters')
        with self.transaction():
            if source_key is not None:
                existing = self.db.execute('SELECT * FROM tasks WHERE source_key=?',(source_key,)).fetchone()
                if existing:
                    return self.decode(existing)
            row = self.db.execute('SELECT config FROM projects WHERE id=?',(project_id,)).fetchone()
            if row is None:
                raise ValueError('Unknown project: '+project_id)
            project = json.loads(row[0])
            if git_target and git_remote:
                project.update(git_target=git_target, git_remote=git_remote)
            snapshot = '\n\n'.join(x for x in (self.common_rules,project['rules']) if x)
            task_id = uuid.uuid4().hex
            self._one_mr_admit(source_key, task_id)
            self.db.execute('INSERT INTO tasks(id,project_id,goal,status,source_key,reply_to,project,rules_snapshot,original_user_goal) VALUES (?,?,?,\'queued\',?,?,?,?,?)',
                            (task_id,project_id,goal,source_key,json.dumps(reply_to) if reply_to is not None else None,json.dumps(project),snapshot,original_user_goal))
            return self.get(task_id)

    def submit_snapshot(self, project_id, goal, project, source_key=None, reply_to=None, original_user_goal=None):
        """Record one task against a caller-built project snapshot.

        Used by the explicit MR binding: the shared projects row is neither read nor
        written, so a new MR never needs a registry edit or a restart. The snapshot is
        validated for the fields a run depends on, and an identical source_key returns
        the earlier task so an old entry can never replay a review.
        """
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 100000:
            raise ValueError('Goal must contain 1-100000 characters and not be blank')
        original_user_goal = goal if original_user_goal is None else original_user_goal
        if not isinstance(original_user_goal, str) or not original_user_goal.strip() or len(original_user_goal) > 100000:
            raise ValueError('Original user goal must contain 1-100000 nonblank characters')
        if not isinstance(project, dict) or not project.get('id'):
            raise ValueError('Project snapshot required')
        if project['id'] != project_id:
            raise ValueError('Project snapshot id differs from the submitted project')
        if not project.get('mr_review'):
            raise ValueError('Snapshot without an MR binding is refused')
        with self.transaction():
            if source_key is not None:
                existing = self.db.execute('SELECT * FROM tasks WHERE source_key=?',(source_key,)).fetchone()
                if existing:
                    return self.decode(existing)
            snapshot = '\n\n'.join(x for x in (self.common_rules,project.get('rules','')) if x)
            task_id = uuid.uuid4().hex
            self._one_mr_admit(source_key, task_id, (project.get('mr_review') or {}).get('iid'))
            self.db.execute('INSERT INTO tasks(id,project_id,goal,status,source_key,reply_to,project,rules_snapshot,original_user_goal) VALUES (?,?,?,\'queued\',?,?,?,?,?)',
                            (task_id,project_id,goal,source_key,json.dumps(reply_to) if reply_to is not None else None,json.dumps(project),snapshot,original_user_goal))
            return self.get(task_id)

    def get(self, task_id):
        with self.lock:
            return self.decode(self.db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone())

    def tasks(self):
        with self.lock:
            return [self.decode(r) for r in self.db.execute('SELECT * FROM tasks ORDER BY rowid')]

    def claim(self, limit=2):
        with self.transaction():
            if self.meta('paused','0') == '1' or self.meta('shutdown','0') == '1':
                return None
            if self.db.execute("SELECT COUNT(*) FROM tasks WHERE status='running'").fetchone()[0] >= limit:
                return None
            rows = self.db.execute("SELECT * FROM tasks WHERE status='queued' ORDER BY CASE WHEN continuation IS NULL THEN 1 ELSE 0 END, rowid").fetchall()
            row = next((r for r in rows if self.can_claim(self.decode(r))), None)
            if row is None:
                return None
            self.db.execute("UPDATE tasks SET status='running',attempt=attempt+1 WHERE id=?",(row['id'],))
            return self.get(row['id'])

    def can_claim(self, task):
        if self.meta('project_paused:' + task['project_id'], False):
            return False
        others = [self.decode(r) for r in self.db.execute(
            "SELECT * FROM tasks WHERE project_id=? AND id!=? AND status IN ('running','waiting_input')",
            (task['project_id'], task['id']))]
        isolated = task['project'].get('workspace_mode', 'shared') != 'shared'
        if not isolated or any(t['project'].get('workspace_mode', 'shared') == 'shared' for t in others):
            return not others
        return sum(t['status'] == 'running' for t in others) < task['project'].get('concurrency', 1)

    def save_workspace(self, task_id, project):
        with self.transaction():
            task = self.get(task_id)
            if task['status'] != 'running':
                raise ValueError('Task no longer running')
            if project.get('mr_route'):
                # An explicit submission without an operator grant has no initial
                # reply_to, but prepare may still derive an mr_route from the
                # standing policy; the route itself is the base in that case.
                base = {k: v for k, v in (task['reply_to'] or {}).items()
                        if k not in ('unmapped_author', 'unmapped_author_name')}
                if project['mr_route'].get('unmapped_author'):
                    # A missing-mapping grant has no verified @target; drop any
                    # fallback mention inherited from the ingress/default route.
                    for key in ('mention_id', 'mention_username', 'source_user_id'):
                        base.pop(key, None)
                route = {**base, **project['mr_route']}
                self.db.execute('UPDATE tasks SET reply_to=? WHERE id=?', (json.dumps(route), task_id))
            spec = project.get('mr_review')
            if isinstance(spec, dict) and isinstance(task['project'].get('mr_review'), dict):
                # A rebuild may hand back a registry-shaped spec; the title and link
                # belong to this MR and must survive it.
                spec = dict(spec)
                for key in ('mr_title', 'web_url'):
                    if not spec.get(key) and task['project']['mr_review'].get(key):
                        spec[key] = task['project']['mr_review'][key]
                project = {**project, 'mr_review': spec}
            self.db.execute('UPDATE tasks SET project=? WHERE id=?', (json.dumps(project), task_id))
            self.event(task_id, 'workspace_ready', {'path': project['path'], 'branch': project.get('branch')})
            return self.get(task_id)

    def question_route(self, task):
        checkpoint = task.get('continuation') or {}
        if 'question_route' in checkpoint:
            return checkpoint['question_route']
        if task['reply_to'] is not None:
            route = dict(task['reply_to'])
            if route.get('question_user_id'):
                route.update(source_user_id=route['question_user_id'], mention_id=route['question_user_id'])
            return route
        parent = re.fullmatch(r'plan:([0-9a-f]{32}):[0-9]+', task.get('source_key') or '')
        if parent:
            with self.lock:
                row = self.db.execute('SELECT reply_to FROM planning WHERE id=?', (parent[1],)).fetchone()
            if row and row['reply_to']:
                return self.question_route({**task, 'reply_to': json.loads(row['reply_to'])})
        return None

    def wait_input(self, task_id, checkpoint, evidence):
        import time
        with self.transaction():
            task=self.get(task_id)
            if not task or task['status']!='running':raise ValueError('Task is not running')
            previous_answers = (task.get('continuation') or {}).get('answers', [])
            if any(a['question_id'] == checkpoint['question_id'] for a in checkpoint.get('answers', []) + previous_answers):
                raise ValueError('Question ID has already been answered')
            # Routing is operator configuration, never a field supplied by the model.
            route = self.question_route({**task, 'continuation': None})
            if self.ops_dm_profile and task['project'].get('task_kind')!='maintenance':
                # Human decisions belong in the operator DM, not the MR thread:
                # one channel where all questions accumulate and get answered.
                profile = self.ops_dm_profile
                route = {'dm_user': profile['username'], 'channel_id': profile['channel_id'],
                         'source_user_id': profile['user_id']}
            checkpoint = {**checkpoint, 'question_route': route, 'question_created_at': int(time.time() * 1000)}
            self.db.execute("UPDATE tasks SET status='waiting_input',continuation=?,evidence=?,summary=? WHERE id=?",
                (json.dumps(checkpoint),json.dumps(evidence),checkpoint['question'],task_id))
            self.event(task_id,'waiting_input',{'question_id':checkpoint['question_id'],'phase_index':checkpoint['index']})
            if route and (not route.get('final_only') or route.get('allow_questions') is True):
                where = '在本私信回复' if route.get('dm_user') else '在本线程回复'
                self._notice(route,'任务 '+task_id+' 等待回答：'+checkpoint['question']+'\n'+where+'：/router answer '+task_id+' '+checkpoint['question_id']+' 你的答案',
                    'question:'+task_id+':'+checkpoint['question_id'],task_id)

    def answer(self, task_id, question_id, answer, reply_to=None):
        if not answer.strip() or len(answer)>4000:raise ValueError('Answer must contain 1-4000 characters')
        with self.transaction():
            task=self.get(task_id)
            if not task or task['status']!='waiting_input':raise ValueError('Task is not waiting for an answer')
            route=self.question_route(task)
            if route is None:
                authorized=reply_to is None
            elif route.get('dm_user'):
                # DM-sourced question: no thread root exists; channel + respondent
                # identity is the whole contract (post_create_at still checked).
                authorized=reply_to is not None and all(route.get(k)==reply_to.get(k) for k in ('channel_id','source_user_id'))
            else:
                authorized=reply_to is not None and all(route.get(k)==reply_to.get(k) for k in ('channel_id','root_id','source_user_id'))
            if not authorized:raise ValueError('Answer must come from the configured respondent and original thread')
            checkpoint=task['continuation']
            if checkpoint['question_id']!=question_id:raise ValueError('Question is stale or does not belong to this task')
            if any(a['question_id'] == question_id for a in checkpoint['answers']):
                raise ValueError('Question has already been answered')
            if reply_to and 'post_create_at' in reply_to and reply_to['post_create_at'] <= checkpoint.get('question_created_at', 0):
                raise ValueError('Answer predates the current question')
            checkpoint['answers'].append({'question_id':question_id,'question':checkpoint['question'],'answer':answer})
            self.db.execute("UPDATE tasks SET status='queued',continuation=? WHERE id=?",(json.dumps(checkpoint),task_id))
            self.event(task_id,'answer_recorded',{'question_id':question_id})
            return self.get(task_id)

    def retry(self, task_id, expected_sha=None, live_mr=None):
        """Queue a fresh same-SHA attempt for a terminal failed MR review.

        ``--sha`` is mandatory and the caller must pass a read-only live GET
        (``live_mr``). The live MR must still be opened, on the stored target,
        in the stored project and on that exact head SHA. Only failed/timed_out/
        interrupted MR-review tasks qualify; another active task for the same MR
        or any non-settled/non-safe merge intent rejects the retry. The previous
        attempt stays in events; only stage checkpoints are cleared. No notice or
        merge intent is emitted here, and unsent notices from the old attempt are
        retired so they cannot replay."""
        if not expected_sha:
            raise ValueError('retry requires --sha (current MR head) to reject stale events')
        if not isinstance(live_mr, dict) or not live_mr:
            raise ValueError('Live MR state unavailable; refusing to retry without a read-only GET')
        with self.transaction():
            task = self.get(task_id)
            if task is None:
                raise ValueError('Unknown task')
            if task['status'] not in ('failed', 'timed_out', 'interrupted'):
                raise ValueError('Only failed, timed_out or interrupted MR tasks can be retried')
            spec = (task.get('project') or {}).get('mr_review') or {}
            head = spec.get('head')
            if not head or not spec.get('iid'):
                raise ValueError('Retry is limited to MR review tasks')
            if expected_sha != head:
                raise ValueError('Current SHA mismatch; refusing to retry a stale event')
            if live_mr.get('state') != 'opened':
                raise ValueError('Live MR is not opened (state=' + str(live_mr.get('state')) + ')')
            target = spec.get('target')
            if target and live_mr.get('target_branch') != target:
                raise ValueError('Live MR target branch mismatch; refusing to retry')
            if live_mr.get('sha') != expected_sha:
                raise ValueError('Live MR head drifted; refusing to retry a stale event')
            project_id = spec.get('project_id')
            live_project = live_mr.get('project_id')
            if project_id is not None and live_project is not None and live_project != project_id:
                raise ValueError('Live MR project mismatch; refusing to retry')
            source_key = task.get('source_key') or ''
            if source_key:
                prefix = source_key.rsplit(':', 1)[0] + ':'
                other = self.db.execute(
                    "SELECT id FROM tasks WHERE id<>? AND source_key LIKE ? "
                    "AND status IN ('queued','running','waiting_input','awaiting_approval') LIMIT 1",
                    (task_id, prefix + '%')).fetchone()
                if other:
                    raise ValueError('Another active task exists for this MR (' + other[0] + ')')
            intent = self.meta('mrmerge.intents:' + source_key)
            if intent and intent.get('stage') not in ('queued', 'deferred', 'blocked'):
                raise ValueError('MR merge intent is not safely settled (' + str(intent.get('stage')) + ')')
            previous = {k: task.get(k) for k in ('status', 'summary', 'evidence', 'continuation')}
            if previous['summary']:
                previous['summary'] = str(previous['summary'])[:2000]
            self.db.execute('INSERT INTO events(task_id,kind,detail) VALUES (?,?,?)',
                            (task_id, 'retry_requested',
                             json.dumps({'sha': head, 'previous': previous}, ensure_ascii=False)))
            cursor = self.db.execute("UPDATE tasks SET status='queued',continuation=NULL,summary=NULL,evidence=NULL "
                                     "WHERE id=? AND status=?", (task_id, task['status']))
            if cursor.rowcount != 1:
                raise ValueError('Task state changed concurrently; retry aborted')
            # Never replay a notice queued by the superseded attempt. The rows are
            # removed rather than flagged sent: a notice key now names one outcome
            # at one head, so a retry failing the same way has to be able to queue
            # that outcome again instead of colliding with a row never delivered.
            self.db.execute('DELETE FROM outbox WHERE task_id=? AND sent=0', (task_id,))
            # A prior failure pauses shared workspaces; only resume when this task
            # caused the pause, never blindly clear someone else's project pause.
            pause_key = 'project_paused:' + task['project_id']
            pause = self.meta(pause_key)
            if isinstance(pause, dict) and pause.get('task_id') == task_id:
                self.db.execute('DELETE FROM metadata WHERE key=?', (pause_key,))
            return self.get(task_id)

    def _notice_handoff(self, task, task_id, subject, notice_key, view):
        """Render one terminal review notice from the validated handoff only.

        Prose is display material. The items the Router attributes come from the
        JSON block it just re-checked against this task's own binding, so a
        platform blocker can never be listed as the author's action and an
        unevidenced claim can never be read as a pass."""
        from .diagnostic_reports import redact
        rows = ['%s=%s' % (c['name'], '未执行' if c['exit_code'] is None else c['exit_code'])
                for c in view['checks'][:12]]
        kept, used, omitted = [], 0, 0
        for row in rows:
            cost = len(row) + (2 if kept else 0)
            if used + cost > 900:
                omitted = len(rows) - len(kept)
                break
            kept.append(row)
            used += cost
        if omitted:
            kept.append('（其余 %d 项退出码未展开）' % omitted)
        tail = ('\n\n适用检查原始退出码：' + '; '.join(kept)) if kept else ''
        codes = '; '.join(str(x)[:120] for x in (view['errors'] + view['pass_errors'])[:8])

        def technical(detail):
            ops_text = ('⚠️ ' + subject + ' 评审未完成：Router 侧/技术异常，非作者问题\n\n'
                        '请平台方处理：\n' + detail)
            channel_text = ('⚠️ ' + subject + ' 评审未完成：Router 侧/技术异常，非作者问题\n\n'
                            '技术原因（作者无需处理，平台方已同步跟进）：\n' + detail +
                            '\n\n本条为知会：请勿为此改动 MR，平台方处理完会自动重评。')
            for route, text, key in self._technical_deliveries(
                    task, notice_key, ops_text, channel_text):
                self._notice(route, text, key, task_id)

        if not view['valid'] or view['verdict'] != 'BLOCKED':
            technical(clip_lines(redact(('交接产物不可信：' + codes) if codes
                                        else '交接产物缺少可校验字段'), 1200) + tail)
            return

        def capped(rows, budget):
            """Whole items only. A slice that stops mid-sentence turns a stated
            fact into a different one, so items are withheld intact and counted."""
            out, used, omitted = [], 0, 0
            for row in rows:
                cost = len(row) + (1 if out else 0)
                if used + cost > budget:
                    omitted = len(rows) - len(out)
                    break
                out.append(row)
                used += cost
            text = '\n'.join(out)
            if omitted:
                text += ('\n（其余 %d 项超出单条上限未展开，完整原文见本机脱敏报告，'
                         '运营可查）' % omitted)
            return redact(text) if out else ''

        gap = view.get('ci_gap') or {}
        ci = view.get('ci') or {}
        unproven = ('' if gap.get('job_evidence', True) else
                    '（job 明细本侧不可读：pipeline %s／属项目 %s；runner 或环境原因属推断，未经证实）'
                    % (ci.get('pipeline_id'), ci.get('project_id')))
        author = capped(view['author_items'], 6000)
        manual = capped(view['manual_items'], 2000)
        platform = capped(view['technical_items'], 4000)
        platform_block = ('\n\n技术说明（Router/平台侧事实，非作者代码失败；'
                          '不代表 CI 硬门已通过%s）：\n%s' % (unproven, platform)) if platform else ''
        if author:
            text = ('🛑 ' + subject + ' 评审未通过，未合并\n\n需要作者处理：\n' + author)
            if manual:
                text += '\n\n需平台人工定性（非作者责任）：\n' + manual
            text += platform_block
            self._notice(_broadcast_route(task['reply_to']),
                         text + tail + '\n\n（处理完后 push 新 commit 即会自动重评）',
                         notice_key, task_id)
            return
        if manual:
            self._notice(_broadcast_route(task['reply_to']),
                         ('🛑 ' + subject + ' 评审未通过，未合并\n\n'
                          '需人工判断（非作者问题）：\n' + manual + platform_block + tail),
                         notice_key, task_id)
            return
        technical(platform or clip_lines(redact(codes), 1200)
                      or '评审判定阻塞，未列出可归属事项')

    def _technical_deliveries(self, task, notice_key, ops_text, channel_text):
        """[(route, text, dedup_key)] for a terminal technical block.

        For a channel-backed app the block is a business fact about the MR, so it
        goes through the normal outbox onto the configured MR channel: the route
        keeps mention_id, which makes delivery @-mention the resolved same-domain
        author as an FYI. The operator DM is kept as the diagnostic copy under its
        own dedup key, so one attempt still produces at most one post per target.
        Every other app keeps the existing operator-DM-only route unchanged."""
        if task['project_id'] in _CHANNEL_TECHNICAL_APPS and task['reply_to'].get('channel_id'):
            deliveries = [(_broadcast_route(task['reply_to']), channel_text, notice_key)]
            if self.ops_dm:
                deliveries.append(({'dm_user': self.ops_dm}, ops_text, notice_key + ':ops'))
            return deliveries
        # Without an operator DM the notice may still reach the MR channel, but
        # only on its main timeline: the channel's configured default root belongs
        # to another MR's thread and would file this result under the wrong MR.
        route = ({'dm_user': self.ops_dm} if self.ops_dm
                 else _broadcast_route(task['reply_to']))
        return [(route, ops_text, notice_key)]

    def report_publish_applies(self, task, status, mr_spec):
        """True when the final report must be published as an MR note first."""
        projects = getattr(self, 'report_comment_projects', None) or ()
        try:
            project = int((mr_spec or {}).get('project_id') or 0)
        except (TypeError, ValueError):
            return False
        return (project in {int(x) for x in projects}
                and status in ('review_blocked', 'succeeded', 'reported_unverified')
                and bool((mr_spec or {}).get('iid')) and bool((mr_spec or {}).get('head')))

    def _finish(self, task_id, status, summary, evidence):
        task = self.get(task_id)
        if task is None:
            raise ValueError('Unknown task')
        if task['status'] not in ('running','queued','waiting_input','awaiting_approval'):
            return
        self.db.execute('UPDATE tasks SET status=?,summary=?,evidence=? WHERE id=?',
                        (status,summary,json.dumps(evidence),task_id))
        self.db.execute('INSERT INTO events(task_id,kind,detail) VALUES (?,?,?)',(task_id,status,json.dumps(summary)))
        self._one_mr_settle(task_id)
        if status in ('failed', 'failure', 'timed_out', 'timeout', 'interrupted') and task['project'].get('workspace_mode', 'shared') == 'shared':
            self.db.execute('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            ('project_paused:' + task['project_id'], json.dumps({'task_id': task_id})))
        if task['reply_to'] is not None and not task['reply_to'].get('lifecycle_managed'):
            # Notification shape depends on the verdict kind so the reader can
            # tell at a glance whether the MR passed, what to fix, or whether
            # the failure is on the Router side (not the MR's fault).
            mr_spec = (task.get('project') or {}).get('mr_review') or {}
            summary_str = str(summary or '')
            iid = task['reply_to'].get('mr_iid')
            mr_title = str(mr_spec.get('mr_title') or '')
            subject = (f'MR !{iid}' if iid else task['project_id'])
            if mr_title:
                subject += f'「{mr_title}」'
            from .diagnostic_reports import redact
            # Dedup per (MR, reviewed head, outcome class): a retry that fails the
            # same way is the same news, while a fresh verdict - or a new head - is
            # delivered. Tasks without a pinned MR stay attempt-scoped.
            notice_key = _notice_key(task, status, summary_str)
            if self.report_publish_applies(task, status, mr_spec):
                # The report itself is published to the reviewed MR note; only after
                # that succeeds is one summary posted. Park this finish so no second,
                # redundant status line goes out first.
                self.db.execute(
                    'INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    ('report.pending:' + task_id + ':' + str(task.get('attempt') or 0),
                     json.dumps({'route': _broadcast_route(task['reply_to']),
                                 'iid': mr_spec.get('iid'), 'head': mr_spec.get('head'),
                                 'project_id': mr_spec.get('project_id'), 'status': status,
                                 'subject': subject}, ensure_ascii=False)))
                return
            merge_authorized = _merge_authorized(task)
            if merge_authorized and _merge_takes_over(task, status, summary_str):
                # Parked, not dropped: the merge pipeline's final notice supersedes
                # this status line, and _maybe_queue_merge releases it if admission
                # refuses, so a refused merge is never silent.
                self.db.execute(
                    'INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    ('merge.notice_deferred:' + task_id + ':' + str(task.get('attempt') or 0),
                     json.dumps({'route': _broadcast_route(task['reply_to']),
                                 'text': _status_notice_text(task, subject, status,
                                                             summary_str, mr_spec),
                                 'key': notice_key, 'task_id': task_id},
                                ensure_ascii=False)))
            elif merge_authorized and 'ROUTER_REVIEW: BLOCKED' in summary_str:
                from .handoff import consume as consume_handoff
                view = consume_handoff(summary_str, task_id=task_id,
                                       attempt=task.get('attempt'), mr=mr_spec)
                if view['present']:
                    self._notice_handoff(task, task_id, subject, notice_key, view)
                    return
                kind = _classify_blocked(summary_str)
                items = _extract_blocked_items(summary_str, kind)
                if kind == 'technical':
                    detail = (items or _platform_evidence_items(summary_str)
                              or clip_lines(redact(summary_str), 2000))
                    ops_text = ('⚠️ ' + subject + ' 评审未完成：Router 侧/技术异常，非作者问题\n\n'
                                '请平台方处理：\n' + detail)
                    channel_text = ('⚠️ ' + subject + ' 评审未完成：Router 侧/技术异常，非作者问题\n\n'
                                    '技术原因（作者无需处理，平台方已同步跟进）：\n' + detail +
                                    '\n\n本条为知会：请勿为此改动 MR，平台方处理完会自动重评。')
                    for route, text, key in self._technical_deliveries(
                            task, notice_key, ops_text, channel_text):
                        self._notice(route, text, key, task_id)
                    return
                elif kind == 'manual':
                    detail = items or clip_lines(redact(summary_str), 2000)
                    text = ('🛑 ' + subject + ' 评审未通过，未合并\n\n'
                            '需人工判断（非作者问题）：\n' + detail)
                    route = _broadcast_route(task['reply_to'])
                elif items:
                    text = ('🛑 ' + subject + ' 评审未通过，未合并\n\n'
                            '需要作者处理：\n' + items)
                    # A coexisting human-only call (e.g. branch-standard conflict
                    # pending platform decision) is surfaced plainly and never
                    # attributed to the author.
                    manual_note = _explicit_section_items(summary_str, 'manual')
                    if manual_note:
                        text += '\n\n需平台人工定性（非作者责任）：\n' + manual_note
                    # Mixed verdicts are the common case: the MR really needs
                    # something from the author *and* the platform owns an
                    # unfilled evidence gap. Dropping the latter both hid exit 127
                    # and let an unreadable CI job log read as an author failure.
                    tech_note = _explicit_section_text(summary_str, 'technical')
                    if tech_note:
                        text += ('\n\n技术说明（Router/平台侧事实，非作者代码失败；'
                                 '不代表 CI 硬门已通过，仍需作者补齐上述证据）：\n' + tech_note)
                    text += '\n\n（处理完后 push 新 commit 即会自动重评）'
                    route = _broadcast_route(task['reply_to'])
                else:
                    text = ('🛑 ' + subject + ' 评审未通过，未合并\n\n'
                            '具体事项见评审报告：/diag report ' + task_id +
                            '\n（处理完后 push 新 commit 即会自动重评）')
                    route = _broadcast_route(task['reply_to'])
                self._notice(route, text, notice_key, task_id)
            elif _looks_like_policy_refusal(summary_str):
                # The admission gate refused before any review ran: that is neither
                # an environment fault nor a delivery failure, so it is registered
                # as one operator alert instead of being announced to the MR channel
                # as "Router 侧环境异常" (where the author can do nothing).
                self.db.execute('INSERT INTO events(task_id,kind,detail) VALUES (?,?,?)',
                                (task_id, 'notice_suppressed',
                                 json.dumps({'reason': 'policy refusal is reported as an '
                                                       'admission alert, not a channel notice',
                                             'key': notice_key}, ensure_ascii=False)))
                try:
                    from .admin_alert import _task_context, enqueue as enqueue_alert
                    enqueue_alert(self, _task_context(task), stage='prepare_refused',
                                  problem='authority_refused', error=summary_str)
                except Exception as exc:      # noqa: BLE001 - finish must not fail here
                    logging.warning('admission alert could not be registered (%s: %s)',
                                    type(exc).__name__, str(exc)[:160])
            elif _looks_like_env_failure(summary_str):
                if _superseded_by_newer_head(self.db, task_id, task.get('source_key')):
                    # Self-healed by a newer head event: log for audit, stay silent.
                    self.db.execute('INSERT INTO events(task_id,kind,detail) VALUES (?,?,?)',
                                    (task_id, 'superseded', '旧 head 失败，已由更新 head 事件接替，不播报'))
                elif (task['project_id'] in _CHANNEL_TECHNICAL_APPS
                      and task['reply_to'].get('channel_id')):
                    # Channel-tiered apps (d365-nano) report a Router-side block as a
                    # business fact on the MR channel, with an operator DM copy. That
                    # tier is theirs by contract; the 2026-12-14 rule below applies to
                    # MR-review apps that must never page the author for a review that
                    # did not run.
                    excerpt = clip_lines(redact(summary_str), 2000)
                    ops_text = ('⚠️ ' + subject + ' 未评审：Router 侧环境异常，非 MR 本身问题\n\n'
                                '请平台方处理后重新触发评审：只有 push 新 commit（head 变化）'
                                '才会自动重评，改标题不会触发。\n'
                                '错误摘录：' + excerpt)
                    channel_text = ('⚠️ ' + subject + ' 未评审：Router 侧环境异常，非作者问题\n\n'
                                    '技术原因（作者无需处理，平台方已同步跟进）：\n错误摘录：' + excerpt +
                                    '\n\n本条为知会：请勿为此改动 MR，平台方处理完会自动重评。')
                    for route, text, key in self._technical_deliveries(
                            task, notice_key, ops_text, channel_text):
                        self._notice(route, text, key, task_id)
                else:
                    # 2026-12-14 rule: a recoverable platform fault means the MR was
                    # never judged. It is operator news, so it is registered on the
                    # operator line (维护线程) only -- never posted to the MR channel,
                    # never @-mentioned to the author, and never rendered as a failed
                    # verdict the author must act on.
                    excerpt = clip_lines(redact(summary_str), 2000)
                    try:
                        from .admin_alert import _task_context, enqueue as enqueue_alert
                        enqueue_alert(self, _task_context(task), stage='platform_fault',
                                      problem='recoverable_platform_fault',
                                      error=summary_str)
                    except Exception as exc:      # noqa: BLE001 - finish must not fail here
                        logging.warning('platform fault alert could not be registered (%s: %s)',
                                        type(exc).__name__, str(exc)[:160])
                    self.db.execute('INSERT INTO events(task_id,kind,detail) VALUES (?,?,?)',
                                    (task_id, 'notice_suppressed',
                                     json.dumps({'reason': 'recoverable platform fault is '
                                                           'reported on the operator line only',
                                                 'key': notice_key,
                                                 'excerpt': excerpt[:1000]},
                                                ensure_ascii=False)))
                    if self.ops_dm:
                        self._notice({'dm_user': self.ops_dm},
                                     ('⚠️ ' + subject + ' 未评审：Router 侧环境异常，非 MR 本身问题\n\n'
                                      '错误摘录：' + excerpt), notice_key + ':ops', task_id)
            else:
                text = _status_notice_text(task, subject, status, summary_str, mr_spec)
                self._notice(_broadcast_route(task['reply_to']), text, notice_key, task_id)

    def finish(self, task_id, status, summary, evidence=None):
        if status not in ('succeeded','reported_unverified','failed','timed_out','interrupted','cancelled','review_blocked','cleanup_unproven'):
            raise ValueError('Finish requires terminal status')
        with self.transaction():
            self._finish(task_id,status,summary,evidence)
        if status in TERMINAL_STATUSES:
            self.reclaim_workspace(task_id, status)

    def reclaim_workspace(self, task_id, status=None):
        """Best-effort removal of a terminal task's isolated workspace copy.

        Eligibility is deliberately narrow. Read-only MR-review copies are
        disposable the moment the task ends (they contain no authored work).
        Development workspaces must outlive the task: the bug-loop merge stage
        keeps reading checkout_root after 'succeeded', and retry continuity
        needs recent files, so non-review copies are reclaimed only when the
        task failed AND the directory has been untouched for over 7 days.
        Snapshot fields are reset so a later retry rebuilds a fresh workspace
        instead of raising 'Task workspace is missing'. Only directories
        shaped <runtime>/workspaces/<task_id> are ever touched."""
        task = self.get(task_id)
        if task is None:
            return
        status = status or task['status']
        if status not in TERMINAL_STATUSES:
            return
        proj = dict(task['project'] or {})
        review = bool(proj.get('review_only') or proj.get('mr_review'))
        root = proj.get('checkout_root')
        if not root:
            # Preparation can fail right after the convention dir
            # <runtime>/workspaces/<task_id> is created but before
            # checkout_root gets recorded; review copies are still disposable.
            if review and self.workspace_root and (Path(self.workspace_root) / task_id).is_dir():
                root = str(Path(self.workspace_root) / task_id)
            else:
                return
        p = Path(root)
        if p.name != task_id or p.parent.name != 'workspaces':
            logging.warning('workspace reclaim skipped for %s (unexpected path shape)', task_id)
            return
        if not review:
            if status not in ('failed', 'timed_out', 'interrupted', 'cancelled'):
                return
            import time
            try:
                if time.time() - p.stat().st_mtime <= 7 * 86400:
                    return
            except OSError:
                return
        try:
            if p.exists():
                shutil.rmtree(p)
            with self.transaction():
                current = dict(self.get(task_id)['project'] or {})
                if current.get('source_path'):
                    current['path'] = current['source_path']
                current.pop('source_path', None)
                current.pop('checkout_root', None)
                self.db.execute('UPDATE tasks SET project=? WHERE id=?', (json.dumps(current), task_id))
            logging.info('reclaimed task workspace %s (%s)', task_id, 'review' if review else 'aged-out failure')
        except Exception as exc:
            logging.warning('workspace reclaim failed for %s (%s: %s)', task_id, type(exc).__name__, str(exc)[:120])

    def sweep_workspaces(self, runtime):
        """Delete workspace dirs whose tasks are terminal or unknown (orphans).

        Startup safety net: covers interruptions that bypassed finish() (for
        example recover() marks interrupted inside its own transaction) and
        leftover copies from before auto-reclaim existed."""
        root = Path(runtime) / 'workspaces'
        if not root.is_dir():
            return 0
        self.workspace_root = self.workspace_root or str(root)
        removed = 0
        for d in sorted(root.iterdir()):
            if not d.is_dir():
                continue
            task = self.get(d.name)
            if task is not None:
                if task['status'] not in TERMINAL_STATUSES:
                    continue
                self.reclaim_workspace(d.name, task['status'])
                if not d.exists():
                    removed += 1
                continue
            try:
                shutil.rmtree(d)
                removed += 1
            except Exception as exc:
                logging.warning('workspace sweep failed for %s (%s)', d.name, type(exc).__name__)
        if removed:
            logging.info('workspace sweep reclaimed %d director%s', removed, 'y' if removed == 1 else 'ies')
        return removed

    def recover(self):
        with self.transaction():
            ids=[r[0] for r in self.db.execute("SELECT id FROM tasks WHERE status='running'")]
            for task_id in ids:
                self._finish(task_id,'interrupted','Router restarted during execution; review external effects before resubmitting.',None)
            return len(ids)

    def event(self, task_id, kind, detail):
        with self.transaction():
            self.db.execute('INSERT INTO events(task_id,kind,detail) VALUES (?,?,?)',(task_id,kind,json.dumps(detail)))

    def _notice(self, reply_to, text, key, task_id=None):
        self.db.execute('INSERT OR IGNORE INTO outbox(task_id,reply_to,text,dedup_key) VALUES (?,?,?,?)',
                        (task_id,json.dumps(reply_to),text,key))

    def enqueue_notice(self, reply_to, text, key, task_id=None):
        """Insert one notice idempotently and return its outbox row id.

        The id is what the split report state points at, so a crash after
        the insert can prove the row (and its sent flag) already exists."""
        with self.transaction():
            self._notice(reply_to,text,key,task_id)
            row = self.db.execute('SELECT id FROM outbox WHERE dedup_key=?',
                                  (key,)).fetchone()
            return row['id'] if row else None

    def release_deferred_notice(self, task_id, attempt):
        """Post the interim notice _finish parked when merge admission refuses.

        Returns the released record, or None when nothing was parked (a BLOCKED
        verdict already notified from its own branch, so there is no duplicate)."""
        key = 'merge.notice_deferred:%s:%s' % (task_id, attempt if attempt is not None else 0)
        with self.transaction():
            pending = self.meta(key)
            if not pending:
                return None
            self._notice(pending['route'], pending['text'], pending['key'], pending.get('task_id'))
            self.db.execute('DELETE FROM metadata WHERE key=?', (key,))
        return pending

    def drop_deferred_notice(self, task_id, attempt):
        key = 'merge.notice_deferred:%s:%s' % (task_id, attempt if attempt is not None else 0)
        with self.transaction():
            self.db.execute('DELETE FROM metadata WHERE key=?', (key,))

    def outbox_pending(self):
        with self.lock:
            return [self.decode(r) for r in self.db.execute('SELECT * FROM outbox WHERE sent=0 ORDER BY id')]

    def outbox_sent(self, id):
        with self.transaction():
            self.db.execute('UPDATE outbox SET sent=1 WHERE id=?',(id,))

    def outbox_by_key(self, dedup_key):
        """The one outbox row a dedup_key names, or None when no such row exists.

        Exact match on purpose: recovery advice must never target a wider set than
        the single notice the alert is about.
        """
        with self.lock:
            return self.decode(self.db.execute(
                'SELECT * FROM outbox WHERE dedup_key=? ORDER BY id DESC LIMIT 1',
                (dedup_key,)).fetchone())

    # --- MR threads -----------------------------------------------------------
    # One MR, one root post. The binding is keyed by (GitLab project, MR iid) -
    # never by title, author or a channel default root - so a later head of the
    # same MR replies inside its own thread and a different MR can never
    # inherit another MR's thread.

    def mr_thread(self, project_id, iid):
        with self.lock:
            row = self.db.execute('SELECT * FROM mr_threads WHERE project_id=? AND iid=?',
                                  (int(project_id), int(iid))).fetchone()
            return dict(row) if row else None

    def bind_mr_thread(self, project_id, iid, channel_id, root_id,
                       author_id=None, first_key=None):
        """Record this MR's own root post; a repeated bind keeps the first.

        The root is the post the first delivered result created, so two
        attempts that raced on the same MR converge on one thread instead of
        forking a second root for the same MR."""
        with self.transaction():
            self.db.execute(
                'INSERT OR IGNORE INTO mr_threads(project_id,iid,channel_id,root_id,'
                'author_id,first_key,created_at) VALUES (?,?,?,?,?,?,CURRENT_TIMESTAMP)',
                (int(project_id), int(iid), channel_id, root_id, author_id, first_key))
            row = self.db.execute('SELECT * FROM mr_threads WHERE project_id=? AND iid=?',
                                  (int(project_id), int(iid))).fetchone()
            return dict(row) if row else None

    # --- Administrator alerts -------------------------------------------------
    # Business notices live in ``outbox``; an alert about a failed business notice
    # must not, because ``retry()`` marks every unsent row of a task as sent. Alerts
    # get their own table in the same database, delivered by the same transport but
    # addressed to the fixed maintenance thread, independent of any business route.

    def enqueue_admin_alert(self, *, topic, dedup_key, stage, problem, payload,
                            task_id=None, project=None, mr_iid=None, last_error=None,
                            now=None):
        """Register one alert event; a repeat of the same (MR, problem) only counts.

        Returns True when a new row was created and False when an existing alert
        absorbed the repetition, so one problem never pings twice. A delivered
        alert keeps ``status='sent'`` and is never re-sent by the counter update.
        """
        now = int(now if now is not None else time.time())
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.transaction():
            row = self.db.execute('SELECT id FROM admin_alerts WHERE dedup_key=?',
                                  (dedup_key,)).fetchone()
            if row:
                # Keep the count and the latest error/attempt; the rendered alert
                # only changes for rows that have not been delivered yet.
                self.db.execute('UPDATE admin_alerts SET occurrences=occurrences+1,'
                                'last_error=?,payload=?,updated_at=? WHERE id=?',
                                ((last_error or '')[:300], encoded, now, row[0]))
                return False
            self.db.execute('INSERT INTO admin_alerts(topic,dedup_key,task_id,project,mr_iid,'
                            'stage,problem,payload,last_error,created_at,updated_at)'
                            ' VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                            (topic, dedup_key, task_id, project, mr_iid, stage, problem,
                             encoded, (last_error or '')[:300], now, now))
            return True

    def pending_admin_alerts(self, now=None):
        now = int(now if now is not None else time.time())
        with self.lock:
            rows = self.db.execute('SELECT * FROM admin_alerts WHERE status=?'
                                   ' AND next_attempt_at<=? ORDER BY id',
                                   ('pending', now)).fetchall()
        return [self._admin_alert(row) for row in rows]

    def admin_alerts(self, status=None):
        with self.lock:
            if status:
                rows = self.db.execute('SELECT * FROM admin_alerts WHERE status=?'
                                       ' ORDER BY id', (status,)).fetchall()
            else:
                rows = self.db.execute('SELECT * FROM admin_alerts ORDER BY id').fetchall()
        return [self._admin_alert(row) for row in rows]

    @staticmethod
    def _admin_alert(row):
        record = dict(row)
        try:
            record['payload'] = json.loads(record.get('payload') or '{}')
        except (TypeError, ValueError):
            record['payload'] = {}
        return record

    def admin_alert_sent(self, id, now=None):
        now = int(now if now is not None else time.time())
        with self.transaction():
            self.db.execute("UPDATE admin_alerts SET status='sent',sent_at=?,updated_at=?"
                            ' WHERE id=?', (now, now, id))

    def admin_alert_failed(self, id, error, next_attempt_at, now=None):
        now = int(now if now is not None else time.time())
        with self.transaction():
            self.db.execute('UPDATE admin_alerts SET attempts=attempts+1,last_error=?,'
                            'next_attempt_at=?,updated_at=? WHERE id=?',
                            ((error or '')[:300], int(next_attempt_at), now, id))

    def meta(self, key, default=None):
        with self.lock:
            row=self.db.execute('SELECT value FROM metadata WHERE key=?',(key,)).fetchone()
            return json.loads(row[0]) if row else default

    def meta_prefix(self, prefix):
        """Exact case-sensitive metadata prefix read (mapping conflict scans)."""
        prefix=str(prefix)
        with self.lock:
            rows=self.db.execute(
                'SELECT key,value FROM metadata WHERE substr(key,1,?)=? ORDER BY key',
                (len(prefix),prefix)).fetchall()
        result={}
        for key,value in rows:
            try:result[key]=json.loads(value)
            except (TypeError,ValueError):continue
        return result

    def set_meta(self, key, value):
        with self.transaction():
            self.db.execute('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,json.dumps(value)))
