# Changelog

Release tags identify tested snapshots of dev_cli. The default installer continues to track `main`.

## Unreleased

- The 45-minute update folds to-do items the user already received, unchanged, into one line. New and edited items
  still show in full.
- A recorded rollout verdict shows only until the user has received it once through the relay's chat, for at most an
  hour. A live rollout line still opens every update.
- Optional `ai.statusFocus` focuses the statuses on one command's lines while a roster member is on the user's call,
  or while the lead turns it on with `ai status-update focus on`.
- A roster member's `location` is now any plain workspace location name, such as `pc` or `laptop`, beside `cloud`.
  Optional `ai.teamLocation` names this computer's, the default for members who name none. A member elsewhere is
  remote: `proxy-monitor` leaves her group messages unchecked (before, it skipped `occasional` members), and her
  `session` may record her chat's ID. Rosters using `local` or `cloud` work unchanged.
- The heartbeat folds the relay's joined and left lines into the call roster each minute between its full runs, so
  the roster follows a call change within a minute instead of up to five.
- `ai teammate kickoff` fills `{session:<member>}` from that member's roster `session` when she has one, so a remote
  member's chat ID works where this computer's app can't list it.
- The call roster records whom the user removed, from left lines that carry his words or `ai call remove`, until a
  joined line he asked for or `ai call add` brings them back, and the call check reports a joined line that brings one
  back without his asking. It also records the remote members and the pair that conducts (`mirror`), which the relay
  guard reads.
- The call check expects a logged send in the user's chat only when the call's rules show it to him: to him or the
  group, from or to a remote member, or between the conducting pair. It reports, once each, relay text that answers
  no message, and each status update that reached the user over 2 minutes late or whose words match none sent; the
  status sender now logs each send's time and fingerprint for two hours.
- Roster members other than the cloud one need distinct initials, which the call's routing keys on; the routing line
  names each member with her own marker, never the cloud member's.
- The heartbeat's minute fold keeps the relay's posts it reads for the next call check, so a post that leaves the
  relay's chat window within minutes isn't read as never reaching the user. A status log that can't be written no
  longer interrupts the status sender after the status went out.
- `ai call routing on` has the heartbeat send the relay a `routing:` line whenever the removals, remote chats, or
  conducting pair change; `ai call routing off` stops it.

## 2.0.0 - 2026-12-21

### Added

- CI runs the test suite on Windows and Linux and a macOS launcher smoke check.
- Linux CI runs strict type checks for environment resolution and AI command definitions.
- The README Quick start shows how to verify the install, configure a workspace, and run the first read-only commands.
- Optional `publishIdentities` in `dev_config.json` sets a publish identity per repository. `dev repo publish`
  refuses to push a commit whose author or committer doesn't match the configured identity. See [Publish](README.md#publish).

### Changed

- Python code now lives in the `dev_cli` package: `dev_cli.core` holds shared code, and `dev_cli.dev` and
  `dev_cli.ai` put command families in modules or subpackages named for their commands. `dev_cli.dev.cli`
  handles top-level parsing and routing; command handlers live with their commands.
- The root entry shims `dev.py`, `runtime.py`, and `team_watchdog.py` keep their existing paths. The layout
  change requires no updates to existing installs or scheduled tasks.
- Team automation commands now use service names listed by `ai -h`. Existing `ai team` commands keep working
  through December 25, 2026, and print the replacement command.
- Off-hours monitoring keeps watching builds and rollouts that are already running.
- A quiet status cycle sends a short "No changes since" line.
- The display name in team automation formats comes from `ai.user` in `dev_config.json`.
- `dev repo sync` help explains that the command can commit and push. Use `dev repo sync --tooling` to
  update only the tool without committing or pushing.
- Repository history was rewritten. In an existing standalone clone, back up local changes and commits,
  then fetch and reset your local `main` to `origin/main` before running `dev repo sync --tooling` again.

### Deprecated

- The root `parallel_tests.py` compatibility alias is scheduled for removal on or after `2027-01-04`.
  Use `dev test` at the command line or `dev_cli.dev.test` in Python.

### Fixed

- Unreadable configuration and missing workspace roots now report actionable errors.
- When `--project` is omitted, `dev ado`, `dev build`, `dev pipeline`, and `dev pr list` decode the project name
  inferred from the repository remote, so names with spaces no longer cause an erroneous 404.
- Group-call monitoring matches rendered messages without counting quoted replies as new posts.

## Identify or reproduce a revision

Report the installed version, commit SHA, and whether the checkout has local edits:

```bash
dev --version
git -C "$(dev config context --field primaryRoot)" rev-parse HEAD
git -C "$(dev config context --field primaryRoot)" status --short
```

Use `toolRoot` instead of `primaryRoot` to check the worktree actually serving a command. The version alone
does not identify a moving `main` checkout, and the SHA does not capture uncommitted changes.

After a tag is published, clone it into a separate directory. For example, to reproduce `v2.0.0`:

```bash
git clone --branch v2.0.0 https://github.com/jamesnyao/dev_cli.git dev-cli-repro
```

To reproduce an untagged commit instead, clone normally and run `git -C dev-cli-repro switch --detach REVISION`,
replacing `REVISION` with the reported SHA. Run the launcher from that checkout, not the installed copy.

## Cut a release

1. Match the planned `vMAJOR.MINOR.PATCH` tag to `dev --version`. Move the relevant Unreleased notes to a dated
   version section and land them on `main`.
2. Verify that CI passed on the exact `main` commit to be tagged: Windows tests and lint, Linux tests and type
   checking, and the macOS launcher smoke check. A green run on a different commit does not qualify.
3. Create and push an annotated tag at that tested commit. Publish the GitHub release from the existing tag
   with the matching changelog notes. Don't move a published tag; cut a new version for corrections.
