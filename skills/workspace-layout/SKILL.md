---
name: workspace-layout
description: >-
  Workspace and home directory layout for a dev_cli setup. Use when navigating
  the workspace, resolving `<workspace>`, finding configuration or skills, or
  working with private configuration and a dev_cli submodule.
license: MIT
---

# Workspace and home layout

## Workspace root

Skills refer to the workspace root as `<workspace>`. It differs per machine:
the selected configuration's `workspaceRoots` maps machine names to paths, and
`DEVCONFIG` selects this machine's entry. Resolve it with `dev repo root` (or
`$DEV` in a configured shell) before running commands; never assume a drive or
username. Tracked repositories are cloned under it by their `path`.

## Private checkout and home state

A private configuration repository may own dev_cli as a submodule without
making the entire home directory a checkout:

```text
<workspace>/rcfiles/          # selected private-root checkout
├── dev_config.json           # private configuration override
├── dev_env/                  # private shell hooks
├── dev_ai/default/           # shared private skills and instructions
├── dev_ai/<profile>/         # additional AI profiles
└── dev_cli/                  # dev_cli submodule

~/                            # actual user state
├── .dev_cli                  # link to the selected dev_cli checkout
├── .dev_temp/                # credentials and caches
├── .agents/skills            # installed public-skill link
└── shell profile redirects   # created or preserved by dev init
```

The two repositories have independent branches, diffs, and commits, so check
their Git status before editing. Commit and publish dev_cli before updating the
parent's submodule pointer.

Register the private checkout as the normal `bootstrap: true` repository. Do
not add dev_cli separately; its submodule relationship owns it. Existing home
repositories and standalone `~/dev_cli` installations remain supported while
they are migrating.

Use `dev config context` to discover the selected paths instead of assuming that
private configuration is in home:

```text
dev config context --field privateRoot
dev config context --field configFile
dev config context --field toolRoot
dev config context --field stateDir
```

## Skills

| Location | Contents |
| --- | --- |
| `<privateRoot>/dev_ai/default/skills/` | Private skills for normal sessions |
| `<privateRoot>/dev_ai/<profile>/skills/` | Private skills for one AI profile |
| `<privateRoot>/dev_ai/<profile>/.github/agents/` | Custom agents loaded by `ai` for that profile |
| `~/.agents/skills/` | Installed link to the primary dev_cli public skills |

Edit public skills in the selected dev_cli checkout and private skills in the
selected private root. Keep names distinct; a public bundled skill hides a
same-named private skill.

## Key paths

| What | Path |
| --- | --- |
| Workspace root | `dev repo root` |
| Private root | `dev config context --field privateRoot` |
| Private configuration | `dev config context --field configFile` |
| Sample configuration | `<toolRoot>/dev_config.json` |
| Private shell hooks | `<privateRoot>/dev_env/` |
| Stable home tool link | `~/.dev_cli` |
| Credentials and caches | `~/.dev_temp/` |
| Scratch files | `<workspace>/temp/` (see `temp-files`) |
