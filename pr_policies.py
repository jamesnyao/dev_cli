"""Azure DevOps PR policy evaluation rules shared by `dev pr policy` and `ai stats downtime`."""

# 1ES Proof of Presence: a blocking policy only the PR's author can satisfy, by a fresh MFA on the PR's Overview.
PRESENCE = 'Proof Of Presence'


def is_presence(record):
    """Whether an evaluation is an enabled, blocking Proof of Presence policy."""
    config = record.get('configuration') or {}
    return ((config.get('type') or {}).get('displayName') == PRESENCE and config.get('isBlocking') is True
            and config.get('isEnabled') is not False and not config.get('isDeleted'))


def presence_needed(records, head):
    """Why a PR still needs its author's Proof of Presence, or None when its blocking policy passed for the commit
    `head`, or applies to it not at all. ADO judges it per push and records the commit it judged
    (`evaluatedSourceCommit`), so a pass for an older push, or one naming no commit, isn't proof for `head`."""
    for record in records:
        if not is_presence(record) or record.get('status') == 'notApplicable':
            continue
        if record.get('status') != 'approved':
            return f"policy {record.get('status') or 'unknown'}"
        judged = str((record.get('context') or {}).get('evaluatedSourceCommit') or '').lower()
        if not head or judged != head.lower():
            return f"it passed for {judged[:10] or 'an unknown commit'}, not head {(head or 'unknown')[:10]}"
    return None


def expired(record):
    """Whether ADO no longer accepts a build evaluation's pass: it marked it expired, or the policy expires immediately
    when the target updates (validDuration 0 without queueOnSourceUpdateOnly) and a newer target merge exists. A pass
    that is only not current, under "never" or a timed expiry that hasn't elapsed, still counts."""
    context = record.get('context') or {}
    settings = (record.get('configuration') or {}).get('settings') or {}
    immediate = settings.get('queueOnSourceUpdateOnly') is False and not settings.get('validDuration')
    return context.get('isExpired') is True or (immediate and context.get('buildIsNotCurrent') is True)


def needs_run(record):
    """A build evaluation needs a run when it failed, expired, or never started; a pass ADO still accepts doesn't."""
    context = record.get('context') or {}
    if record.get('status') in ('rejected', 'broken') or expired(record):
        return True
    return record.get('status') == 'queued' and not context.get('buildId')
