"""Rolls: a PR that moves a pinned repository's `ref:` in configured pipeline YAML files lists every PR it brings in.

`pr.rolls` in dev_config.json lists the rolls a repository carries, each as
`{"repository": "<repo>", "files": ["<path>", ...], "pins": "<project>/<repo>"}`: a PR in `repository` that changes the
`ref:` of the resource named `pins` in any of `files` is a roll. Its description carries one fenced code block listing
every PR between the old and the new ref, one per line with its ID and title; `dev pr roll` prints that block.
"""

import re

MERGED = re.compile(r'^Merged PR (\d+): (.+)$')
MERGE_COMMIT = re.compile(r'^Merge pull request (\d+) from ')
FENCE = re.compile(r'```[^\n]*\n(.*?)```', re.S)


def pinned_ref(text, name):
    """The 40-hex `ref:` of the YAML resource whose `name:` is `name`, or None."""
    match = re.search(rf'^\s*name:\s*{re.escape(name)}\s*$((?:\n(?!\s*-\s)[^\n]*)*)', text or '', re.M)
    ref = re.search(r'^\s*ref:\s*([0-9a-f]{40})\s*$', match[1], re.M) if match else None
    return ref[1] if ref else None


def configured(options, repo):
    """The roll entries for repository `repo` from `pr.rolls`; ValueError when malformed."""
    if options is None:
        return []
    if not isinstance(options, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get('repository'), str)
            and isinstance(entry.get('pins'), str) and '/' in entry['pins']
            and isinstance(entry.get('files'), list) and entry['files']
            and all(isinstance(path, str) and path for path in entry['files']) for entry in options):
        raise ValueError('pr.rolls must be a list of {"repository", "files": [paths], "pins": "<project>/<repo>"}')
    return [entry for entry in options if entry['repository'].casefold() == (repo or '').casefold()]


def detect(entries, read_file):
    """(entry, old, new) for the first entry whose pinned ref moved, or None. `read_file(path, side)` returns a
    file's text on the PR's 'target' or 'source' side, or None when it doesn't exist there."""
    for entry in entries:
        for path in entry['files']:
            old = pinned_ref(read_file(path, 'target'), entry['pins'])
            new = pinned_ref(read_file(path, 'source'), entry['pins'])
            if old and new and old != new:
                return entry, old, new
    return None


def brought_in(commits, title_of):
    """([(PR ID, title)] for the merge commits between two refs, [(sha, subject)] for any commit that names no PR),
    both in the order given (merge order, oldest first). `commits` are (sha, message); `title_of(pr_id)` reads a
    title the message lacks, such as a true merge's."""
    prs, others = [], []
    for sha, message in commits:
        subject = (message or '').splitlines()[0] if message else ''
        if match := MERGED.match(subject):
            prs.append((int(match[1]), match[2].strip()))
        elif match := MERGE_COMMIT.match(subject):
            prs.append((int(match[1]), title_of(int(match[1]))))
        else:
            others.append((sha, subject))
    return prs, others


def block(prs, others):
    """The fenced list for a roll's description."""
    lines = [f'{pr_id} - {title}' for pr_id, title in prs] + [f'{sha[:10]} - {subject}' for sha, subject in others]
    return '```text\n' + '\n'.join(lines or ['(no commits)']) + '\n```'


def missing(description, prs):
    """The PR IDs a roll brings in that no fenced block in the description lists."""
    fenced = '\n'.join(FENCE.findall(description or ''))
    return [pr_id for pr_id, _ in prs if not re.search(rf'(?<!\d){pr_id}(?!\d)', fenced)]
