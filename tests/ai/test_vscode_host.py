"""Tests for vscode_host: the VS Code agent host's session listing and stored settings, with no host running."""

import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.ai import _vscode_host as vscode_host


class TestSessions(unittest.TestCase):
    def listing(self, stdout, code=0):
        result = subprocess.CompletedProcess([], code, stdout, 'boom')
        with patch.object(vscode_host.subprocess, 'run', return_value=result):
            return vscode_host.sessions('code')

    def test_sessions_are_keyed_by_id_and_a_trailing_line_is_ignored(self):
        found = {'host': {}, 'sessions': [
            {'resource': 'ahp-session:/a1', 'title': 'Manager (L)', 'status': 33},
            {'resource': 'other:/x', 'title': 'Not a session', 'status': 1}]}
        self.assertEqual(self.listing('note\n' + json.dumps(found) + '\ncontinued'),
                         {'a1': {'title': 'Manager (L)', 'status': 33}})

    def test_a_failed_listing_raises_instead_of_reading_as_no_sessions(self):
        with self.assertRaisesRegex(ValueError, 'code agent ps failed'):
            self.listing('', code=1)
        with self.assertRaisesRegex(ValueError, 'code agent ps failed'):
            self.listing('not json')

    def test_state_reads_archived_then_input_then_busy_then_idle(self):
        self.assertEqual([vscode_host.state(bits) for bits in (64 | 8, 16 | 8, 8 | 32, 1 | 32, 0)],
                         ['archived', 'input-needed', 'busy', 'idle', 'unknown'])


class TestMetadata(unittest.TestCase):
    def write(self, rows):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        (root / 's1').mkdir()
        connection = sqlite3.connect(root / 's1' / 'session.db')
        connection.execute('CREATE TABLE session_metadata (key TEXT, value TEXT, turn_id TEXT)')
        connection.executemany('INSERT INTO session_metadata VALUES (?, ?, NULL)', rows.items())
        connection.commit()
        connection.close()
        return root

    def test_the_chat_approval_wins_over_the_session_and_mode_comes_from_the_session(self):
        root = self.write({'configValues': json.dumps({'autoApprove': 'default', 'mode': 'interactive'}),
                           'agentHost.chatConfigValues': json.dumps({'values': {'autoApprove': 'autoApprove'}})})
        meta = vscode_host.metadata('s1', root)
        self.assertEqual((vscode_host.approval(meta), vscode_host.mode(meta)), ('autoApprove', 'interactive'))
        self.assertEqual(vscode_host.approval({'configValues': '{"autoApprove": "default"}'}), 'default')
        self.assertIsNone(vscode_host.approval({'configValues': 'not json'}))

    def test_a_missing_database_raises(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        with self.assertRaisesRegex(ValueError, 'no session database'):
            vscode_host.metadata('absent', root)


class TestAgent(unittest.TestCase):
    def log(self, *events):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        (root / 'cli1').mkdir()
        (root / 'cli1' / 'events.jsonl').write_text(
            '\n'.join(json.dumps(event, separators=(',', ':')) for event in events), encoding='utf-8')
        return root

    selected = {'__copilotSelectedAgentBuiltin': False, 'type': 'subagent.selected',
                'data': {'agentDisplayName': 'Infra Engineer - Alfa'}}
    deselected = {'type': 'subagent.deselected', 'data': {}}
    meta = {'defaultChatProviderData': '{"sdkSessionId": "cli1"}'}

    def test_the_latest_selection_event_wins_even_past_the_first_chunk(self):
        # About 2 MB of later events, so the backward read has to widen past its first 1 MB.
        root = self.log(self.selected, *[{'type': 'assistant.message'}] * 70000)
        self.assertEqual(vscode_host.agent('s1', self.meta, root), 'Infra Engineer - Alfa')
        root = self.log(self.selected, self.deselected)
        self.assertIsNone(vscode_host.agent('s1', self.meta, root))

    def test_a_session_without_a_mapping_uses_its_own_id_and_a_missing_log_raises(self):
        root = self.log(self.selected)
        self.assertEqual(vscode_host.agent('cli1', {}, root), 'Infra Engineer - Alfa')
        with self.assertRaisesRegex(ValueError, 'no event log'):
            vscode_host.agent('s2', {}, root)


if __name__ == '__main__':
    unittest.main()
