"""James's hourly update, delivered every hour without depending on one session being up.

`Hourly.draft` builds it from today's team log (what shipped since the last update), James's to-do (`ai team order
todo`), and the P0-P2 items in the work list. `Hourly.send` lints it with the brief lint (`ai.briefLint`), sends it to
proxy's chat through the app, tries once more after 30 seconds, and records the send. When the full draft fails the
lint it sends a short summary instead, so an update always goes out. The scheduled tick calls `Hourly.send` itself on
any run where `due` finds no update recorded in the last 65 minutes, unless the state file says the team is at EOD.
"""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

import app_bridge
import team_order
import team_watchdog
import work_check

DUE = timedelta(minutes=65)
RETRY_AFTER = 30
ITEM = re.compile(r'^\(([0-2])\) (.+?) - id: [\w-]+ - owner: (\S+)')
ANY_ITEM = re.compile(r'^\(\d+\) ')
ENTRY = re.compile(r'^- (\d{1,2}):(\d{2}) (.*)$')
AT_EOD = re.compile(r'^State: EOD\b', re.MULTILINE)
# Every hourly opens with this: a message sent through the app's command line carries no sender, so the chat that
# relays to the user tells the update from the user's own words by it.
OPENING = "Here's where the team stands at"


def record_path():
    return team_watchdog.state_dir() / 'hourly.json'


def last_sent(path=None):
    """When an hourly update was last sent, or None."""
    try:
        return datetime.fromisoformat(json.loads(Path(path or record_path()).read_text(encoding='utf-8'))['sent'])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def due(now, path=None):
    sent = last_sent(path)
    return sent is None or now - sent >= DUE


def _link_prs(text, link):
    def one(match):
        url = team_order.URL.search(link(match[0]) or '')
        return f'[{match[0]}]({url[1]})' if url else match[0]
    return team_order.PR_ID.sub(one, text)


def _first_sentence(text):
    return re.split(r'(?<=\.)\s', text, maxsplit=1)[0]


def shipped(log_text, since, link):
    """Today's `Shipped` log entries after `since` (local time; None for all), each its first sentence, PR IDs
    linked. "After" is by place in the log: the entries after the last one stamped before `since`, so an earlier
    entry whose stamp ran ahead of the clock never counts as new."""
    entries = [(int(match[1]) * 60 + int(match[2]), match[3]) for line in log_text.splitlines()
               if (match := ENTRY.match(line))]
    start = 0
    if since:
        floor = since.hour * 60 + since.minute
        start = max((index + 1 for index, (minute, _) in enumerate(entries) if minute < floor), default=0)
    return [f'- {_link_prs(_first_sentence(text), link)}' for _, text in entries[start:] if text.startswith('Shipped')]


def work_items(text, link):
    """One line per P0-P2 item in a work list's In Progress section: its priority, title, owner and latest status."""
    items, section, open_item = [], '', False
    for line in text.splitlines():
        if line.startswith('# '):
            section, open_item = line, False
        elif ANY_ITEM.match(line):
            match = ITEM.match(line) if 'Progress' in section else None
            open_item = bool(match)
            if match:
                items.append((match[1], match[2], match[3], []))
        elif open_item and line.startswith('  - '):
            items[-1][3].append(line[4:].strip())
        elif line.strip() and not line.startswith('  '):
            open_item = False
    found = []
    for priority, title, owner, bullets in items:
        bullets = bullets or ['no status']
        status = bullets[-1] if bullets[-1] != 'active' or len(bullets) == 1 else f'active; {bullets[-2]}'
        found.append(f'- P{priority} {title} ({owner}): {_link_prs(status, link)}')
    return found


class Hourly:
    """The hourly update from the configured team log folder, state file, work list, brief lint and proxy's chat."""

    def __init__(self, config, dev):
        ai = config.get('ai', {})
        expand = dev.expand_config_path
        self.dev, self.logs = dev, Path(expand((ai.get('teamReport') or {}).get('logs', '')))
        self.state = Path(expand((ai.get('teamTick') or {}).get('state', '')))
        self.lint = expand(ai['briefLint']) if ai.get('briefLint') else None
        self.session = ((ai.get('team') or {}).get('cloud') or {}).get('session')
        lists = work_check.configured(config.get('workLists') or {}, expand)
        self.work = next((path for path, kind in lists.items() if kind == 'work'), None)

    def at_eod(self):
        try:
            return bool(AT_EOD.search(self.state.read_text(encoding='utf-8-sig')))
        except OSError:
            return False

    def _read(self, path):
        try:
            return Path(path).read_text(encoding='utf-8-sig')
        except (OSError, TypeError):
            return ''

    def parts(self, now):
        """(shipped lines, to-do lines, work lines) as of `now`."""
        local, sent = now.astimezone(), last_sent()
        start = (sent or now - timedelta(hours=1)).astimezone()
        since = start if start.date() == local.date() else None
        done = shipped(self._read(self.logs / f'{local:%Y-%m-%d}-log.md'), since, self.dev.pr_link)
        _, section, _ = team_order._split(self._read(self.state))  # pylint: disable=protected-access
        read_pr = team_order._pr_reader(self.dev)  # pylint: disable=protected-access
        todo, _ = team_order.todo(section, self.dev.pr_link, 3, read_pr,
                                  team_order.publish_hold(self.work, self.dev),
                                  team_order.presence_reader(self.dev, read_pr))
        return done, todo, work_items(self._read(self.work), self.dev.pr_link), since

    def draft(self, now):
        done, todo, work, since = self.parts(now)
        start = f'since {since:%H:%M}' if since else 'today'
        return '\n'.join([f'{OPENING} {now.astimezone():%H:%M}.', '', f'Shipped {start}:',
                          *(done or ['- nothing new']), '', 'Your to-do:', *todo, '', 'P0-P2 work:',
                          *(work or ['- none'])]) + '\n'

    def summary(self, now):
        done, todo, work, since = self.parts(now)
        start = f'since {since:%H:%M}' if since else 'today'
        waiting = sum(1 for line in todo if line.lstrip().startswith('- Item'))
        return (f'{OPENING} {now.astimezone():%H:%M}: {len(done)} shipped {start}, {waiting} items on your to-do, '
                f'{len(work)} P0-P2 items in progress. The lead has the details.\n')

    def check(self, text, run=subprocess.run):
        """The brief lint's findings for `text`, empty when it passes; raises ValueError when it can't run."""
        node = shutil.which('node')
        if not self.lint or not Path(self.lint).is_file() or not node:
            raise ValueError("can't run the brief lint: set ai.briefLint to an existing script and install node")
        result = run([node, self.lint], input=text, capture_output=True, text=True, encoding='utf-8', check=False)
        if result.returncode not in (0, 1):
            raise ValueError((result.stderr or result.stdout).strip() or f'the brief lint exited {result.returncode}')
        return result.stdout.strip() if result.returncode else ''

    def send(self, now, text=None, *, send=app_bridge.send_message, sleep=time.sleep, path=None):
        """(sent, detail): send `text` (default: the draft, or the summary when the draft fails the lint) to proxy's
        chat, once more after RETRY_AFTER seconds if that fails, and record it."""
        if not self.session:
            return False, 'no proxy chat: set ai.team.cloud.session'
        note, drafted = '', text is None
        if not drafted and not text.startswith(OPENING):
            return False, f'not sent: an hourly opens with "{OPENING} HH:MM", so the relay knows it'
        text = self.draft(now) if drafted else text
        findings = self.check(text)
        if findings and not drafted:
            return False, f'not sent: the brief lint flags it:\n{findings}'
        if findings:
            text, note = self.summary(now), ' (the summary: the full draft failed the brief lint)'
            if self.check(text):
                return False, 'not sent: even the summary fails the brief lint'
        github = app_bridge.github_command()
        for attempt in (1, 2):
            result = send(github, self.session, text)
            if result.returncode == 0:
                record = Path(path or record_path())
                record.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=record.parent, delete=False) as stream:
                    json.dump({'sent': now.isoformat(timespec='seconds'),
                               'by': os.environ.get('COPILOT_AGENT_SESSION_ID')}, stream)
                os.replace(stream.name, record)
                return True, f"sent to proxy at {now.astimezone():%H:%M}{' on the retry' if attempt == 2 else ''}{note}"
            if attempt == 1:
                sleep(RETRY_AFTER)
        return False, 'not sent, twice: ' + ((result.stderr or result.stdout or '').strip()[:200] or 'no output')
