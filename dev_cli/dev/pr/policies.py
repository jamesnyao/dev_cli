"""Azure DevOps PR policy evaluation rules shared by `dev pr policy` and `ai stats downtime`."""
import fnmatch
import urllib.request

from dev_cli.core import ado_client
from dev_cli.core import dev_config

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


def fetch_pr_policy_evaluations(org, project_id, pr_id):
    """Read all applicable policy evaluations, following pagination."""
    # Fetching beyond a short evaluation page can return the last evaluation again.
    return ado_client.ado_list_pages(f'https://dev.azure.com/{urllib.parse.quote(org, safe="")}/'
                                     f'{urllib.parse.quote(project_id, safe="")}/_apis/policy/evaluations', {
                               'artifactId': f'vstfs:///CodeReview/CodeReviewId/{project_id}/{pr_id}',
                               'api-version': f'{ado_client.ADO_API_VERSION}-preview.1',
                           }, 'evaluationId', short_page_is_last=True)


def pr_policy_exclusions():
    pr_config = dev_config.load_config().get('pr', {})
    if not isinstance(pr_config, dict):
        raise ValueError("pr configuration must be an object")
    exclude = pr_config.get('policyExclude', [])
    if (not isinstance(exclude, list)
            or not all(isinstance(item, str) and item.strip() for item in exclude)):
        raise ValueError("pr.policyExclude must be a list of nonempty name patterns")
    return exclude


def pr_policy_names(record):
    """An evaluation's policy names in the order exclusions match them: display name (or genre/status name), status
    name, and policy type name; empty when absent."""
    config = record.get('configuration')
    if not isinstance(config, dict):
        raise ValueError('Missing or invalid PR policy configuration')
    settings = config.get('settings') or {}
    kind = config.get('type') or {}
    if not isinstance(settings, dict) or not isinstance(kind, dict):
        raise ValueError('Invalid PR policy settings or type')
    genre, status_name = settings.get('statusGenre') or '', settings.get('statusName') or ''
    display, type_name = settings.get('displayName') or '', kind.get('displayName') or ''
    if not all(isinstance(value, str) for value in (genre, status_name, display, type_name)):
        raise ValueError('Invalid PR policy name')
    return [display or '/'.join(filter(None, (genre, status_name))), status_name, type_name]


def pr_policy_included(record, exclude):
    """Apply the same enabled-policy and name filters in PR status reports."""
    config = record.get('configuration')
    if not isinstance(config, dict):
        raise ValueError('Missing or invalid PR policy configuration')
    if config.get('isEnabled') is False or config.get('isDeleted'):
        return False
    return not any(fnmatch.fnmatchcase(value.casefold(), pattern.casefold())
                   for value in pr_policy_names(record) if value for pattern in exclude)
