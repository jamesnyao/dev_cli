---
name: dev-cli
description: Use dev_cli for shell setup, Python and AI configuration, Git repository management, or PR workflows.
license: MIT
---

# dev_cli

Use the installed `dev` command for shell setup, repository management, and
Azure DevOps PR workflows. Start with `dev -h` or `dev <command> -h` to confirm
the available commands and flags. Do not assume the user's workspace, identity,
hosting provider, or private configuration.

## Configuration and onboarding

`dev init` is the shared tool-onboarding entry point. Use it to bootstrap a
working environment across machines, not just repair a one-off missing tool.

As workflows need additional shared tools, confirm each addition with the user
and onboard it through `dev init` rather than work arounds or relying on manual installation.
Reuse working installations, verify real functionality, and report setup failures.
Use the platform's package manager and preserve existing configuration and custom
hooks. New tool installs belong in initialization, not shell startup; keep
project-specific dependencies in their owning environments.

For Bash, `dev init` provisions ble.sh on Linux/macOS and on Windows when
`defaultShell` is `"bash"`. Bash 4+ terminal sessions get gray, history-only
autosuggestions: Right Arrow/End accepts all, Alt+F accepts a word. An installed
fzf also gets completion and Ctrl+R history bindings. Scripts, redirected and
dumb terminals, older Bash, and missing ble.sh keep their existing editor.
ble.sh is never downloaded during shell startup. User `~/.blerc` or XDG blesh settings
override the defaults. Existing zsh setups and non-Windows defaults are unchanged.

Edit the user's override, normally `~/dev_config.json`; never change the
repository's bundled defaults to store personal settings. `DEV_CONFIG_OVERRIDE`
can select another override. Use `dev config get <dotted.key>` to inspect merged
settings without printing credentials or the entire configuration.

For native Git worktrees, the installed launchers select only registered,
related tool/private checkouts from cwd. Explicit linked launchers keep their
checkout. Private profiles and hooks follow the selected private worktree;
credentials, caches, installed skill links, and user-level CLI state stay in home.
Use `dev config context` or `dev config context --field configFile` for derived
paths; do not infer them from the linked tool's parent. An explicit
`DEV_CONFIG_OVERRIDE` wins without relocating user state or private assets.

- `pythonVersion` selects an exact managed Python version.
  Run `dev python update` after changing it; `dev python path` prints its directory.
- `workspaceRoots` maps machine names to workspace paths. `DEVCONFIG` selects
  the machine; `dev repo root` reports the resulting workspace.
- `environments` defines named shell setups: `path` (directories prepended to
  the base PATH), `env` (variables to set; `null` unsets), optional `cwd`, and
  `description`. `$DEV` expands to the workspace root. `dev set` lists them and
  `dev set <name>` applies one to the current shell through the profile's `dev`
  function; a bare subprocess cannot change the caller's shell.
- `dev init` prompts for `ai.provider`, suggesting `"ghcopilot"` by default
  or the saved choice on later runs. Choose `"none"` to skip AI setup.
  `"claude"` has a separate, not-yet-implemented handler that reports an error
  without installing Copilot. Noninteractive runs use the configured default.
  `ai.skills` (default `true`) links `~/.agents/skills` to the bundled `skills/`
  directory so every bundled skill loads and tracks the checkout; `false` skips it.
  Keep private skill names distinct from bundled ones: a bundled skill hides a
  same-named skill in an AI profile (dev init warns), while one in
  `~/.copilot/skills` wins over the bundled skill.
- Each `<privateRoot>/dev_ai/<name>` folder is an AI profile holding tracked configuration:
  `skills/`, `.github/instructions/*.instructions.md` (with `applyTo: '**'`;
  `AGENTS.md` there is not read), `.github/agents/*.agent.md` custom agents
  (loaded by `ai` through `--add-dir`; an edited agent applies only to new
  sessions, since running, resumed, and forked sessions keep the version they
  started with; and keep same-named copies out of `~/.copilot/agents`), and an
  optional `plugins.json` of local folders or `{"repo", "path"}` Git sources
  passed as `--plugin-dir`.
  `<privateRoot>/dev_ai/default` is the shared place for private skills and instructions:
  the shell profiles export it for every Copilot session, and `ai` uses it.
  `ai --add-env <name> [--add-flag -x]` registers `--<name>` (and `-x`) and
  creates the folder; `ai --profile <name>` or a registered flag launches it
  with only that profile's skills and instructions. Copilot state stays in
  `~/.copilot`. Optional `ai.profiles.<name>` also sets `command`,
  `addWorkspace`, `defaultModel`, `agent`, and `env`. `agent` selects a native custom
  agent unless the launch explicitly supplies `--agent`; set it on the `default`
  profile to select the agent used by ordinary `ai` launches. An agent whose
  front matter sets `model:` keeps that model: `ai` then skips `defaultModel`
  and `continueModel`, while an explicit tier or `--model` still wins.
  Resuming (`-c`, `--continue`, `-r`, or `--resume`) without
  `--agent` passes neither the profile's agent nor a default tier, so Copilot
  restores the session's own agent and model.
  Authentication remains user-controlled: run `copilot`, then `/login` if needed.
- `ai app list|send|log` messages GitHub Copilot app sessions and chats by name
  or ID through the app's `github` command; `log` reads the reply. Chat titles
  can change on their own, so prefer pinned names or IDs.
- Custom settings belong in `<privateRoot>/dev_env/env_windows.ps1` on Windows,
  `<privateRoot>/dev_env/env_mac.sh` on macOS, or
  `<privateRoot>/dev_env/env_linux.sh` on Linux, including
  WSL. The platform-specific hook runs last and can override Python and PATH.

Shared CLI guidance belongs in this bundled skill, not duplicated private
overrides. Keep private configuration, custom hooks, and personal/company skill
libraries separate; never copy their contents into the reusable dev_cli repository.
Do not read or disclose credential files under `.dev_temp/`, or replace an
existing `~/.agents/skills` directory or a personal skill.

Global flags: `--version` (`-V`) and `--no-color`. Colors also honor
`NO_COLOR`/`FORCE_COLOR` and turn off when output is not a terminal.

## Repository management and updates

```bash
dev repo list             # tracked repositories
dev repo status           # which exist on this machine
dev repo root             # workspace root for this machine
dev repo add <path>       # track an existing Git repository
dev repo remove <name>    # stop tracking
dev repo sync [-f]        # self-update, then clone/update every repository
dev repo old [--delete]   # list or prune stale branches
```

Repository entries in `repos[]` use `path` (clone location under the workspace
root), `remoteUrl`, `skipOn` (machine names; filled in when a clone is declined),
`syncCommand` (run from the parent directory after a branch switch),
`pathLinksTo` (the workspace path is a link to this location), `defaultBranch`
(sync this branch instead of `origin/HEAD` when it exists on origin), and
`bootstrap`. Only Git repositories can be tracked. Dictionary keys in the
override merge shallowly with the sample; arrays replace it wholesale.

**`dev repo sync` can commit and push.** It is not a read-only status check.
Get explicit authorization before running it; do not run it merely to validate
configuration changes. Use local fixture tests for validation instead.

At most one repository may set `bootstrap: true`. Sync updates that repository
and its submodules first, restarts using the updated tool, then processes the
other repositories. This is the bootstrap/self-update path, not a separate
`dev selfupdate` command. Omit `bootstrap` to disable it.

For a standalone installation, the bootstrap entry can identify the tool clone.
For a submodule installation, it can identify the parent repository. Commit and
publish submodule changes separately before an authorized parent sync. Preserve
dirty work and stop on unresolved divergence; never reset or discard user edits.

Repository updates are non-destructive:

- A clean default branch is reset to `origin/<default>`. On a feature branch only
  the local default ref is fast-forwarded; a diverged default is left with a warning.
- Sync offers to switch stale feature branches back to the default (`[Y/n]`) and
  to clone missing repositories (`[y/N]`). `-f` answers yes to both, so it clones
  every missing repository; entries in `skipOn` stay skipped.
- Before a branch switch, sync clears `skip-worktree`/`assume-unchanged` bits and
  stashes uncommitted work as `dev-sync <branch> <timestamp>`.
- Uncommitted changes on a default branch whose files are older than 14 days are
  stashed the same way and the branch is reset. Line-ending normalization
  artifacts are ignored and never counted as edits.
- Recover any stash with `git stash list` and `git stash pop`. Failed updates or
  clones make the exit status nonzero; intentional skips do not.

## Local diff reviews

Use `dev diff --review-file <manifest.json>` to open 1-8 ordered
`[before, working_file]` pairs from the manifest's `diffs` array.
An optional `title` labels the repository/branch. Paths resolve relative to the
manifest; absolute paths also work. Keep the manifest and before snapshots in
scratch storage outside the checkout.

The command creates a fresh folderless VS Code workspace and opens only diff tabs.
Left editors are read-only; right editors are the actual writable working files.
Reopening uses fresh editor state, not another window's restored tabs.
It never opens commit-message tabs, modifies input files or global editor settings,
or commits/pushes. Keep generated workspace files until the review window is no longer needed.
Launch/manifest errors fail explicitly; inspect the result before requesting approval.

## Markdown lint

Use `dev md lint <files, directories, or globs>` for Markdown checks. It runs
markdownlint offline with `markdown.lintConfig` (or `--config`). Exit 2 means
nothing was linted (no matching path, missing config, no offline linter, or a
markdownlint failure such as a malformed config); it
is never a pass. `dev init` caches the linter when npm is available.

## Work lists

`dev work check` is a read-only check of the plain-text work lists named in
`workLists` (formats `work` or `ledger`) and the `wip/wip-<id>.md` docs beside
each `work` list; a `ledger` has no WIPs. Run it
after editing a list or WIP and fix each `<file>:<line>: <RULE>` finding; add
`--orphans` to list WIPs that no entry references. The README lists the rules.

`dev work sync` regenerates active rows from WIP headers and dated Done rows
from promoted Closeout records. It preserves entries it cannot project, except
the row of an effort another WIP's `- Merged:` header names once its own WIP is
gone. `dev work drop <id or title> --reason <why>` removes a Backlog row that
has no WIP and logs it in `work/dropped.txt`.
`dev work check --live` verifies merge age for shipped WIPs and, with `workBoard`
set, joins rows and WIPs with ADO read-only: row item states and iterations, the
Deliverable cohort under `workBoardArea`, and each active PR's WIP listing and
native work-item link (independently). Failed reads are UNKNOWN, never a pass.
The default check is offline.

`dev work review --since YYYY-MM-DD` writes a draft from dated Done records
and connect snapshots. It groups by the owner's `ai.team` area or the WIP's
explicit Area and keeps unverified history separate.

## Pipelines

`dev build show <build-id> [--json]` reads build status, result, and failed
timeline records. `dev build log <build-id>` prints logs; narrow it with a
unique `--step "Step name"` or known `--log-id ID`. `dev build progress
<build-id>[:<ref-id>] ... [--until STEP]` leads each running job's line with
how much longer until that step (default: the run) ends, timed by the median
of recent same-flavor runs, then the current step and latest ninja `[n/m]`.
All accept `--project ORG/PROJECT`; incomplete reads return nonzero.

`dev pipeline show <id>` prints a pipeline's repository, variables, and raw
`parameters:` block. `dev pipeline run <id> -b <branch> --param N=V` validates
the request with a preview, then queues it, re-reads the build, and cancels it
if anything differs; `--preview` only validates. `dev pipeline cancel <build>`
cancels a build. Queue only with authorization (`pipeline-queue`).

## PR workflows and validation

The `dev pr` commands target Azure DevOps. Inspect `dev pr -h` and the relevant
subcommand help. Confirm the repository and branch for commands on one PR. Read
diffs before describing changes; do not publish, push, post comments, or create
a PR without the user's authorization.

`dev pr list --project ORG/PROJECT --json` reads the authenticated user's active
PRs across the project, including drafts and policy counts. Incomplete reads
return nonzero. A null policy summary or empty counts do not establish readiness.

Commands on one PR accept `--id <PR_ID>` or infer the PR from the current repository and
branch. `dev pr create` opens a draft unless `--draft false` is passed, and
`dev pr comments --reply <threadId> --resolve "<msg>"` replies and resolves in
one call. `dev pr comments --post "<msg>"` opens a new thread (add `--resolve` to
resolve it). Comment text without `--post` or `--reply` is an error, so a stray
argument never posts.

`dev pr link --ids <ID> ...` prints `[PR <id> <title>](<url>)` for each PR, resolved from ADO; use it
instead of typing PR URLs.

`dev pr review-doc --id <ID> --input review.json` writes a formatted local
review (header, Summary, Why it's needed, Risk, Proposed comments) to
`pr.reviewDir/<id>.md` and posts nothing; see the README for the JSON fields.
It refuses a missing section and lints its output.

`dev pr create` and `dev pr desc` send same-project PR links as `!<id>`
mentions; deep links such as `?_a=files&path=...` are kept as written. They
refuse a description that breaks an exact rule (dashes, bold, emojis, work-item
IDs, local validation, a repeated or own-policy `Test run:`), and
`dev pr desc --check` reports the same without writing.

For native ADO stacks, use the bundled `stacked-prs` skill.
`dev pr create --base-pr <PR_ID>` sets the native parent at creation and keeps the
base PR's ultimate target. `dev pr stack --id <PR_ID> --json` reads the native
membership. Parent-branch targets alone are not native stacks, and existing PRs
are never silently relinked or replaced.

`dev pr comments --hash` prints only sorted `threadId/commentId sha256` rows for
unresolved, non-deleted comments. Hashes cover canonical comment JSON plus thread
metadata; compare the full map for new, edited, removed, or reopened feedback.
Read changed bodies with `--active`; resolved comments need no inspection.
Recheck hashes after reading before saving the reviewed map. Every scan is fresh;
never replace a saved map on failure or treat unchanged feedback as resolved.
Hash mode is read-only and cannot be combined with posting options.

`dev pr comments --json` (with optional `--active`) prints the listed review
threads as JSON: thread `id`, `status`, `resolved`, `file`, `line`, and
`comments` (`id`, `parentId`, `author`, `published`, `type`, `content`, and the
same `hash` as `--hash`). Use it instead of hand-written thread REST calls.

`dev pr comments --history --last 10` shows recent successful read snapshots:
UTC timestamp, PR source commit, hashes, and the automatically inherited
`COPILOT_AGENT_SESSION_ID` (empty outside an agent). The default is 10, newest first;
local history is bounded to 1,000 entries per PR. Normal, `--active`, and `--hash`
reads record snapshots, but posting, failed reads, and history lookups do not.
No bodies, session flags, or WIP flags are stored/required. Recover observations
from history on resume, but still read unfamiliar live feedback.

`dev pr policy` prints only deduplicated run links for pending/failed PR policy
evaluations with build IDs. It does not fetch build details or queue anything
unless `--queue` is given.
Successful and unrun checks have no output; an empty list is not a completion gate.
`dev pr policy --json` lists every included evaluation with its status, blocking
flag, run link, build definition and build IDs, and `blocksCompletion`: whether
it stops ADO completing the PR (a blocking policy that isn't approved, or whose
pass expired). For a build policy it also gives `expired` (ADO no longer
accepts the pass: marked expired, or the policy expires immediately when the
target updates), `notCurrent` (a newer target merge exists, but ADO still
accepts the pass), and `needsRun` (failed, expired, or never started, which
`--queue` would run). An approved pass that is only `notCurrent` is still good;
an expired pass can still read `approved`, so check `expired` or
`blocksCompletion`, not the status alone. `dev pr show [--json]` prints a PR's live state: draft,
refs and revisions, merge status, tags, work items, reviewer votes, and its history: when it was
published, auto-complete set or cancelled, its status or reviewers changed, as ADO records them. ADO
names the account, so a change made through a shared account reads as that account's.
`dev pr ready --id <PR>` is the final look in one command, read-only on ADO (it fetches the PR's source and target
branches into the local clone when a coverage row is at an older head): the PR's state, merge and
active threads; every required check on its current merge (its blocking policies as `--json` judges
them, a reviewer vote included and named right after a merge that hasn't succeeded; its latest statuses
on the newest iteration; and each
external service's check by its newest run on `refs/pull/<id>/merge`, current at the merge commit or
accepted while every status passes; none read is not ready); the Review coverage rows from the WIP
covering it, flagging any not at the head unless the head only merged the target since (the
`--conflict-fix` test), with each review that `pr.readyReviews` names required; and one verdict, exit
0 only when it is ready.
`pr.policyExclude` in the private configuration supplies case-insensitive
name patterns; the public default excludes nothing.

Draft checks may need explicit queueing. With the user's authorization, run
`dev pr policy --queue [DEFINITION_ID or name glob ...]`: it queues blocking build
policies that need a run (optional ones only when selected), skips running ones, and
holds `pr.policyQueueHold` entries unless
named exactly, and holds `pr.policyQueueLimit` definitions while their active runs
across all PRs are at the limit, even when named. Then verify each printed run and its PR merge revision. Do not
substitute an unrelated branch build, activate the PR, or modify policies.

To wait for checks, run `dev pr policy --wait [--timeout MINUTES]` (default 120)
instead of a polling loop. It blocks until no blocking build policy is queued or
running, prints the `--json` list, and exits 0 when every blocking build policy
passed and ADO still accepts it, 1 when one failed or still needs a run, and 2 on timeout.
Reviewer and other non-build policies are listed but not awaited.

`dev pr tag --json` lists tag names. `--add <NAME>` and `--remove <NAME>` change
only those names and verify the result. `--expect <NAME>` fails if that tag is
missing, but is not an atomic lock. Re-read tags before each dependent mutation;
an API error must stop work rather than bypass a tag-based stop signal.

`dev ado git <args>` runs Git with a short-lived Azure CLI bearer token, and
`dev ado token` prints a cached one; neither needs a PAT. `dev ado set-pat`,
`show-pat`, and `clear-pat` manage a PAT for REST calls. Tokens and PATs live in
the ignored `~/.dev_temp/`; never print or commit them.

`dev ado file REPO PATH --ref REF --project ORG/PROJECT` reads repository
text without a checkout. `REF` can be a branch, `refs/tags/<tag>`, or a full
commit SHA; omitting it uses the remote default branch. Use `--json` to get
item metadata instead of content.

`dev ado wi show ID...` and `dev ado wi query "<flat WIQL>"` read work items
(type, state, title, assignee, iteration, linked PR IDs, URL; `--json` for
scripts) instead of hand-written `_apis/wit` calls. A missing or unreadable ID
returns nonzero; it never means the item does not exist. `dev ado wi update ID`
writes Description or Repro Steps from a Markdown file (`--description-file`,
`--repro-file`), `--state`, `--reason`, `--resolved-reason` (such as Fixed),
or a Markdown `--comment`, then reads the item back. Markdown switches a field
to ADO's Markdown format for good, so a field holding HTML needs `--yes`.

Git flags before the Git subcommand do not need an extra `--`; an explicit
separator remains supported. A leading `-h` or `--help` shows the wrapper's help.

After modifying dev_cli, run `dev test` from that checkout. It runs the unit test
classes in parallel processes and then pylint, reporting failed classes and
aggregate counts. Use `dev test --serial` for single-process unittest discovery
when debugging. Validate Windows and Linux (including WSL) independently when
changing shared launchers or shell integration; on Windows, `dev test --wsl` adds
a WSL run of the unit suite on a copy of the working tree. Never use real repository
synchronization, AI installation, or authentication as an automated test fixture.

## Team commands

`dev team` detects Codex from `CODEX_THREAD_ID` and GitHub Copilot from
`COPILOT_AGENT_SESSION_ID`. If both are set, select the app explicitly.
Use `dev team --app ghcopilot` for the team's `ai` commands. Outside
a session shared commands default to Copilot. Select Codex explicitly in scripts.

```text
dev team --app codex specs --json
dev team --app codex check
dev team --app codex stats --since 2h
dev team --app codex presence writer --via editor
dev team --app codex greet --msg-path "local note.txt" --dry-run
dev team --app codex queue writer --msg-path "local note.txt"
dev team --app codex queue writer --message "Check the example"
```

Use a private UTF-8 file (up to 64 KiB) for multiline messages. Paths resolve
from the current directory. Queue accepts exactly one of `--message` and
`--msg-path`. For greetings the file overrides the configured message once
and keeps exclusions. The CLI reads the file once and sends the text through
the local Codex command line. Keep credentials out of messages.

Keep the private roster in `~/dev_env/team.json` or point `DEV_TEAM_FILE` to
an absolute path outside source control. Each entry in `members` has a unique
`role`, display `name` and unique UUID `thread_id`. Keep profiles and policies
in the private project. Both `roster` and `specs` show existing bindings by
role and name only. Optional `teamGreeting` takes `message` and an `except`
list of lowercase roles. Only use `greet` with permission to queue that message.
It skips the caller, excluded roles and any session without confirmed idle
status. A queue receipt does not establish that work started. Reconcile any
partial or uncertain result before retrying.

Codex uses the running app-server proxy. Plain `check` and `watchdog status`
inspect session health. `presence` shows thread state, never human availability.
`stats` merges recorded turn intervals for the last day by default, using
metadata only. Idle is time outside recorded turns. Unavailable or incomplete
history reports unknown. None of these commands start a session or a timer.

Run `ack`, `status`, project-specific `check` options and other `watchdog`
actions only from a trusted project root. They execute its `scripts/team.py`
with the original arguments and return its exit code. That adapter owns
authorization, profile verification, scheduling and any side effects.
