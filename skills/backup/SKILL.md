---
name: backup
description: 'Run or check the durable-asset backup; it mirrors your skills, agents, hooks, CLAUDE.md, and settings to a PRIVATE GitHub repo, refusing to commit anything credential-shaped or anything its scans cannot read. Use when the user says "back up", "backup now", "is my backup current", or after building any new durable asset.'
---

# Backup: the durable-asset mirror

Mirrors the assets that are expensive to rebuild (skills, agents, hooks, operator manual,
settings) into a **private** GitHub repo. The point is recoverability, not publication:
this repo stays private and PII never enters it.

## Run it

Start every run in the background, and say roughly how long it takes before starting it.
A large mirror can outlast an agent's foreground time limit, and a run killed part way
backs up nothing and leaves no result line. The portable, detached form:

```sh
nohup sh backup/backup.sh > backup-now.out 2>&1 &
```

An agent harness with its own background mode can run the plain `sh backup/backup.sh`
there instead. Either way, when it ends, report the script's own last log line
(`tail -3 ~/.claude-backup/backup.log`), not its exit code alone: a clean exit proves the
script finished, and only the log line says what it did.

The script is idempotent: it commits and pushes only when something actually changed, so
it's safe to run on every session or on a daily schedule. Only one run works at a time; a
second run waits for the first, then backs up from the start.

## What it does

1. rsyncs the included sources into a local staging mirror. Archives, PDFs and Office
   files stay local (see "containers" below).
2. Runs five guards over staging, each of which aborts the run (exit 2, no commit) and
   names what it refused:
   - **Unreadable file kinds**: a socket, pipe or device file stops the run, because it
     makes a content scan fail or wait forever.
   - **Secrets by name**, in any letter case: `.env` and every spelling of it (`.env.local`,
     `prod.env`, `.envrc`), `.dev.vars`, `.netrc`, `.npmrc`, `.pgpass`, `.git-credentials`,
     `.pypirc`, SSH keys, `*.pem`, `*.key`, `*.p12`, `*.pfx`, key stores, password
     databases, `client_secret*`, `credentials*.json`, `*token*.json`. Placeholder
     templates (`.env.example`, `.sample`, `.template`) stay exempt.
   - **Files no scan can read**: an allow-list of types, read from each file's content.
     Plain ASCII or UTF-8 text, known images, fonts and audio pass; anything else (a zip
     under any name, UTF-16 text, an opaque blob) stops the run.
   - **Secrets by content**: a pattern list of common token formats, decided from what
     grep printed rather than its exit code, so one unreadable file cannot switch it off.
   - **gitleaks before the push**, when it is installed, with your `.gitleaks.toml` if
     the mirror carries one.
3. Commits and pushes only the diff.
4. Optionally confirms the CI secret scan ran and passed on what it just pushed (set
   `SCAN_WORKFLOW`; see `.github/workflows/gitleaks.yml`).

## When a guard fires

| Log line | Do |
|---|---|
| `credential-shaped file(s)` | Remove the file from the SOURCE, or exclude it at its source. Never rename it to get past the rule. |
| `token-like string` or `gitleaks found possible secrets` | Read the match, then fix the SOURCE. A false positive goes in `.gitleaks.toml` deliberately and visibly, never by skipping the scan. |
| `not plain text, an image, a font or audio` | That file stays local: exclude it at its source, or convert it to plain text at the source. Widen the type list only for a type the scans can actually read. |
| `socket, pipe or device file(s)` | Exclude that path at its source. Nothing reads such a file. |
| `could not read every staged file` | Fix the file's permissions at the source and re-run. The check is never skipped. |
| exit 75, `still holds the lock` | Another run was going the whole time and this one backed up nothing. Check the pid it names; a backup running that long is stuck. |
| exit 70, `stopped before its last line` | The run died part way (most likely an unset variable). Its error output names the line; nothing after it ran. |

## Guardrails

- The backup repo is **private**. If you want a *public* toolkit, that's a separate,
  allowlisted export; never point this script at a public repo.
- PII (job-search, finance, personal notes) is excluded permanently. Keep it that way.
- If the tripwire ever fires, the fix is removing the credential from the source, not
  negotiating with the tripwire.
- **The script is the authority on which paths get mirrored; this page is the why.**
  Never answer "is X backed up?" from a list written in a doc. A doc that names a file the
  script does not copy is the expensive kind of wrong, because it reads as coverage. Read
  the script.
- **When a file splits, the include list follows it in the same change.** The list names
  files, so rolling a growing file into an archive or a log quietly drops that content
  from the mirror while the backup keeps reporting success. Treat any cleanup that moves
  content between files as a backup change too.
- **Add whole trees by explicit allow-list, never as "everything minus exclusions"**, so
  a new folder cannot start leaving the machine on its own. Have the run name any folder
  that sits in neither the allow-list nor a documented skip-list, so the list cannot go
  stale quietly.
- **Prove the secrets tripwire against a new tree BEFORE adding it.** Every platform
  brings its own secrets filename (`.env`, then `.env.local`, then a Workers `.dev.vars`,
  then whatever comes next). Plant canaries in each format the tree uses, watch the run
  refuse them, and grow the name list from what the proof finds. The proof runs before
  the scope change, never after.
- **A filter is only as wide as what it can read.** A guard keyed on file names protects
  only the names someone thought of: a `.skill` package is a zip, a copied `.git` folder
  holds compressed objects with no extension at all, and UTF-16 text is invisible to grep.
  Check by content, and keep containers local.
- **Read every guard for the case where it cannot see the file.** A scan that skips what
  it cannot read reports the skip as clean. Decide from what a scan printed, and stop the
  run on any read error.
- **A file held back by a content filter is the guard working.** If you carve out an
  exception to a PII exclusion, filter it by content rather than trusting the folder, log
  every file held back by name rather than dropping it silently, and use
  `rsync --delete-excluded` so a file that LATER gains a sensitive mention is retracted
  from the mirror instead of left stale. When the log names a file you expected to see
  mirrored, read the match. Never reword the file so it slips past the filter.
- **Loosen a filter by measurement, never by date.** When a filter holds back legitimate
  work, first measure which term holds which files, then drop generic vocabulary and keep
  the identifiers. Never exempt files by age: the only date a filter can read is the
  file's modification time, so an old file with real PII would start mirroring the moment
  someone re-saved it.
- **Prove the guards still bite.** Plant a canary for each guard in a throwaway copy and
  watch the run refuse it, after any change to the script and on a schedule. A guard
  nobody has watched fail is a guess.

## Publish a fix now

When a source has just been fixed, the sequence is: (1) fix the source, never the mirror,
because republishing over a bad source only ships the bug faster; (2) run the backup;
(3) verify with a restore drill, not with the script's exit code. A clean exit proves the
push happened; only the drill proves what landed restores.

## Check status

"Is my backup current?" Run the script; if it prints "no changes, nothing to back up",
the mirror already matches your working assets. Answer in layers if you have more than
one: this offsite mirror, and any local copy (a Time Machine drive, for example) are
different backups with different gaps, and "backed up" should say which.
