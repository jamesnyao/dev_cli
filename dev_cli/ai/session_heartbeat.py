"""The session heartbeat's scheduled task: `ai session-heartbeat install`, `status` and `uninstall` keep the
`ai session-heartbeat run` pass in Windows Task Scheduler as the "session-heartbeat" task, which runs through
`_session_runtime.scheduled`.
"""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import tempfile

from dev_cli.ai import _session_runtime as session_runtime
# The task primitives the pager shares stay private in _session_runtime until the closing step names them.
# pylint: disable=protected-access


def _status(result, now):
    """One line: not installed, or installed with its state and when a scheduled check last finished; exit 0 only
    when the task is enabled and a check finished within the last 25 minutes (it runs every 5). A run that crashes
    leaves no completion stamp, whatever exit code Task Scheduler records."""
    if result.returncode:
        print(f'{session_runtime.TASK}: not installed ({(result.stderr or result.stdout).strip()})')
        return 1
    state = next((line.partition(':')[2].strip() for line in result.stdout.splitlines()
                  if line.partition(':')[0].strip() == 'Scheduled Task State'), '?')
    finished = session_runtime.last_checked()
    age = f"{int((now - finished).total_seconds() // 60)}m ago" if finished else 'never'
    print(f'{session_runtime.TASK}: installed, {state}; last completed check {age}')
    return 0 if state == 'Enabled' and finished and now - finished <= timedelta(minutes=25) else 1


def task_action(action, workspace, escalate=None, every=5):
    """Install, uninstall, or show the scheduled task that runs `ai session-heartbeat run` every `every` minutes
    and at logon, windowless through pythonw. Install records the installing shell's `CONTEXT`, which the task replays
    through `_session_runtime.scheduled`, since a scheduled run gets none of a dev shell's environment."""
    if not session_runtime.WINDOWS:
        raise ValueError('ai session-heartbeat install uses Windows Task Scheduler; elsewhere, schedule '
                         '`ai session-heartbeat run` with cron.')
    if action == 'status':
        return _status(session_runtime._schtasks('/Query', '/TN', session_runtime.TASK, '/V', '/FO', 'LIST'),
                       datetime.now(timezone.utc))
    left = ()
    if action == 'uninstall':
        result = session_runtime._schtasks('/Delete', '/TN', session_runtime.TASK, '/F')
        left = session_runtime._remove_legacy()
    else:
        python = Path(sys.executable)
        command = python.with_name('pythonw.exe') if python.with_name('pythonw.exe').is_file() else python
        missing = [name for name in session_runtime.CONTEXT if not os.environ.get(name)]
        if missing:
            raise ValueError(f"Install the heartbeat from a dev shell; {', '.join(missing)} is not set.")
        # A trailing backslash would escape the closing quote in Windows argv parsing.
        context = ' '.join(f'--env "{name}={os.environ[name].rstrip(chr(92))}"' for name in session_runtime.CONTEXT)
        arguments = (f'"{session_runtime.ENTRY}" {context} ai session-heartbeat run'
                     + (f' --escalate {escalate}' if escalate else ''))
        user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip('\\')
        with tempfile.TemporaryDirectory() as folder:
            definition = Path(folder) / 'task.xml'
            definition.write_text(session_runtime._task_xml(str(command), arguments, workspace, user, every),
                                  encoding='utf-16')
            result = session_runtime._schtasks('/Create', '/TN', session_runtime.TASK, '/XML', str(definition), '/F')
        if result.returncode == 0:
            left = session_runtime._remove_legacy()
    print((result.stdout or result.stderr).strip())
    return result.returncode or (1 if left else 0)
