"""Single-post notice composition.

A notice is one Mattermost post. Text that does not fit is reduced on whole lines
or whole items and says so explicitly: a slice that stops mid-sentence turns a
stated fact into a different one, and a silent omission reads as "there was
nothing else to report". One result is never split across numbered posts.

Two invariants keep the omission honest:

* the marker is appended only when something was really withheld -- a text that
  fits is returned byte-for-byte, never with a "0 lines omitted" tail;
* the marker, the surrounding header/footer and the delivery key are all counted
  inside the budget, so the final post (text + ``[router-delivery:key]``) can
  never exceed :data:`MAX_POST_CHARS` and be rejected at the last moment.
"""

MAX_POST_CHARS = 16000            # Mattermost rejects posts above 16383 characters.
DELIVERY_TEMPLATE = '\n\n[router-delivery:%s]'

# The complete report lives in the reviewed MR's own note, which the MR author can
# open; a host path is never offered as an author entry point.
OMITTED = '（超出单条上限，已省略 %d 行；完整报告见本次审核的 MR 评论）'


def post_budget(key=''):
    """Characters available once the delivery suffix and mention prefix are reserved."""
    return MAX_POST_CHARS - len(DELIVERY_TEMPLATE % str(key or '')) - 64


def _note(marker, omitted):
    return (marker % omitted) if '%d' in marker else marker


def _best_prefix(parts, budget, marker, joiner='\n'):
    """Longest whole-part prefix whose text plus an explicit marker fits *budget*.

    Returns ``(keep, note)`` for the best fitting prefix; ``keep == 0`` means not
    even one whole part fits, and the caller must fall back to a marked slice.
    """
    total = len(parts)
    prefix = [0] * (total + 1)
    for index, part in enumerate(parts):
        prefix[index + 1] = prefix[index] + len(part) + (len(joiner) if index else 0)
    best = (0, _note(marker, total) if total else '')
    for keep in range(total + 1):
        note = _note(marker, total - keep) if keep < total else ''
        size = prefix[keep] + ((len(joiner) + len(note)) if note else 0)
        if size <= budget:
            best = (keep, note)
    return best


def _marker_room(budget, marker, omitted):
    """Room for a head slice when no whole line fits."""
    note = _note(marker, omitted)
    return max(0, budget - len(note) - 1), note


def clip_lines(text, budget, marker=OMITTED):
    """Keep whole lines inside *budget*, marker included; never claim no omission."""
    text = str(text or '')
    budget = int(budget)
    if len(text) <= budget:
        return text
    lines = text.splitlines() or ['']
    keep, note = _best_prefix(lines, budget, marker)
    if keep:
        return '\n'.join(lines[:keep]) + '\n' + note
    # Not even the first line fits: keep a marked head slice rather than refuse.
    room, note = _marker_room(budget, marker, len(lines))
    if room < 8:
        return note[:budget]
    head = text[:room]
    if '\n' in head:
        kept = head.rsplit('\n', 1)[0]
        note = _note(marker, len(lines) - kept.count('\n') - 1)
        return kept + '\n' + note
    return head + '\n' + note


def clip_items(items, budget, marker=OMITTED):
    """Whole items only: an item is withheld intact rather than cut in half."""
    rows = [str(row) for row in items if str(row).strip()]
    if not rows:
        return ''
    budget = int(budget)
    text = '\n'.join(rows)
    if len(text) <= budget:
        return text
    keep, note = _best_prefix(rows, budget, marker)
    if keep:
        return '\n'.join(rows[:keep]) + '\n' + note
    room, note = _marker_room(budget, marker, len(rows))
    if room < 8:
        return note[:budget]
    return rows[0][:room] + '\n' + note
