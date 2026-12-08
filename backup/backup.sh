#!/bin/sh
# backup.sh: mirror your durable Claude Code assets into a PRIVATE GitHub repo.
# Idempotent: commits and pushes only when something actually changed.
#
# Included:  ~/.claude/CLAUDE.md, ~/.claude/settings.json, ~/.claude/skills/,
#            ~/.claude/agents/, ~/.claude/bin/, and whatever else you add below.
# EXCLUDED, permanently:  anything with PII (job-search, finance, personal notes)
#            and anything matching the secrets tripwire below.
#
# KEEP THIS LIST HONEST WHEN FILES SPLIT. The include list names files, so the day you
# split a growing file into an archive or a log, the moved content leaves the mirror
# silently and the backup keeps reporting success over a smaller and smaller surface.
# Whenever a cleanup moves content out of a mirrored file, its destination joins this
# list in the same change, or the cleanup is a data-loss bug wearing a tidiness costume.
#
# Setup:     set REPO to your own PRIVATE repo (create it private; this is a backup,
#            not a publication). Requires the `gh` CLI, authenticated (`gh auth login`),
#            and file(1), which every macOS and Linux install has.
# Run:       sh backup.sh   (or detached: nohup sh backup.sh > backup-now.out 2>&1 &)
#            A big mirror can outlast an agent's foreground time limit, and a run
#            killed part way backs up nothing, so agents should start it in the background.
# Schedule:  add a launchd job (macOS) or cron entry to run it daily.
#
# Exit codes: 0 backed up, or nothing changed. 2 a guard refused to commit (the log line
# names the file and the guard). 70 the run stopped part way (most likely an unset
# variable), so nothing after that line ran. 75 another run held the lock for the whole
# wait, so this one backed up nothing.
#
# Every guard below fails CLOSED and names what it refused. Fix the SOURCE, never the
# rule: a guard that is loosened every time it fires is a guard someone eventually turns off.
set -eu
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

# --- configure these ---
REPO="your-username/your-private-backup-repo"     # PRIVATE repo
STAGE="$HOME/.claude-backup/stage"                # local staging mirror
# Name of a history-aware secret-scanning workflow in that repo (the `name:` field
# of the workflow YAML). This kit ships one at .github/workflows/gitleaks.yml, so
# copy that into your backup repo and set this to "gitleaks" to turn the post-push
# verification on. Leave it empty to skip that check entirely.
SCAN_WORKFLOW=""
LOCK_WAIT=2700                                    # seconds to wait for another run
# -----------------------

LOG="$HOME/.claude-backup/backup.log"
mkdir -p "$STAGE" "$(dirname "$LOG")"
say() { echo "$(date '+%Y-%m-%d %H:%M:%S')  $1" | tee -a "$LOG"; }

# ---- one run at a time ----
# Staging is shared, and the guards below read it once before the commit, so a second run
# copying into it after the first run's checks would be pushed unchecked by the first. Two
# scheduled or hand-started runs a minute apart are common enough to plan for. The lock
# records its run's pid AND that process's start time, because a pid alone is reused by
# the OS within hours, and a dead run's reused pid would otherwise read as "still going".
# A run that finds the lock held waits for the holder, then backs up from the start; if the
# holder outlasts LOCK_WAIT it exits 75 having touched nothing. Never 0: a run that backed
# up nothing must not read as a success to whatever scheduled it.
LOCK="$HOME/.claude-backup/.lock"
lock_start() { TZ=UTC LC_ALL=C ps -p "$1" -o lstart= 2>/dev/null | awk '{ $1 = $1; print }'; }
lock_holder() {  # prints the holder's pid while that process is still the run that took the lock
  _lh_pid=$(cat "$LOCK/pid" 2>/dev/null || true)
  case "$_lh_pid" in ''|*[!0-9]*) return 0 ;; esac
  _lh_now=$(lock_start "$_lh_pid" || true)
  [ -n "$_lh_now" ] || return 0
  [ "$_lh_now" != "$(cat "$LOCK/start" 2>/dev/null || true)" ] || echo "$_lh_pid"
  return 0
}
_lk_waited=0
until mkdir "$LOCK" 2>/dev/null; do
  _lk_pid=$(lock_holder)
  # A lock made in the last minute with no pid yet is a run between its mkdir and the
  # lines below: wait on it like a live run rather than clearing it.
  if [ -z "$_lk_pid" ] && [ ! -s "$LOCK/pid" ] && [ -n "$(find "$LOCK" -maxdepth 0 -mmin -1 2>/dev/null)" ]; then
    _lk_pid="not written yet"
  fi
  if [ -z "$_lk_pid" ]; then
    say "note: cleared a lock left by a run that is no longer alive"
    rm -rf "$LOCK"
    continue
  fi
  if [ "$_lk_waited" -ge "$LOCK_WAIT" ]; then
    say "ABORT: another backup run (pid $_lk_pid) still holds the lock after $((LOCK_WAIT / 60)) minutes, so this run backed up nothing (exit 75)"
    exit 75
  fi
  [ "$_lk_waited" -gt 0 ] || say "another backup run (pid $_lk_pid) is still going; waiting for it, up to $((LOCK_WAIT / 60)) minutes"
  sleep 5
  _lk_waited=$((_lk_waited + 5))
done
lock_start $$ > "$LOCK/start" || true
echo $$ > "$LOCK/pid"
# Under macOS's /bin/sh (bash 3.2), a `set -eu` script with an EXIT trap that stops on an
# unset variable exits 0, so a run that died part way reads as a finished backup. Only the
# last line of this file (and the "nothing changed" exit) marks the run finished; any other
# exit 0 becomes 70. The trap is also what releases the lock, on every way out.
trap '_bk_rc=$?; rm -rf "$LOCK"; if [ "$_bk_rc" -eq 0 ] && [ -z "${_bk_done:-}" ]; then say "ABORT: this run stopped before its last line (an unset variable?), so it exits 70, not 0"; exit 70; fi' EXIT

# ---- one-time init ----
if [ ! -d "$STAGE/.git" ]; then
  git -C "$STAGE" init -q -b main
  say "initialized staging repo at $STAGE"
fi
if ! git -C "$STAGE" remote get-url origin >/dev/null 2>&1; then
  if ! gh repo view "$REPO" >/dev/null 2>&1; then
    gh repo create "$REPO" --private -d "Claude Code assets backup" >/dev/null
    say "created PRIVATE GitHub repo $REPO"
  fi
  git -C "$STAGE" remote add origin "https://github.com/$REPO.git"
fi

# ---- mirror sources (rsync --delete keeps the mirror exact) ----
# Containers stay local. No guard below can read inside an archive, a PDF or an Office
# file (they are compressed), so a secret or a private word inside one would pass every
# check. --delete-excluded also retracts a file from the mirror the day it starts matching
# an exclude. These names only cover the obvious lowercase spellings; the content check
# further down catches a container under any other name and stops the run.
mirror() {  # mirror <source-dir/> <dest-dir/>
  rsync -a --delete --delete-excluded --exclude '.DS_Store' \
    --exclude '*.zip' --exclude '*.skill' --exclude '*.tar' --exclude '*.tgz' --exclude '*.gz' \
    --exclude '*.bz2' --exclude '*.xz' --exclude '*.7z' --exclude '*.rar' --exclude '*.bundle' \
    --exclude '*.pdf' --exclude '*.docx' --exclude '*.xlsx' --exclude '*.pptx' \
    --exclude '*.doc' --exclude '*.xls' --exclude '*.ppt' \
    "$1" "$2"
}
mkdir -p "$STAGE/claude-config"
mirror "$HOME/.claude/skills/" "$STAGE/claude-config/skills/"
mirror "$HOME/.claude/agents/" "$STAGE/claude-config/agents/"
mirror "$HOME/.claude/bin/"    "$STAGE/claude-config/bin/"
cp "$HOME/.claude/CLAUDE.md"      "$STAGE/claude-config/CLAUDE.md"      2>/dev/null || true
cp "$HOME/.claude/settings.json" "$STAGE/claude-config/settings.json" 2>/dev/null || true

# ---- guard 1: nothing in staging the checks below cannot read ----
# A socket, pipe or device file makes grep fail (or, for a pipe, wait forever), and a
# failed read can switch a content check off for the whole run.
SPECIAL=$(cd "$STAGE" && find . -not -path './.git/*' \( -type s -o -type p -o -type b -o -type c \) -print \
  | head -5 | sed 's|^\./||' | tr '\n' ' ') || true
if [ -n "$SPECIAL" ]; then
  say "ABORT: socket, pipe or device file(s) in staging, which the content checks cannot read, NOT committing: $SPECIAL"
  exit 2
fi

# ---- guard 2: secrets tripwire by NAME, in any letter case ----
# Every new platform brings its own secrets filename (.env, then .env.local, then a
# Workers .dev.vars, then whatever comes next), so prove this tripwire against a new tree
# BEFORE you add that tree to the mirror, and grow the list from what the proof finds.
# Placeholder templates (.env.example, .sample, .template) stay exempt: a tripwire that
# fires on every run is one somebody eventually disables.
BAD=$(cd "$STAGE" && find . -type f \( -iname "client_secret*" -o -iname "*token*.json" -o \
      -iname ".*token*" -o -iname "id_rsa*" -o -iname "id_ed25519*" -o -iname "id_ecdsa*" -o \
      -iname "id_dsa*" -o -iname "*.p12" -o -iname "*.pfx" -o -iname "*.jks" -o \
      -iname "*.keystore" -o -iname "*.kdbx" -o -iname "*.key" -o -iname "*.pem" -o \
      -iname ".env" -o -iname ".env.*" -o -iname ".env[_-]*" -o -iname "*.env" -o \
      -iname ".envrc" -o -iname ".netrc" -o -iname "_netrc" -o -iname ".npmrc" -o \
      -iname ".pgpass" -o -iname ".git-credentials" -o -iname ".pypirc" -o \
      -iname ".dev.vars" -o -iname ".dev.vars.*" -o -iname "credentials*.json" \) \
      -not -name ".env.example" -not -name ".env.sample" -not -name ".env.template" \
      -not -name ".dev.vars.example" -not -path "./.git/*" | head -5)
if [ -n "$BAD" ]; then
  say "ABORT: credential-shaped file(s) in staging, NOT committing: $BAD"
  exit 2
fi

# ---- guard 3: every staged file must be something the scans can read ----
# A filter is only as wide as what it can read. A guard keyed on file NAMES protects only
# the names someone thought of: a .skill package is a zip, a copied .git folder holds
# compressed objects with no extension at all, and UTF-16 text is invisible to grep. So
# this is an ALLOW-list of types, read from each file's content by file(1): plain ASCII
# or UTF-8 text, known images, fonts and audio pass, and anything else stops the run and
# is named. A refused file stays local: exclude it at its source, or convert it to plain
# text at the source. Widen OK_TYPES only for a type the scans below can actually read.
command -v file >/dev/null 2>&1 \
  || { say "ABORT: file(1) is missing, so the check for unreadable files cannot run, NOT committing"; exit 2; }
OK_TYPES='^(text/[-+.a-z0-9]+|application/(json|xml|javascript|x-ndjson)|image/svg[+]xml); charset=(us-ascii|utf-8)$|^(image/(png|jpeg|gif|webp|bmp|tiff|heic|x-icns|vnd[.]microsoft[.]icon)|font/(sfnt|ttf|otf|woff|woff2|collection)|application/vnd[.]ms-opentype|audio/(mpeg|x-m4a)|inode/x-empty); charset=binary$'
CHK="$(mktemp -d "${TMPDIR:-/tmp}/backup-check.XXXXXX")"
( cd "$STAGE" && find . -type f -not -path './.git/*' ) > "$CHK/list"
CHK_N=$(wc -l < "$CHK/list" | tr -d ' ')
( cd "$STAGE" && tr '\n' '\000' < "$CHK/list" | xargs -0 file -b --mime ) > "$CHK/mime" 2>/dev/null || true
if [ "$(wc -l < "$CHK/mime" | tr -d ' ')" != "$CHK_N" ]; then
  # A check that cannot show it read every file has not checked them all.
  rm -rf "$CHK"
  say "ABORT: file(1) did not describe every one of the $CHK_N staged files, so the type check is incomplete, NOT committing"
  exit 2
fi
SEP="$(printf '\036')"
REFUSED=$(paste -d "$SEP" "$CHK/list" "$CHK/mime" | OK="$OK_TYPES" awk -F "$SEP" \
  '$NF !~ ENVIRON["OK"] { n = $1; sub(/^[.]\//, "", n); print n " (" $NF ")" }' | head -5 | tr '\n' ' ')
rm -rf "$CHK"
if [ -n "$REFUSED" ]; then
  say "ABORT: file(s) that are not plain text, an image, a font or audio reached staging, and no scan can read inside them, NOT committing: $REFUSED"
  exit 2
fi

# ---- guard 4: secrets tripwire by CONTENT ----
# Decided from what grep PRINTED, never from its exit code: BSD grep exits 2 on one
# unreadable file even after it has listed a match, and `if grep` reads that 2 as "no
# match", so a single unreadable file would switch this check off. A read error stops
# the run too. -D skip keeps grep from waiting forever on a pipe.
SECRET_RX='gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|sk-proj-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY( BLOCK)?-----|sk_(live|test)_[A-Za-z0-9]{20,}|rk_(live|test)_[A-Za-z0-9]{20,}|whsec_[A-Za-z0-9]{20,}|sk_[a-f0-9]{40,}|eyJ[A-Za-z0-9_-]{10,}[.][A-Za-z0-9_-]{10,}[.][A-Za-z0-9_-]{10,}'
SECRET_LIST="$(mktemp "${TMPDIR:-/tmp}/backup-secrets.XXXXXX")"
SECRET_RC=0
grep -rlE -D skip "$SECRET_RX" "$STAGE" --exclude-dir=.git > "$SECRET_LIST" 2>/dev/null || SECRET_RC=$?
if [ -s "$SECRET_LIST" ]; then
  HIT=$(head -3 "$SECRET_LIST" | sed "s|$STAGE/||" | tr '\n' ' ')
  rm -f "$SECRET_LIST"
  say "ABORT: token-like string found in staged content, NOT committing: $HIT"
  exit 2
fi
rm -f "$SECRET_LIST"
if [ "$SECRET_RC" -gt 1 ]; then
  say "ABORT: the secrets check could not read every staged file (grep exit $SECRET_RC), NOT committing"
  exit 2
fi

# ---- guard 5: gitleaks BEFORE the push, when it is installed ----
# The pattern above knows about a dozen token formats; gitleaks knows hundreds. A scan in
# CI after the push can report a leak but never stop one, so run it here first, with the
# same config CI uses (.gitleaks.toml at the repo root, if you keep one).
if command -v gitleaks >/dev/null 2>&1; then
  GL_OUT="$(mktemp "${TMPDIR:-/tmp}/backup-gitleaks.XXXXXX")"
  GL_RC=0
  if [ -f "$STAGE/.gitleaks.toml" ]; then
    gitleaks dir "$STAGE" --no-banner --redact --exit-code 1 --config "$STAGE/.gitleaks.toml" > "$GL_OUT" 2>&1 || GL_RC=$?
  else
    gitleaks dir "$STAGE" --no-banner --redact --exit-code 1 > "$GL_OUT" 2>&1 || GL_RC=$?
  fi
  if [ "$GL_RC" -ne 0 ]; then
    say "ABORT: gitleaks found possible secrets in staging, or could not run (exit $GL_RC), NOT committing. Report, values redacted: $GL_OUT"
    exit 2
  fi
  rm -f "$GL_OUT"
else
  say "note: gitleaks is not installed here, so the pre-push scan was skipped (the checks above and any CI scan still ran)"
fi

# ---- commit + push only on change ----
cd "$STAGE"
git add -A
if git diff --cached --quiet; then
  say "no changes, nothing to back up"
  _bk_done=1
  exit 0
fi
CHANGED=$(git diff --cached --stat | tail -1)
git commit -q -m "backup: $(date '+%Y-%m-%d %H:%M'), $CHANGED"
git push -q -u origin main
say "backed up + pushed: $CHANGED"

# ---- confirm the CI secret scan actually ran and passed ----
# The guards above inspect only THIS commit's staged content. The CI workflow is the second
# layer, and it is easy to never notice when it stops firing: a provider incident, a renamed
# action, a revoked token, and the scan is silently off while the backup keeps reporting
# success. A secret scanner that fails quietly is worse than none, because it is trusted.
# Know what it covers: gitleaks-action v3 scans only the commits in a PUSH; only a manual
# run of the workflow scans the full history. NON-FATAL by design: the mirror is already
# pushed and safe on disk, so this only ever reports. It never fails the backup.
if [ -n "$SCAN_WORKFLOW" ]; then
  if ! command -v gh >/dev/null 2>&1; then
    say "warn: scan result unverified (gh CLI not on PATH)"
  elif ! gh auth status >/dev/null 2>&1; then
    say "warn: scan result unverified (gh not authenticated)"
  else
    PUSHED_SHA=$(git rev-parse HEAD)
    SHORT=$(echo "$PUSHED_SHA" | cut -c1-7)
    SCAN=""
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      sleep 12
      SCAN=$(gh run list --repo "$REPO" --limit 20 \
               --json headSha,status,conclusion,workflowName \
               --jq ".[] | select(.headSha==\"$PUSHED_SHA\" and .workflowName==\"$SCAN_WORKFLOW\") | \"\(.status)/\(.conclusion)\"" \
             2>/dev/null | head -1) || SCAN=""
      case "$SCAN" in
        completed/*) break ;;
      esac
    done
    case "$SCAN" in
      completed/success)
        say "secret scan: PASS on $SHORT (the commits in this push are clean; a manual run of the workflow checks the full history)" ;;
      completed/*)
        say "ALERT: secret scan did NOT pass on $SHORT ($SCAN). CI secret scanning is DOWN. Check: gh run list --repo $REPO" ;;
      "")
        say "ALERT: NO scan run exists for $SHORT. The push landed but the workflow never fired, so nothing scanned it. Re-run: gh workflow run \"$SCAN_WORKFLOW\" --repo $REPO --ref main" ;;
      *)
        say "warn: secret scan still $SCAN on $SHORT after ~2min, not waiting longer" ;;
    esac
  fi
fi
# The run's last line, read by the EXIT trap: nothing may follow it.
_bk_done=1
