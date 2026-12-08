#!/usr/bin/env python3
"""followup.py: follow-up digests for sessions resumed after their digest was captured.

Background. The SessionEnd hook distills a session when it ends. If the operator
later resumes that same session and keeps typing, the digest is already in done/,
so the hook used to log "already healed" and skip it, and the sweep skipped it
too, because it treats any session with a digest as known. Everything typed after
that first capture was invisible to the loop. The first full scan found 416 such
messages across 46 sessions, corrections and decisions among them, none of which
had reached a digest.

This script is the recovery AND the ongoing mechanism, built on the lanes the
loop already has rather than a parallel one:

    followup.py --dry-run             count only, write nothing
    followup.py --build               stage history into backfill/ (spare slots, 2b)
    followup.py --session <transcript> print one follow-up digest; exit 3 if none
                                      (bin/session-end-capture.sh calls this, with
                                      --next-name first for the file name, and
                                      writes the result into queue/)

Files are named `<sid>.followup-N.md`, never `<sid>.md`: that name holds the
original digest, so nothing an earlier heal filed is ever overwritten.

Trust boundary is the loop's usual one: the operator's typed rows and
human-origin queued messages only, through distill.py's own parsing. Context
lines are the operator's own neighbouring messages, never assistant text.

Idempotent: a message counts as missing only if no file under queue/, done/ or
backfill/ for that session already carries it at its own timestamp, so rerunning
--build or the hook never stages the same message twice.

Times are written in this machine's local time zone.
"""

import argparse
import glob
import json
import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import distill  # noqa: E402

ROOT = os.path.expanduser("~/.claude/self-heal")
QUEUE = os.path.join(ROOT, "queue")
DONE = os.path.join(ROOT, "done")
BACKFILL = os.path.join(ROOT, "backfill")
PROJECTS = os.path.expanduser("~/.claude/projects")

PER_MSG = 1200
PART_BUDGET = 10000          # same per-file budget as a normal digest
CONTEXT_EACH_SIDE = 2
DEDUPE_WINDOW_S = 180
WHEN_RE = re.compile(r"^- when: (\d{4}-\d\d-\d\d \d\d:\d\d) → (\d{4}-\d\d-\d\d \d\d:\d\d)", re.M)
# Harness-authored rows that arrive typed as user rows. distill.clean() already
# strips system-reminder and task-notification spans; these are the rest.
MACHINE_PREFIXES = ("<scheduled-task", "<task-notification", "<local-command",
                    "<system-reminder", "This session is being continued",
                    "Base directory for this skill", "[Request interrupted by user")


def local(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()


def her_messages(path):
    """Return (messages, is_sdk). messages: sorted [(utc_ts, kind, text)]."""
    out, sdk = [], False
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return out, sdk
    with fh:
        for line in fh:
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("entrypoint") == "sdk-cli":
                sdk = True
            ts = obj.get("timestamp") or ""
            if not ts:
                continue
            if obj.get("type") == "attachment":
                qp = distill.queued_human_prompt(obj)
                if qp and distill.clean(qp) and not distill.clean(qp).startswith(MACHINE_PREFIXES):
                    parsed = distill.parse_user_turn({"message": {"content": qp}})
                    if parsed:
                        out.append((ts, parsed[0], parsed[1]))
                continue
            if obj.get("type") != "user" or obj.get("isSidechain") or obj.get("isMeta") \
                    or obj.get("isCompactSummary"):
                continue
            content = (obj.get("message") or {}).get("content")
            if isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                continue
            raw = content if isinstance(content, str) else " ".join(
                b.get("text") or "" for b in (content or [])
                if isinstance(b, dict) and b.get("type") == "text")
            # Test the prefixes on the CLEANED text. The app now prepends a status
            # reminder ("Linked sessions now ...") to some typed messages, and testing
            # the raw text dropped those rows whole: 19 typed messages in resumed
            # sessions between 2026-09-14 and 2026-11-26 (fixed 2026-11-26).
            head = distill.clean(raw)
            if not head or head.startswith(MACHINE_PREFIXES):
                continue
            parsed = distill.parse_user_turn(obj)
            if parsed and not parsed[1].lstrip().startswith(MACHINE_PREFIXES):
                out.append((ts, parsed[0], parsed[1]))
    # A queued message that was also delivered normally appears twice, moments
    # apart: keep one. Only inside a short window, because people genuinely repeat
    # themselves (one session held the same short status line eight times), and a whole-session text
    # dedupe silently dropped 24 of that session's real messages in testing.
    last_seen, deduped = {}, []
    for row in sorted(out, key=lambda r: r[0]):
        key = row[2].strip()
        when = local(row[0])
        prior = last_seen.get(key)
        last_seen[key] = when
        if prior is not None and (when - prior).total_seconds() < DEDUPE_WINDOW_S:
            continue
        deduped.append(row)
    return deduped, sdk


def digest_end(sid):
    """Local datetime (minute precision) the original digest ends at, or None."""
    try:
        text = open(os.path.join(DONE, sid + ".md"), errors="replace").read()
    except OSError:
        return None
    m = WHEN_RE.search(text)
    if not m:
        return None
    return datetime.strptime(m.group(2), "%Y-%m-%d %H:%M").astimezone()


def held_lines(sid):
    """Every rendered message line any loop file already carries for this session."""
    lines = []
    for d in (QUEUE, DONE, BACKFILL):
        for p in glob.glob(os.path.join(d, sid + ".md")) + glob.glob(os.path.join(d, sid + ".*.md")):
            try:
                body = open(p, errors="replace").read().splitlines()
            except OSError:
                continue
            if os.path.basename(p) == sid + ".md":
                lines.extend(body)
            else:
                # Recovery files: unmarked lines are context the pass was told NOT
                # to judge, so only the > lines count as already learned from.
                lines.extend(l for l in body if l.startswith("> "))
    return lines


def is_held(row, lines):
    """True when a loop file already carries this message at its own timestamp.

    Stamp-anchored on purpose: "2" or "done" is a substring of every digest, so a
    plain text search would call a short message held when it never was. Digests
    stamp local HH:MM, the 2026-09-03 backfill stamped UTC HH:MM, follow-ups stamp
    local MM-DD HH:MM; any of the three counts.
    """
    ts, kind, text = row
    first = (text.strip().splitlines() or [""])[0][:120]
    if kind == "command":
        first = first.split(distill.ARG_SEP)[0]
    loc = local(ts)
    stamps = {loc.strftime("%H:%M"), ts[11:16], loc.strftime("%m-%d %H:%M")}
    pat = re.compile(r"^(?:> |  )?\[(" + "|".join(re.escape(s) for s in stamps) + r")\] \(?"
                     + re.escape(first))
    return any(pat.match(line) for line in lines)


def examine(sid, path):
    """Return a dict describing post-digest messages for one session, or None."""
    end = digest_end(sid)
    if end is None:
        return None
    msgs, sdk = her_messages(path)
    if sdk or not msgs:
        return None
    after = [r for r in msgs if local(r[0]).replace(second=0, microsecond=0) > end]
    if not after:
        return None
    lines = held_lines(sid)
    missing = [r for r in after if not is_held(r, lines)]
    return {"sid": sid, "path": path, "end": end, "msgs": msgs,
            "after": after, "missing": missing}


def render_parts(info, lane):
    """Render the missing messages (with the operator's own neighbouring context) as file bodies."""
    msgs, missing = info["msgs"], set(info["missing"])
    keep = set()
    for i, row in enumerate(msgs):
        if row in missing:
            keep.update(range(max(0, i - CONTEXT_EACH_SIDE),
                              min(len(msgs), i + CONTEXT_EACH_SIDE + 1)))
    blocks, prev, current = [], None, []
    for i in sorted(keep):
        if prev is not None and i != prev + 1 and current:
            current.append("   …")
        ts, kind, text = msgs[i]
        mark = "> " if msgs[i] in missing else "  "
        body = f"({text})" if kind == "command" else distill.shorten(text, PER_MSG)
        current.append(f"{mark}[{local(ts):%m-%d %H:%M}] {body}")
        prev = i
        blocks.append((msgs[i] in missing, "\n".join(current)))
        current = []

    # Split into parts under the per-file budget, never dropping a message.
    parts, buf, size = [], [], 0
    for is_missing, chunk in blocks:
        if buf and size + len(chunk) > PART_BUDGET and any(m for m, _ in buf):
            parts.append(buf)
            buf, size = [], 0
        buf.append((is_missing, chunk))
        size += len(chunk) + 1
    if buf:
        parts.append(buf)
    # A trailing part holding only context adds nothing: fold it into the previous one.
    if len(parts) > 1 and not any(m for m, _ in parts[-1]):
        parts[-2].extend(parts.pop())

    sid, end = info["sid"], info["end"]
    out = []
    for n, part in enumerate(parts, 1):
        recovered = sum(1 for m, _ in part if m)
        stamps = [c for m, c in part if m]
        first = re.search(r"\[(\d\d-\d\d \d\d:\d\d)\]", stamps[0]).group(1)
        last = re.search(r"\[(\d\d-\d\d \d\d:\d\d)\]", stamps[-1]).group(1)
        typed = sum(1 for m, c in part if m and not re.match(r"^> \[[^\]]+\] \(", c))
        header = [
            f"# Follow-up digest: {sid}" + (f" (part {n} of {len(parts)})" if len(parts) > 1 else ""),
            f"- when: {first} to {last} local time ({end:%Y})",
            f"- follows: done/{sid}.md, whose capture ended {end:%Y-%m-%d %H:%M} local time",
            f"- recovered: {recovered} message(s) typed after that digest was captured",
            f"- volume: {typed} typed user messages",
            "- why: the session was resumed after its digest was filed, and the capture hook "
            "and sweep both skipped sessions that already had a digest, so nothing typed "
            "afterwards reached this loop",
            f"- lane: {lane}",
            "- content: the operator's typed messages only, stamped in local time. Lines marked > "
            "are the messages this loop never saw and are what this pass is here to read; "
            "unmarked lines are the operator's own neighbouring messages, present only for context. "
            "Assistant and tool output are excluded, as everywhere in this loop.",
            "",
            "## Messages",
        ]
        out.append("\n".join(header + [c for _, c in part]) + "\n")
    return out


def next_names(sid, count):
    taken = set()
    for d in (QUEUE, DONE, BACKFILL):
        for p in glob.glob(os.path.join(d, sid + ".followup-*")):
            m = re.search(r"\.followup-(\d+)", os.path.basename(p))
            if m:
                taken.add(int(m.group(1)))
    names, n = [], 1
    while len(names) < count:
        if n not in taken:
            names.append(f"{sid}.followup-{n}.md")
        n += 1
    return names


def transcripts():
    for path in sorted(glob.glob(os.path.join(PROJECTS, "*", "*.jsonl"))):
        base = os.path.basename(path)
        if os.sep + "subagents" + os.sep in path or base.startswith("agent-"):
            continue
        yield os.path.splitext(base)[0], path


def scan():
    done_ids = {os.path.basename(p)[:-3] for p in glob.glob(os.path.join(DONE, "*.md"))
                if os.path.basename(p).count(".") == 1}
    found = []
    for sid, path in transcripts():
        if sid in done_ids:
            info = examine(sid, path)
            if info and info["missing"]:
                found.append(info)
    return found


def cmd_dry_run():
    found = scan()
    total = sum(len(i["missing"]) for i in found)
    print(f"follow-up dry run: {len(found)} session(s), {total} message(s) typed after "
          f"the digest and held nowhere in the loop. Nothing written.")
    for i in sorted(found, key=lambda i: i["end"]):
        kinds = [r[1] for r in i["missing"]]
        last = max(r[0] for r in i["msgs"])
        print(f"{i['sid']}  digest ends {i['end']:%Y-%m-%d %H:%M}  last message "
              f"{local(last):%Y-%m-%d %H:%M}  missing {len(i['missing'])} "
              f"(typed {kinds.count('typed')}, commands {kinds.count('command')})")
    return 0


def cmd_build():
    os.makedirs(BACKFILL, exist_ok=True)
    files = msgs = 0
    for info in scan():
        bodies = render_parts(info, "backfill (history recovered 2026-09-14; spare slots, section 2b)")
        for name, body in zip(next_names(info["sid"], len(bodies)), bodies):
            with open(os.path.join(BACKFILL, name), "w", encoding="utf-8") as f:
                f.write(body)
            print(f"staged backfill/{name}")
            files += 1
        msgs += len(info["missing"])
    print(f"follow-up build: {files} file(s), {msgs} recovered message(s) staged in backfill/")
    return 0


def cmd_session(path):
    """Print ONE follow-up digest for a transcript whose digest is already in done/.

    Exit 3 (gated, same meaning as distill.py) when there is nothing new. When the
    new messages overflow one part, only the first part prints and the caller runs
    again next sweep: each run is idempotent, so the rest follows on later passes.
    """
    sid = os.path.splitext(os.path.basename(path))[0]
    info = examine(sid, path)
    if not info or not info["missing"]:
        print(f"distill: gated (no messages after the {sid[:8]} digest that the loop lacks)",
              file=sys.stderr)
        return 3
    bodies = render_parts(info, "queue (resumed session, caught by the sweep)")
    sys.stdout.write(bodies[0])
    return 0


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--build", action="store_true")
    g.add_argument("--session", metavar="TRANSCRIPT")
    ap.add_argument("--next-name", action="store_true",
                    help="with --session: print only the file name the output should be saved as")
    args = ap.parse_args()
    if args.dry_run:
        return cmd_dry_run()
    if args.build:
        return cmd_build()
    if args.next_name:
        print(next_names(os.path.splitext(os.path.basename(args.session))[0], 1)[0])
        return 0
    return cmd_session(args.session)


if __name__ == "__main__":
    sys.exit(main())
