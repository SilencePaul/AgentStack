#!/usr/bin/env python3
"""sbp9_handoff.py — 宿主侧结构化交接校验（复用 router/handoff.py，不另造成功标准）。

只有 versioned `router-handoff` 块参与判定：绑定 task/attempt/MR head/iid/project/target；
缺失、旧 SHA、篡改 checks、schema 缺陷一律拒收。"文字里写了 PASS" 不构成本轮任何判定。
BLOCKED 表示审核任务按契约完成（task 成功），不表示业务审核通过（business 不通过）。

流提取同样 fail-closed：不认识的流事件/内容块、JSON 流里混入的未解析行、错误的 result
帧都直接判失败；最终答案取「最后一次 tool_use 之后」的全部 assistant 文本，没有 tool_use
时取全部 assistant 文本（不靠「最后一条」掩盖更早的冲突块）；result 帧只在完全没有
assistant 文本时使用，绝不重复计入。正文的 ROUTER_REVIEW 标记必须与块内裁决一致。
"""
import argparse
import json
import os
import sys

BIN = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BIN)
import handoff  # noqa: E402  复用 Router 既有契约实现

KNOWN_EVENTS = ("system", "assistant", "user", "result")
KNOWN_BLOCKS = ("text", "thinking", "tool_use", "tool_result", "redacted_thinking")
MARKER = "ROUTER_REVIEW:"


class StreamError(ValueError):
    """The stream cannot be reduced to one trustworthy final answer."""


def text_from_stream(path):
    """CLI stream-json: the assistant's final answer, never tool chatter or examples.

    The final answer is every non-empty text-only assistant message after the last
    message that carried a tool_use block: that run is what the model emitted once it
    stopped calling tools. A stream with no tool_use is a single turn, so all of its
    assistant text counts -- keeping only the last message would hide an earlier
    conflicting block instead of letting the validator void it. Earlier assistant text
    (narration, quoted format examples), tool_use arguments and every tool_result/user
    frame are excluded. The `result` frame mirrors the final answer, so it is read only
    when no assistant text exists at all -- appending both would count one block twice.
    Unknown event types, unknown assistant content blocks, unparsed lines inside a JSON
    stream and an error result frame are refused, never silently skipped. A file with no
    typed event at all is a plain-text answer, so JSON-looking lines (the handoff block
    itself is one) are text, not events.
    """
    segments = []
    plain = []
    result = ""
    result_error = False
    typed = False
    unknown = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                plain.append(line)
                continue
            if not isinstance(d, dict) or d.get("type") not in KNOWN_EVENTS:
                # In a real stream this is an event we do not understand; in a
                # plain-text answer it is just a line (held until the end decides).
                plain.append(line)
                if isinstance(d, dict) and "type" in d:
                    unknown.append("event:" + str(d.get("type"))[:40])
                continue
            typed = True
            kind = d["type"]
            if kind == "assistant":
                content = (d.get("message") or {}).get("content") or []
                texts = []
                tool = False
                for c in content:
                    if not isinstance(c, dict) or c.get("type") not in KNOWN_BLOCKS:
                        unknown.append("block:" + str((c or {}).get("type") if
                                                      isinstance(c, dict) else c)[:40])
                        continue
                    if c["type"] == "text":
                        texts.append(c.get("text") or "")
                    elif c["type"] == "tool_use":
                        tool = True
                segments.append((tool, "\n".join(texts)))
            elif kind == "result":
                if d.get("is_error") is True:
                    result_error = True
                elif isinstance(d.get("result"), str):
                    result = d["result"]
    if not typed:
        return "\n".join(plain)
    if unknown:
        raise StreamError("unknown-stream-event:" + ",".join(unknown[:3]))
    if plain:
        raise StreamError("unparsed-stream-line:%d" % len(plain))
    if result_error:
        raise StreamError("result-error")
    last_tool = -1
    for index, (tool, _text) in enumerate(segments):
        if tool:
            last_tool = index
    if last_tool >= 0:
        body = "\n".join(t for _tool, t in segments[last_tool + 1:] if t.strip())
    else:
        body = "\n".join(t for _tool, t in segments if t.strip())
    if body.strip():
        return body
    if result.strip():
        return result
    return ""


def marker_errors(raw, verdict):
    """The prose marker must agree with the block; conflicting markers are refused."""
    states = []
    for line in str(raw or "").splitlines():
        line = line.strip()
        if line.startswith(MARKER):
            states.append(line[len(MARKER):].strip())
    if not states:
        return []
    distinct = sorted(set(states))
    errors = []
    if len(distinct) > 1:
        errors.append("marker-conflict:" + ",".join(distinct)[:80])
    last = states[-1]
    if last not in ("PASS", "BLOCKED"):
        errors.append("marker-invalid:" + last[:20])
    elif verdict and last != verdict:
        errors.append("marker-contradicts-verdict:%s!=%s" % (last, verdict))
    return errors


def write_result(path, res):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stream")
    ap.add_argument("--text")
    ap.add_argument("--task-hex", required=True)
    ap.add_argument("--attempt", type=int, default=1)
    ap.add_argument("--head", required=True)
    ap.add_argument("--iid", type=int, required=True)
    ap.add_argument("--project-id", type=int, required=True)
    ap.add_argument("--target", required=True)
    ap.add_argument("--stdout-truncated", action="store_true")
    ap.add_argument("--policy-json", default="{}",
                    help="Router 绑定的项目策略（必需检查/CI 是否必需/本地替代开关）")
    ap.add_argument("--tree", default="",
                    help="staged 检出（负向搜索由门禁在此自行执行；缺省则该类检查不通过）")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    base = {"task_id_hex": a.task_hex, "attempt": a.attempt,
            "bound": {"head": a.head, "iid": a.iid, "project_id": a.project_id,
                      "target": a.target},
            "stdout_truncated": bool(a.stdout_truncated)}
    try:
        raw = text_from_stream(a.stream) if a.stream else open(
            a.text, encoding="utf-8", errors="replace").read()
    except (StreamError, OSError) as exc:
        res = dict(base, present=False, valid=False, verdict=None,
                   errors=["stream:" + str(exc)[:200]], pass_errors=[], checks=[],
                   marker="", task_ok=False, business_pass=False, handoff_ok=False)
        write_result(a.out, res)
        print(json.dumps({k: res[k] for k in ("present", "valid", "verdict", "task_ok",
                                              "business_pass", "handoff_ok", "errors")},
                         ensure_ascii=False))
        return 1
    try:
        policy = json.loads(a.policy_json or "{}")
    except ValueError as exc:
        res = dict(base, present=False, valid=False, verdict=None,
                   errors=["policy-json:" + str(exc)[:200]], pass_errors=[], checks=[],
                   marker="", task_ok=False, business_pass=False, handoff_ok=False)
        write_result(a.out, res)
        print(json.dumps({k: res[k] for k in ("present", "valid", "verdict", "task_ok",
                                              "business_pass", "handoff_ok", "errors")},
                         ensure_ascii=False))
        return 1
    view = handoff.consume(
        handoff.collect(raw), task_id=a.task_hex, attempt=a.attempt,
        mr={"head": a.head, "iid": a.iid, "project_id": a.project_id, "target": a.target},
        required=True, policy=policy, tree=a.tree or None)
    marker = ""
    for line in raw.splitlines():
        if line.strip().startswith(MARKER):
            marker = line.strip()
    valid = bool(view.get("valid"))
    verdict = view.get("verdict")
    errors = list(view.get("errors") or [])
    conflicts = marker_errors(raw, verdict)
    if conflicts:
        valid = False
        verdict = None
        errors += conflicts
    res = dict(base,
               present=bool(view.get("present")), valid=valid,
               verdict=verdict, errors=errors,
               policy=view.get("policy"),
               pass_errors=view.get("pass_errors") or [],
               checks=view.get("checks") or [],
               marker=marker,
               # task 成功 = 契约成立且给出裁决（PASS 或 BLOCKED）；business 通过 = PASS 且证据齐
               task_ok=valid and verdict in ("PASS", "BLOCKED"),
               business_pass=valid and bool(view.get("pass_allowed")),
               handoff_ok=valid and bool(verdict) and not a.stdout_truncated)
    if a.stdout_truncated:
        res["errors"] = res["errors"] + ["stdout-truncated: 必要证据可能缺失，不得据此判成功"]
    write_result(a.out, res)
    print(json.dumps({k: res[k] for k in ("present", "valid", "verdict", "task_ok",
                                          "business_pass", "handoff_ok", "errors")},
                     ensure_ascii=False))
    return 0 if res["handoff_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
