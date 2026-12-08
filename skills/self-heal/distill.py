#!/usr/bin/env python3
"""distill.py: compress a Claude session transcript (JSONL) into a compact
learning digest for the self-heal loop.

Design constraints (why this script is shaped the way it is):
- ONLY your own words count as preference signal. Assistant text and
  tool_result content are excluded entirely: they are where prompt-injection
  from web pages / tool output would live, and they dwarf user text in size.
- <system-reminder> spans inside user messages are harness noise (injected
  CLAUDE.md, hook output), not the user: stripped.
- Sidechain (subagent) and meta lines are not the user either: skipped.
- Slash-command invocations are kept as one-line markers: which skills she
  reaches for, and with what arguments, is itself a signal.
- Output is hard-capped so a heal pass over several sessions stays cheap.

Exit codes: 0 = digest on stdout, 3 = gated/skip (not an error), 2 = failure.
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime

# Separator between a command and its args in a digest line. Escaped because this file is
# published in the public toolkit; the character is the em dash the digests have always used.
ARG_SEP = " \u2014 "

# Tags may carry attributes since late 2026 (<system-reminder id="...">), on the opening
# and the closing tag alike, so both are matched loosely (fixed 2026-11-26).
SYSTEM_REMINDER_RE = re.compile(r"<system-reminder[^>]*>.*?</system-reminder[^>]*>", re.DOTALL)
COMMAND_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
# Harness-injected spans that arrive as user-role lines but are not the user:
# background-task completion notices, local command stdout echoes, the
# desktop app's side-session status pings, and a Terminal command run inside a
# session with "!" together with everything it printed (added 2026-12-08: one
# recovered file carried about 33,000 characters of git output filed as typed
# words; the three bash tags always arrive together).
HARNESS_NOISE_RE = re.compile(
    r"<task-notification>.*?</task-notification>|<local-command-stdout>.*?</local-command-stdout>"
    r"|<side-sessions-event>.*?</side-sessions-event>"
    r"|<bash-input>.*?</bash-input>|<bash-stdout>.*?</bash-stdout>|<bash-stderr>.*?</bash-stderr>",
    re.DOTALL,
)
# The note a session writes when it starts a side session arrives as a user row.
# It is that session's own text, never yours (added 2026-12-08). A survey of every
# transcript on one machine that day found 45 such rows, each the first typed row
# of its session: 43 open with one of the two headings below, and 2 carry a few
# typed words first, then a blank line, then the note. The note runs to the end of
# the row (background, then the task brief), so the row is cut at the heading and
# whatever was typed above it is kept.
HANDOVER_RE = re.compile(
    r"^(?:Background|Task) \(from the session that started this one\):[ \t]*$",
    re.MULTILINE,
)


def strip_handover(text):
    m = HANDOVER_RE.search(text)
    return text[: m.start()].strip() if m else text


def clean(text):
    text = SYSTEM_REMINDER_RE.sub("", text)
    text = HARNESS_NOISE_RE.sub("", text)
    return strip_handover(text.strip())


def queued_human_prompt(obj):
    """Return the text of a message you typed while a turn was already running.

    A message typed mid-turn is enqueued, and if the running turn picks it up the
    harness marks it 'absorbed_mid_turn' and NEVER writes a `type: "user"` row for
    it. The main loop only reads user rows, so those messages were invisible to
    this whole learning loop: 126 of them across 53 transcripts on 2026-09-03,
    two pointed corrections among them. That is a selection bias pointed at
    exactly the wrong target, because a message she types while Claude is
    mid-flight is often a correction, which section 3 calls the strongest signal
    there is. (Corrected 2026-09-14, proposal 79: "overwhelmingly" overstated it;
    /insights counted about 6 corrections in 29 such messages, 2026-09-01 to
    09-14.) It cost this loop a live mistake: the 2026-09-02 digest carried her
    first, tentative answer to a question of how often something should run, and
    not the firmer answer that superseded it ten minutes later, so the 09-03 pass
    nearly filed a proposal arguing her own settled decision back at her, citing
    her own words.

    The trust boundary is unchanged, and this is the narrowest possible opening:
    ONLY `queued_command` attachments carrying `origin.kind == "human"`. Every
    other attachment type stays excluded, which matters, because siblings in the
    same stream carry edited-file snippets, skill listings and token reminders,
    none of which are her voice.
    """
    if obj.get("isSidechain") or obj.get("isMeta"):
        return None
    att = obj.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return None
    if (att.get("origin") or {}).get("kind") != "human":
        return None
    prompt = att.get("prompt")
    return prompt if isinstance(prompt, str) and prompt.strip() else None


def shorten(text, cap):
    if len(text) <= cap:
        return text
    head = text[: max(cap - 300, 200)]
    tail = text[-200:]
    return f"{head}\n…[truncated {len(text) - len(head) - len(tail)} chars]…\n{tail}"


def parse_user_turn(obj):
    """Return (kind, text) for a user line, or None if it isn't real user input.
    kind is 'typed' | 'command' | 'note'."""
    msg = obj.get("message") or {}
    content = msg.get("content")

    if isinstance(content, str):
        cmd = COMMAND_NAME_RE.search(content)
        if cmd:
            args = COMMAND_ARGS_RE.search(content)
            arg_txt = clean(args.group(1))[:200] if args else ""
            name = cmd.group(1).strip()
            return ("command", f"invoked {name}" + (f"{ARG_SEP}args: {arg_txt}" if arg_txt else ""))
        text = clean(content)
        return ("typed", text) if text else None

    if isinstance(content, list):
        parts, attachments = [], 0
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                t = clean(block.get("text") or "")
                if t:
                    parts.append(t)
            elif btype == "image":
                attachments += 1
            # tool_result and everything else: not the user: dropped.
        if parts:
            prefix = f"[attached {attachments} image(s)] " if attachments else ""
            return ("typed", prefix + "\n".join(parts))
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("transcript")
    ap.add_argument("--facets-dir", default=os.path.expanduser("~/.claude/usage-data/facets"))
    ap.add_argument("--max-chars", type=int, default=10000, help="total budget for the messages section")
    ap.add_argument("--per-msg", type=int, default=1200)
    ap.add_argument("--min-user-msgs", type=int, default=0,
                    help="exit 3 unless at least this many typed user messages")
    ap.add_argument("--skip-if-first-cmd", default="",
                    help="exit 3 if the first user turn is a command invocation containing this substring (loop guard)")
    ap.add_argument("--skip-if-content-before", default="",
                    help="exit 3 if the transcript's FIRST timestamp predates this ISO datetime. "
                         "File mtime is unreliable as a recency signal (resumed/rewritten sessions "
                         "carry fresh mtimes over month-old content), so the sweep gates on content age.")
    args = ap.parse_args()

    turns = []          # (timestamp, kind, text)
    meta = {"cwd": "", "gitBranch": "", "version": "", "entrypoint": "", "sessionId": ""}
    first_ts = last_ts = None
    counts = {"assistant": 0}
    commands = []
    queued = []
    seen_uuids = set()

    try:
        with open(args.transcript, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(obj, dict):
                    continue
                # A compacted or rewritten transcript can carry the SAME row (same
                # uuid) several times; 2a525fc5 on 2026-09-28 held each message x4.
                # Skip by uuid only: a message she genuinely retyped has a new uuid.
                uid = obj.get("uuid")
                if uid:
                    if uid in seen_uuids:
                        continue
                    seen_uuids.add(uid)
                ltype = obj.get("type")
                ts = obj.get("timestamp") or ""
                if ts:
                    first_ts = first_ts or ts
                    last_ts = ts
                if ltype == "assistant":
                    counts["assistant"] += 1
                    continue
                if ltype == "attachment":
                    qp = queued_human_prompt(obj)
                    if qp:
                        queued.append((ts, qp))
                    continue
                if ltype != "user" or obj.get("isSidechain") or obj.get("isMeta") or obj.get("isCompactSummary"):
                    continue
                for key in meta:
                    if not meta[key] and obj.get(key):
                        meta[key] = str(obj[key])
                parsed = parse_user_turn(obj)
                if parsed:
                    kind, text = parsed
                    if kind == "command":
                        name = text.split(ARG_SEP)[0].replace("invoked ", "")
                        commands.append(name)
                    turns.append((ts, kind, text))
    except OSError as e:
        print(f"distill: cannot read transcript: {e}", file=sys.stderr)
        return 2

    # Merge in the mid-turn messages (see queued_human_prompt). A queued message
    # that was NOT absorbed is also delivered as an ordinary user row, so the same
    # text would land twice; suppress any queued copy whose text already appears as
    # a real turn. Absorbed ones match nothing and are the whole point of this.
    if queued:
        seen = {t[2].strip() for t in turns}
        for ts, prompt in queued:
            parsed = parse_user_turn({"message": {"content": prompt}})
            if not parsed:
                continue
            kind, text = parsed
            if text.strip() in seen:
                continue
            seen.add(text.strip())
            if kind == "command":
                commands.append(text.split(ARG_SEP)[0].replace("invoked ", ""))
            turns.append((ts, kind, text))
        turns.sort(key=lambda t: t[0])

    typed = [t for t in turns if t[1] == "typed"]

    # Loop guard: a session whose first user turn invokes self-heal IS a heal
    # run: learning from it would make the loop study itself. Two shapes reach
    # here: a slash-command invocation (kind "command"), and a scheduled-task
    # run, which arrives as a typed message whose text is a <scheduled-task>
    # block. Catch both, but keep the typed case precise: only gate when the
    # turn is actually a scheduled-task block referencing the skip substring, so
    # an ordinary message that merely mentions "self-heal" is not swallowed.
    if args.skip_if_first_cmd and turns:
        first_kind, first_text = turns[0][1], turns[0][2]
        is_command_run = first_kind == "command" and args.skip_if_first_cmd in first_text
        is_scheduled_run = "<scheduled-task" in first_text and args.skip_if_first_cmd in first_text
        if is_command_run or is_scheduled_run:
            print(f"distill: gated (first turn is {args.skip_if_first_cmd} run)", file=sys.stderr)
            return 3

    # General scheduled-task guard: a session whose ONLY typed messages are
    # <scheduled-task> blocks carries no preference signal; it is an automated
    # run (self-heal-daily, treat-weekly-council, treat-pickup-brief, …), not
    # you working, and it burns a drain slot a real session needs. If she
    # typed any genuine follow-up in the same session, that is a real typed turn
    # and keeps the session out of this gate.
    if typed and all("<scheduled-task" in t[2] for t in typed):
        print("distill: gated (scheduled-task run, no user signal)", file=sys.stderr)
        return 3

    # Autonomous skill-launcher guard: some loops (gitscore weekly, etc.) start a
    # session with a machine-generated "run one full cycle in Automated mode"
    # message. It is a launcher firing a skill, not you working; no
    # preference signal, and it burns a drain slot. Gate a session whose EVERY
    # typed message is such a launch. A single genuine follow-up she types keeps
    # the session in (same escape hatch as the scheduled-task guard above).
    # The noun varies by loop ("full cycle", "full sync", "the full heal pass"),
    # and a launchd `claude -p` run arrives bare (no <scheduled-task> wrapper),
    # so the earlier guard cannot see it: daily-sync's 07:20 run reached the
    # queue on 2026-07-28 and burned a slot. Match the invariant instead: the
    # literal "in automated mode" tail after a short "run … full …" head. That
    # tail is launcher boilerplate; you do not type it.
    # Widened 2026-08-20 (Proposal 54 option 4): the good-news launcher says
    # "Invoke the good-news skill … in Automated mode" (no "run", no "full"),
    # so the original head missed it and it burned a slot on 2026-08-19 AND
    # 2026-08-20. Second defect fixed here: the all() test required EVERY typed
    # message to match, so the harness's own network-interruption boilerplate
    # ("Your previous response was cut off…"), which appeared as message 2 in
    # three of those runs, kept the session in even when message 1 was a pure
    # launcher. Filter that boilerplate out before deciding, rather than
    # counting it as your voice.
    _launch = re.compile(
        r"(?:run\s+(?:one\s+|a\s+|the\s+)?full\s+[\w\s-]{0,24}?"
        r"|invoke\s+the\s+[\w-]{1,32}\s+skill\b[\s\S]{0,120}?)"
        r"in\s+automated\s+mode", re.I)
    _harness = re.compile(
        r"your previous response was cut off|continue exactly where the run left off", re.I)
    _signal = [t for t in typed if not _harness.search(t[2])]
    if _signal and all(_launch.search(t[2]) for t in _signal):
        print("distill: gated (autonomous skill-launcher run, no user signal)", file=sys.stderr)
        return 3

    # Minimum-substance gate (2026-08-20, Proposal 54 option 4). A session whose
    # entire human content is a few characters teaches nothing by construction:
    # on 2026-08-19 four one-line health-check probes and two one-word greeting
    # sessions were queued, and they took 6 of the 10 slots in the 8/20 pass.
    # Three conditions together, because the char floor ALONE is not safe: a
    # real instruction of under 20 characters was load-bearing evidence in that
    # same pass. So also require that she invoked no slash command and
    # that the session did essentially nothing: a probe answers in one turn,
    # while a short directive of hers sets off a long run of real work. Any one
    # of the three failing keeps the session in.
    _typed_chars = sum(len(t[2].strip()) for t in typed)
    if typed and _typed_chars < 25 and not commands and counts["assistant"] <= 2:
        print(f"distill: gated (probe session: {_typed_chars} chars typed, "
              f"no command, {counts['assistant']} assistant turn(s))", file=sys.stderr)
        return 3

    # Content-age gate. The sweep must not re-mine history that predates the loop
    # (already covered by /insights); but file mtime lies: a resumed or rewritten
    # transcript carries today's mtime over month-old content, so mtime-based
    # sweeping keeps dragging stale sessions back in. Gate on when the session
    # ACTUALLY happened. Fails open on an unparseable cutoff so a bad argument
    # can never silently block the whole sweep.
    # Compare the session's END, not its start: the sweep's real question is
    # "did this session END since the last sweep", so a long session that spans
    # the watermark (or a genuinely resumed one) is still captured, while a file
    # merely rewritten today over old content is not. Measured on this machine:
    # every drifted transcript's last real turn predates its mtime by days.
    if args.skip_if_content_before and (last_ts or first_ts):
        try:
            cutoff = datetime.fromisoformat(args.skip_if_content_before.replace("Z", "+00:00"))
            if cutoff.tzinfo is None:
                cutoff = cutoff.astimezone()
            ended = datetime.fromisoformat((last_ts or first_ts).replace("Z", "+00:00"))
            if ended < cutoff:
                print(f"distill: gated (content ends {ended.astimezone():%Y-%m-%d %H:%M} local, "
                      f"before cutoff {cutoff.astimezone():%Y-%m-%d %H:%M})", file=sys.stderr)
                return 3
        except (ValueError, TypeError):
            pass

    if len(typed) < args.min_user_msgs:
        print(f"distill: gated ({len(typed)} typed user messages < {args.min_user_msgs})", file=sys.stderr)
        return 3

    sid = meta["sessionId"] or os.path.basename(args.transcript).replace(".jsonl", "")

    def fmt_ts(ts):
        # Transcript timestamps are UTC (ISO-8601 with a trailing Z). Render in
        # the machine's local timezone so evidence dates/times in digests match
        # the wall clock you actually spoke at (an evening EDT session was
        # being attributed to the next UTC day). Fall back to the raw slice if
        # parsing fails.
        if not ts:
            return "?"
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            return ts.replace("T", " ")[:16]

    # Render messages within budget; if over, shrink the per-message cap so
    # nothing is dropped outright (corrections often come late in a session).
    def render(per_msg):
        out = []
        for ts, kind, text in turns:
            stamp = fmt_ts(ts)[11:16] or "--:--"
            if kind == "command":
                out.append(f"[{stamp}] ({text})")
            else:
                out.append(f"[{stamp}] {shorten(text, per_msg)}")
        return "\n\n".join(out)

    body = render(args.per_msg)
    if len(body) > args.max_chars and turns:
        body = render(max(300, args.max_chars // max(len(turns), 1)))
        body = body[: args.max_chars] + "\n…[digest hit total budget]"

    lines = [
        f"# Session digest: {sid}",
        f"- when: {fmt_ts(first_ts)} → {fmt_ts(last_ts)}",
        f"- cwd: {meta['cwd'] or '?'} | branch: {meta['gitBranch'] or '-'} | app: {meta['entrypoint'] or '?'} v{meta['version'] or '?'}",
        f"- volume: {len(typed)} typed user messages, {counts['assistant']} assistant turns",
        f"- commands invoked: {', '.join(dict.fromkeys(commands)) or 'none'}",
        "- content: text from your turns only; assistant/tool output excluded by design; her turns may quote pasted third-party material (trust boundary applies)",
        "",
        "## User messages (chronological)",
        body or "(none)",
    ]

    facet_path = os.path.join(args.facets_dir, f"{sid}.json")
    if os.path.isfile(facet_path):
        try:
            with open(facet_path, encoding="utf-8") as f:
                facet = json.load(f)
            keep = ["underlying_goal", "outcome", "session_type", "claude_helpfulness",
                    "user_satisfaction_counts", "friction_counts", "friction_detail",
                    "primary_success", "brief_summary"]
            lines += ["", "## Insights facet (pre-analyzed by /insights)"]
            for k in keep:
                v = facet.get(k)
                if v not in (None, "", {}, []):
                    lines.append(f"- {k}: {json.dumps(v) if isinstance(v, (dict, list)) else v}")
        except (OSError, json.JSONDecodeError):
            pass

    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
