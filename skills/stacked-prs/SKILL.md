---
name: stacked-prs
description: Create, inspect, and maintain native Azure DevOps stacked pull requests with dev CLI, including base-PR creation and safe stack verification.
---

# Native Azure DevOps stacked PRs

Use this workflow for Azure Repos. It does not configure GitHub stacks.
Start with `dev pr create -h` and `dev pr stack -h` to confirm command availability.
Follow the current repository's publication, review, branch and deployment permissions.

## Native model

- Each layer has its own source branch and PR.
- Git branches contain their lower layers, but every native PR targets the stack's
  ultimate base branch, not the preceding layer's source branch.
- The child PR records its predecessor in `basePullRequestId`.
- Native membership comes from the server stack API. Description links and
  parent-branch targets do not establish it.
- Keep completed lower entries in an existing stack; they are part of its history.

## Inspect before changing

Resolve the exact organization, project, repository, source branch and owning
worktree. Inspect saved changes and do not switch or rebase another session's work.
Record each affected branch's published tip before preparing a rewrite.

```text
dev pr stack --id 12345
dev pr stack --id 12345 --json
```

The JSON response preserves `stackId` and ordered `entries`, including parent IDs,
source/target refs, status and draft flags. An empty `entries` list means this PR
is currently standalone. An API failure is an error, not an empty stack.

## Create layers bottom to top

1. Validate and publish the bottom layer through the repository's normal workflow.
   Create its ordinary PR with `dev pr create`, or select an existing parent PR.
2. Fetch the parent's published source and branch the next layer from that exact
   tip. Implement only that layer, then validate, review and publish as required.
3. Create its native PR using the existing parent's ID:

   ```text
   dev pr create --base-pr 12345 --title "Add the next layer"
   ```

   `--repo`, `--branch` and `--description-file` work as with ordinary creation.
   The command retains the parent's ultimate target and defaults to draft.
   Use `--draft false` only when explicitly intended.

4. Read `dev pr stack --id <new-pr-id> --json`. Require the expected ordered
   membership, parent ID, target branch and draft state before proceeding.
5. Repeat from the confirmed top. Do not fork another child from an earlier layer
   and call the result a linear stack.

## Maintain an existing stack

Preserve the stack ID and ordered membership, including completed members.
Refresh only the affected layer's commits onto its verified parent, bottom to top.
Preserve user edits, application behavior, PR state and unrelated work.
Any required history rewrite uses the original published tip as an explicit lease
and still needs the applicable publication approval.

Re-read the native stack and refs immediately before a metadata change or push,
then verify the exact resulting parent/source/target chain afterward.
Updating a stack does not authorize merge, auto-complete, policy changes or deployment.

## Existing PRs and failures

`--base-pr` applies at creation. An existing PR is reused only when its native base
and target already match. Otherwise the command fails without changing it.
Do not assume that PATCHing a base ID or changing only the target creates a native link.

If replacement PRs are necessary, abandon a superseded draft only as your
workflow allows, and obtain explicit approval before abandoning a published PR.
Preserve source commits, descriptions, reviewers, tags and native work-item
links: move the links to the replacement and comment on the abandoned PR naming
it. Keep historical replacement links and verify the new native stack.
Never silently replace an active review or discard old discussion.

If creation succeeds but verification fails, the CLI reports the created PR URL
and returns nonzero. Inspect that PR and current native membership before retrying;
do not create duplicates or automatically abandon it.
