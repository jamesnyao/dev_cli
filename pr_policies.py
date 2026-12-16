"""Azure DevOps PR policy evaluation rules shared by `dev pr policy` and `ai team downtime`."""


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
