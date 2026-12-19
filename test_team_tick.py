"""Tests for `ai team tick`: read-only action lines from the team check, work lists, asks, and presence."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from contextlib import redirect_stdout
import io
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import team
import team_tick

NOW = datetime(2026, 12, 14, 23, 47, tzinfo=timezone.utc)
MEMBERS = {'delta': {'name': 'Delta'}, 'alfa': {'name': 'Alfa'}, 'gamma': {'name': 'Gamma'},
           'epsilon': {'name': 'Epsilon', 'scheduled': True}}
SURVEY = {'note': None, 'members': {
    'delta': {'row': {'id': 'delta', 'mode': 'autopilot'}, 'activity': 'idle', 'drift': []},
    'alfa': {'row': {'id': '407e8143'}, 'activity': 'busy', 'drift': ['model claude (want gpt)']},
    'gamma': {'row': {'id': '6dbd86b4'}, 'activity': 'idle', 'drift': []},
    'epsilon': {'row': {'id': '63ea895a'}, 'activity': 'idle', 'drift': []}},
    'extras': [{'id': '640555d7-old', 'stale': 'zeta'}, {'id': 'f00d'}]}


def _event(kind, at, **data):
    return json.dumps({'type': kind, 'timestamp': at.isoformat().replace('+00:00', 'Z'), 'data': data})


class TestTick(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.state = self.root / 'state.md'
        self.state.write_text("# Team state\n\n## James's asks\n\n- [open] Gamma: move the live lists (James, 15:25)\n"
                              '- [open] Alfa: ship tick (James, 15:25)\n- [done] Gamma: old ask\n\n'
                              '## Waiting on James\n\n- [open] Gamma: not an ask\n', encoding='utf-8')
        self.write('delta', [])
        self.enterContext(patch.object(team, 'session_root', return_value=self.root))
        self.sessions = self.enterContext(patch.object(team_tick.app_bridge, 'list_sessions', return_value=[]))
        self.survey = self.enterContext(patch.object(team, 'survey', return_value=SURVEY))
        self.enterContext(patch.object(team_tick.work_check, 'check', return_value=[]))
        self.owners = self.enterContext(patch.object(team_tick.work_check, 'active_owners',
                                                     return_value=({'alfa': ['tick']}, [])))
        self.rows = {'delta': {'id': 'delta', 'mode': 'autopilot'}}

    def write(self, session, events):
        folder = self.root / session
        folder.mkdir(exist_ok=True)
        (folder / 'events.jsonl').write_text('\n'.join(events) + '\n', encoding='utf-8')

    def tick(self, now=NOW):
        options = {'state': str(self.state), 'presence': 'delta', 'via': ['lambda']}
        return team_tick.tick(MEMBERS, options, [], {}, 'github', now)

    def test_each_actionable_item_is_one_line_and_the_rest_is_silent(self):
        self.assertEqual(self.tick(), [
            'check: alfa: model claude (want gpt)', 'check: stale 640555d7-old (zeta)',
            'idle with no job: delta', 'idle with no job: gamma',
            'ask: open, Gamma idle: move the live lists (James, 15:25)'])
        self.owners.return_value = ({'delta': ['x'], 'gamma': ['y']}, [])
        self.state.write_text("## James's asks\n\n- [open] Alfa: ship tick\n", encoding='utf-8')
        self.survey.return_value = {**SURVEY, 'members': {**SURVEY['members'], 'alfa': {
            'row': {'id': '407e8143'}, 'activity': 'busy', 'drift': []}}, 'extras': [{'id': 'f00d'}]}
        for session in ('delta', '6dbd86b4'):
            self.write(session, [_event('assistant.turn_end', NOW - timedelta(minutes=10))])
        self.assertEqual(self.tick(), [])

    def test_an_idle_owner_with_no_turn_for_an_hour_has_stalled(self):
        self.owners.return_value = ({'delta': ['x'], 'gamma': ['y', 'z']}, [])
        self.write('delta', [_event('assistant.turn_end', NOW - timedelta(minutes=59))])
        self.write('6dbd86b4', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        lines = self.tick()
        self.assertIn('stalled: gamma idle 75m with y, z', lines)
        self.assertFalse([line for line in lines if line.startswith('stalled: delta')])

    def test_only_a_live_idle_session_with_a_stale_turn_has_stalled_and_an_unreadable_history_is_unknown(self):
        self.owners.return_value = ({'gamma': ['y']}, [])
        self.write('6dbd86b4', [_event('assistant.turn_end', NOW - timedelta(minutes=64))])
        busy = {**SURVEY, 'members': {**SURVEY['members'], 'gamma': {
            'row': {'id': '6dbd86b4'}, 'activity': 'busy', 'drift': []}}}
        self.survey.return_value = busy
        self.assertFalse([line for line in self.tick() if line.startswith('stalled: gamma')])
        self.survey.return_value = SURVEY
        self.assertIn('stalled: gamma idle 64m with y', self.tick())
        (self.root / '6dbd86b4' / 'events.jsonl').unlink()
        self.assertTrue([line for line in self.tick() if line.startswith('stalled: gamma unknown: could not read')])

    def test_a_member_whose_items_all_wait_on_others_is_idle_with_no_job_not_stalled(self):
        self.owners.return_value = ({'gamma': ['gated', 'review'], 'delta': ['gated', 'live']}, [])
        self.write('6dbd86b4', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        self.write('delta', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        wips = [('gated', {'State': 'waiting', 'Waiting on': 'James since 2026-12-14 09:00'}, ''),
                ('review', {'State': 'waiting', 'Waiting on': 'reviewers since 2026-12-14 09:00'}, ''),
                ('live', {'State': 'active'}, '')]
        with patch.object(team_tick.team_downtime, 'active_wips', return_value=wips):
            options = {'state': str(self.state), 'presence': 'delta', 'via': ['lambda']}
            lines = team_tick.tick(MEMBERS, options, [], {Path('work.txt'): 'work'}, 'github', NOW)
        self.assertIn('idle with no job: gamma', lines)
        self.assertFalse([line for line in lines if line.startswith('stalled: gamma')])
        self.assertIn('stalled: delta idle 75m with live', lines)

    def test_an_open_ask_naming_its_entry_follows_that_wips_live_header(self):
        self.state.write_text("# Team state\n\n## James's asks\n\n"
                              '- [open] Gamma: Batch elevated writer (P1; id: trusted-pool)\n'
                              '- [open] Alfa: retire the old pool (id: old-pool)\n- [open] Gamma: no entry named\n',
                              encoding='utf-8')
        wips = [('trusted-pool', {'Owner': 'Gamma', 'State': 'waiting',
                                  'Waiting on': 'James since 2026-12-16 17:24'}, ''),
                ('old-pool', {'Owner': 'Gamma', 'State': 'active'}, '')]
        with patch.object(team_tick.team_downtime, 'active_wips', return_value=wips):
            options = {'state': str(self.state), 'presence': 'delta', 'via': ['lambda']}
            lines = team_tick.tick(MEMBERS, options, [], {Path('work.txt'): 'work'}, 'github', NOW)
        # The P1 waits on James, so its idle owner isn't flagged; the old pool is Gamma's now, per its header.
        self.assertEqual([line for line in lines if line.startswith('ask:')],
                         ['ask: open, Gamma idle: retire the old pool (id: old-pool)',
                          'ask: open, Gamma idle: no entry named'])

    def test_an_active_wip_with_a_pr_waiting_on_james_stays_workable_and_an_all_waiting_owner_has_no_job(self):
        self.owners.return_value = ({'gamma': ['trusted-pool'], 'delta': ['gated']}, [])
        self.write('6dbd86b4', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        self.write('delta', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        wips = [('trusted-pool', {'State': 'active', 'James waits': '17809434 since 2026-12-14 09:00'}, ''),
                ('gated', {'State': 'waiting', 'Waiting on': 'James since 2026-12-14 09:00'}, '')]
        with patch.object(team_tick.team_downtime, 'active_wips', return_value=wips):
            options = {'state': str(self.state), 'presence': 'delta', 'via': ['lambda']}
            lines = team_tick.tick(MEMBERS, options, [], {Path('work.txt'): 'work'}, 'github', NOW)
        self.assertIn('stalled: gamma idle 75m with trusted-pool', lines)
        self.assertIn('idle with no job: delta', lines)

    def test_a_description_that_no_longer_matches_the_toolings_last_write_is_james_edit(self):
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        team_tick.pr_descriptions.remember('o', 17936938, 'Replace the grants.', record)
        team_tick.pr_descriptions.remember('o', 17935552, 'An older write.', record)
        team_tick.pr_descriptions.remember('o', 17935552, 'Make the mock a list.', record, pending=True)
        wips = [('trusted', {'Owner': 'Ada', 'State': 'active'}, 'a'), ('blink', {'Owner': 'Bea', 'State': 'review'}, 'b')]
        live = {17936938: 'Replace the grants with two group-scoped files.', 17935552: 'Make the mock a list.\r\n',
                17000001: 'Never written by the tooling.'}
        links = {'a': [('o', 'p', 'r', 17936938)], 'b': [('o', 'p', 'r', 17935552), ('o', 'p', 'r', 17000001)]}
        with patch.object(team_tick.pr_descriptions, 'RECORD', record), \
                patch.object(team_tick, '_work_wips', return_value=wips), \
                patch.object(team_tick.work_check, '_linked_prs', side_effect=lambda text: links[text]), \
                patch.object(team_tick.team_downtime, 'read_threads',
                             side_effect=lambda dev, *link: ({'description': live[link[3]]}, [])):
            found = team_tick.desc_lines({}, None)
        edited = team_tick.pr_descriptions.fingerprint(live[17936938])[:12]
        self.assertEqual(found, {f'17936938:{edited}': "desc edited by James: !17936938 (trusted, Ada), no longer "
                                                       "the tooling's last write; once reviewed, run dev pr desc --id "
                                                       f'17936938 --reviewed {edited}'})

    def test_a_title_that_no_longer_matches_the_recorded_one_is_james_edit_and_an_untitled_record_never_is(self):
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        team_tick.pr_descriptions.remember('o', 17886617, 'Body.', record, title='[Area] Fix a, add b and c')
        team_tick.pr_descriptions.remember('o', 17935552, 'Body.', record)
        wips = [('functions', {'Owner': 'Ada', 'State': 'review'}, 'a')]
        links = {'a': [('o', 'p', 'r', 17886617), ('o', 'p', 'r', 17935552)]}
        title = '[Area] Support private access'
        with patch.object(team_tick.pr_descriptions, 'RECORD', record), \
                patch.object(team_tick, '_work_wips', return_value=wips), \
                patch.object(team_tick.work_check, '_linked_prs', side_effect=lambda text: links[text]), \
                patch.object(team_tick.team_downtime, 'read_threads',
                             side_effect=lambda dev, *link: ({'description': 'Body.', 'title': title}, [])):
            found = team_tick.desc_lines({}, None)
        key = f"17886617:title:{team_tick.pr_descriptions.fingerprint(title)[:12]}"
        self.assertEqual(found, {key: "title edited by James: !17886617 (functions, Ada), no longer the tooling's "
                                      f'last write; once reviewed, run dev pr desc --id 17886617 --reviewed '
                                      f'{key[-12:]}'})

    def test_a_reviewed_edit_is_not_flagged_again_but_a_later_edit_is(self):
        # 17941879: James cut the plan paragraph at 13:46, Z folded it in, and the 16:17 tick flagged it again
        # because the record still held the 12:10 write.
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        ours = 'Resolve the gate.\n\nThe job ships disabled. I\'ll enable it once the pin includes resolve-passed.'
        team_tick.pr_descriptions.remember('o', 17941879, ours, record)
        live = {'description': 'Resolve the gate.'}
        with patch.object(team_tick.pr_descriptions, 'RECORD', record), \
                patch.object(team_tick, '_work_wips', return_value=[('images', {'Owner': 'Pia', 'State': 'review'},
                                                                      'a')]), \
                patch.object(team_tick.work_check, '_linked_prs', return_value=[('o', 'p', 'r', 17941879)]), \
                patch.object(team_tick.team_downtime, 'read_threads', side_effect=lambda dev, *link: (live, [])):
            self.assertEqual(len(team_tick.desc_lines({}, None)), 1)
            team_tick.pr_descriptions.reviewed('o', 17941879, description='Resolve the gate.', path=record)
            self.assertEqual(team_tick.desc_lines({}, None), {})
            live['description'] = 'Resolve the gate today.'
            self.assertEqual(len(team_tick.desc_lines({}, None)), 1)

    def test_a_tooling_write_landing_between_the_record_and_live_reads_is_ours(self):
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        team_tick.pr_descriptions.remember('o', 17931979, 'Body.', record, title='[Pump] Old title')
        wips = [('trusted', {'Owner': 'Ada', 'State': 'review'}, 'a')]

        def write_then_read(dev, *link):
            # The tooling records its write in flight and writes it while the check is reading the PR.
            team_tick.pr_descriptions.remember('o', 17931979, 'New body.', record, pending=True, title='[Pump] New')
            return {'description': 'New body.', 'title': '[Pump] New'}, []
        with patch.object(team_tick.pr_descriptions, 'RECORD', record), \
                patch.object(team_tick, '_work_wips', return_value=wips), \
                patch.object(team_tick.work_check, '_linked_prs', return_value=[('o', 'p', 'r', 17931979)]), \
                patch.object(team_tick.team_downtime, 'read_threads', side_effect=write_then_read):
            self.assertEqual(team_tick.desc_lines({}, None), {})

    def test_an_unreadable_pr_names_its_failure_class_after_one_retry(self):
        class Rejected(ValueError):
            code = 401
        dev = team_tick.team_downtime.ReadOnce(SimpleNamespace(ADO_API_VERSION='7.1', _ado_request=Mock(
            side_effect=Rejected('ADO GET failed (401): TF400813: The user is not authorized'))))
        wips = [('gated', {'Owner': 'Ada', 'State': 'active'}, 'text')]
        with patch.object(team_tick, '_work_wips', return_value=wips), \
                patch.object(team_tick.work_check, '_linked_prs', return_value=[('o', 'p', 'r', 17808172)]), \
                patch.object(team_tick.team_downtime.time, 'sleep'):
            unknown = team_tick.james_lines({}, dev)[2]
        self.assertEqual(unknown, ['james: unknown: !17808172: could not read PR 17808172 (HTTP 401 TF400813)'])

    def test_a_wip_waiting_on_policy_whose_checks_passed_wakes_its_owner(self):
        text = '- PR: [PR 17936830](https://dev.azure.com/o/p/_git/r/pullrequest/17936830)'
        wips = [('annotation', {'Owner': 'Ada', 'State': 'waiting', 'Waiting on': 'policy since 2026-12-17 02:36'},
                 text),
                ('reviewed', {'Owner': 'Bea', 'State': 'waiting', 'Waiting on': 'reviewers since 2026-12-17 02:36'},
                 text)]
        finished = datetime(2026, 12, 17, 3, 39).astimezone().isoformat()
        statuses = [{'id': 1, 'state': 'succeeded', 'iterationId': 1, 'context': {'name': 'Policy Service'},
                     'creationDate': finished}]
        with patch.object(team_tick, '_work_wips', return_value=wips), \
                patch.object(team_tick.work_check, '_linked_prs', return_value=[('o', 'p', 'r', 17936830)]), \
                patch.object(team_tick.team_downtime, 'read_pr', return_value=({}, [{'id': 1}], [], [])), \
                patch.object(team_tick.team_downtime, 'read_statuses', return_value=statuses) as read:
            self.assertEqual(team_tick.policy_lines({}, None),
                             (['policy done: annotation (Ada): !17936830 Policy Service succeeded at 03:39'], {}))
            read.side_effect = ValueError('could not read PR 17936830 statuses')
            self.assertEqual(team_tick.policy_lines({}, None),
                             (['policy: unknown: annotation: could not read PR 17936830 statuses'], {}))

    def test_a_reviewed_draft_whose_checks_passed_with_no_handoff_flags_once_for_its_head(self):
        coverage = ('## Review coverage\n\n| Review | Verdict |\n| --- | --- |\n| Safety | Pass (Dee @ `c6c1a0442c`) |\n')
        wips = [('blink', {'Owner': 'Ada', 'State': 'review'}, coverage),
                ('handed', {'Owner': 'Bea', 'State': 'review'},
                 coverage + '\nHanded to Lee for her final look (Bea, head `c6c1a0442c`).\n')]
        pr = {'isDraft': True, 'lastMergeSourceCommit': {'commitId': 'c6c1a0442c50'}}
        finished = datetime(2026, 12, 17, 0, 55).astimezone().isoformat()
        statuses = [{'id': 1, 'state': 'pending', 'iterationId': 2, 'context': {'name': 'Policy Service'}},
                    {'id': 2, 'state': 'succeeded', 'iterationId': 2, 'context': {'name': 'Policy Service'},
                     'creationDate': finished}]
        with patch.object(team_tick, '_work_wips', return_value=wips), \
                patch.object(team_tick.work_check, '_linked_prs', return_value=[('o', 'p', 'r', 17935552)]), \
                patch.object(team_tick.team_downtime, 'read_pr', return_value=(pr, [{'id': 1}, {'id': 2}], [], [])), \
                patch.object(team_tick.team_downtime, 'read_statuses', return_value=statuses):
            self.assertEqual(team_tick.policy_lines({}, None), ([], {'17935552:c6c1a0442c': (
                'policy done: blink (Ada): !17935552 Policy Service succeeded at 00:55, no handoff since')}))

    def test_a_ledger_entry_waiting_on_a_trigger_is_not_stalled_work(self):
        self.owners.return_value = ({'gamma': ['read', 'later']}, [])
        self.write('6dbd86b4', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        ledger = self.root / 'ledger.txt'
        options = {'state': str(self.state), 'presence': 'delta', 'via': ['lambda']}
        entries = ('# In Progress\n\n- (P1) Read it - id: read - owner: Gamma\n  - Scope: a 72h read\n'
                   '  - Waiting on: the 12-18 15:00 read since 2026-12-14 09:00\n'
                   '- (P2) Later - id: later - owner: Gamma\n  - Scope: next\n\n# Backlog\n')
        ledger.write_text(entries, encoding='utf-8')
        lines = team_tick.tick(MEMBERS, options, [], {ledger: 'ledger'}, 'github', NOW)
        self.assertIn('stalled: gamma idle 75m with later', lines)
        ledger.write_text(entries.replace('  - Scope: next\n', '  - Waiting on: James since 2026-12-14 10:00\n'),
                          encoding='utf-8')
        lines = team_tick.tick(MEMBERS, options, [], {ledger: 'ledger'}, 'github', NOW)
        self.assertIn('idle with no job: gamma', lines)
        self.assertFalse([line for line in lines if line.startswith('stalled: gamma')])

    def test_a_member_without_a_session_and_a_settings_note_are_lines(self):
        self.survey.return_value = {**SURVEY, 'note': 'app settings unavailable',
                                    'members': {**SURVEY['members'], 'gamma': {'row': None, 'activity': None,
                                                                             'drift': []}}}
        lines = self.tick()
        self.assertIn('check: app settings unavailable', lines)
        self.assertIn('check: gamma has no session', lines)
        self.assertNotIn('idle with no job: gamma', lines)

    def test_an_unreachable_app_is_one_failure_line(self):
        self.sessions.side_effect = subprocess.CalledProcessError(1, 'github')
        self.assertEqual(len(self.tick()), 1)
        self.assertTrue(self.tick()[0].startswith('check: failed: '))

    def test_a_message_that_sent_her_to_autopilot_is_not_a_return(self):
        stepping_away = datetime(2026, 12, 14, 23, 23, 5, tzinfo=timezone.utc)
        switched = stepping_away + timedelta(seconds=11)
        events = [_event('user.message', stepping_away, content='now im really stepping away'),
                  _event('session.mode_changed', switched, previousMode='interactive', newMode='autopilot')]
        self.write('delta', events)
        self.assertIsNone(team_tick.presence('delta', self.rows['delta'], {}, self.root, NOW, timedelta(minutes=30)))
        back = switched + timedelta(minutes=20)
        self.write('delta', [*events, _event('user.message', back, content='hi')])
        line = team_tick.presence('delta', self.rows['delta'], {}, self.root, NOW, timedelta(minutes=30))
        self.assertEqual(line, f'presence: James back (wrote {back.astimezone():%H:%M}): '
                               'set delta interactive and greet him')

    def test_interactive_with_james_quiet_for_the_idle_window_says_switch(self):
        self.write('lambda', [_event('user.message', NOW - timedelta(minutes=31), content='relay this')])
        row = {'id': 'delta', 'mode': 'interactive'}
        idle = timedelta(minutes=30)
        self.assertEqual(team_tick.presence('delta', row, {'lambda': 'Lambda'}, self.root, NOW, idle),
                         'presence: James idle 31m: set delta to autopilot')
        self.assertIsNone(team_tick.presence('delta', row, {'lambda': 'Lambda'}, self.root, NOW - timedelta(minutes=2), idle))

        self.assertIsNone(team_tick.presence('delta', row, {'lambda': 'Lambda'}, self.root, NOW, idle,
                                             NOW - timedelta(minutes=12)))

    def test_a_james_only_pr_action_after_autopilot_is_a_return(self):
        switched = NOW - timedelta(minutes=20)
        self.write('delta', [_event('user.message', switched - timedelta(minutes=40), content='bye'),
                             _event('session.mode_changed', switched, previousMode='interactive', newMode='autopilot')])
        row = {**self.rows['delta'], 'mode': 'autopilot'}
        acted = NOW - timedelta(minutes=6)
        self.assertEqual(team_tick.presence('delta', row, {}, self.root, NOW, timedelta(minutes=30), acted),
                         f'presence: James back (acted on a PR {acted.astimezone():%H:%M}): '
                         'set delta interactive and greet him')
        self.assertIsNone(team_tick.presence('delta', row, {}, self.root, NOW, timedelta(minutes=30),
                                             NOW - timedelta(minutes=31)))


class TestProxyLine(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / 'lead').mkdir()
        self.state = self.root / 'state.md'

    def sent(self, *minutes_ago, target='cloud-1', tool='send_session_message', heard=2):
        events = [{'type': 'tool.execution_start', 'timestamp': (NOW - timedelta(minutes=ago)).isoformat(),
                   'data': {'toolName': tool, 'arguments': {'session_id': target, 'message': 'update'}}}
                  for ago in minutes_ago]
        events += [{'type': 'user.message', 'timestamp': (NOW - timedelta(minutes=heard)).isoformat(),
                    'data': {'source': 'agent-cloud-1', 'content': 'how is it going'}}] if heard is not None else []
        (self.root / 'lead' / 'events.jsonl').write_text(''.join(json.dumps(event) + '\n' for event in events),
                                                        encoding='utf-8')

    def line(self, state='# Team state\n\nProxy: on\n'):
        self.state.write_text(state, encoding='utf-8')
        return team_tick.proxy_line(self.state, 'Lead', {'id': 'lead'}, {'cloud-1': 'relay'}, self.root, NOW)

    def test_while_proxy_mode_is_on_a_silent_five_minutes_nudges_the_lead(self):
        self.sent(30, 6)
        self.assertEqual(self.line(), 'proxy: on, and Lead last wrote to James through relay 6m ago; send him an '
                                      'update (at least every 5m)')
        self.sent(12, 4)
        self.assertIsNone(self.line())
        self.sent(4, target='someone-else')
        self.assertIn('has sent James nothing through relay', self.line())
        self.sent(30)
        self.assertIsNone(self.line('Proxy: off\n'))
        self.assertIsNone(self.line('# no proxy line\n'))

    def test_a_call_ends_after_ten_minutes_without_a_message_from_james_through_cloud(self):
        self.sent(1, heard=11)
        self.assertEqual(self.line(), 'proxy: James quiet 11m through relay, so the call has ended (every call ends '
                                      'after 10 quiet minutes): set Proxy: off in state.md')
        self.sent(1, heard=None)
        self.assertIn('James quiet all session', self.line())
        self.sent(1, heard=9)
        self.assertIsNone(self.line())

    def test_a_jobless_line_stays_held_across_a_busy_turn_until_its_hour_or_a_job(self):
        path = self.root / 'tick.json'
        idle, sticky = ['idle with no job: bea'], {'idle with no job: bea'}

        def run(lines, minutes, keep=sticky):
            shown, record = team_tick.fresh(lines, NOW + timedelta(minutes=minutes), path, keep)
            path.write_text(json.dumps(record), encoding='utf-8')
            return shown
        self.assertEqual(run(idle, 0), idle)
        self.assertEqual(run([], 6), [])
        self.assertEqual(run(idle, 12), [])
        self.assertEqual(run(idle, 61), idle)
        self.assertEqual(run([], 66, keep=set()), [])
        self.assertEqual(run(idle, 72), idle)

    def test_a_proxy_line_prints_on_every_run_while_other_lines_are_held(self):
        path = self.root / 'tick.json'
        lines = ['idle with no job: delta', 'proxy: on, and Lead last wrote to James through Cloud 11m ago; x']
        _, record = team_tick.fresh(lines, NOW, path)
        path.write_text(json.dumps(record), encoding='utf-8')
        later = [lines[0], lines[1].replace('11m', '16m')]
        self.assertEqual(team_tick.fresh(later, NOW + timedelta(minutes=5), path)[0], [later[1]])


class TestHourlyLine(unittest.TestCase):
    LISTS = {Path('work.txt'): 'work'}

    def line(self, rows=None, error=None):
        with patch.object(team_tick.team_downtime, 'tasks', return_value=rows, side_effect=error):
            return team_tick.hourly_line(self.LISTS, None, NOW)

    def test_it_names_the_three_longest_idle_tasks_and_counts_the_unknown(self):
        rows = [(timedelta(minutes=30), 'James', 'a', 'Gamma', '!1 published'),
                (None, '?', 'b', 'Theta', 'unknown: could not read PR 2'),
                (timedelta(hours=26), 'policy', 'c', 'Zeta', '!3 running: Build'),
                (timedelta(minutes=45), 'review', 'd', 'Eta', '!4 draft'),
                (timedelta(minutes=5), 'review', 'e', 'Alfa', '!5 draft')]
        self.assertEqual(self.line(rows), 'hourly: downtime worst: 1d02h policy c (Zeta): !3 running: Build; '
                                          '0h45m review d (Eta): !4 draft; 0h30m James a (Gamma): !1 published; '
                                          '1 unknown')

    def test_it_still_prints_when_nothing_is_idle_or_nothing_can_be_read(self):
        self.assertEqual(self.line([]), 'hourly: downtime worst: no idle task')
        self.assertEqual(self.line(error=OSError('no wip folder')), 'hourly: downtime unknown: no wip folder')
        self.assertEqual(team_tick.hourly_line({}, None, NOW), 'hourly: downtime unknown: no work list')


class TestFresh(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'state' / 'tick.json'

    def fresh(self, lines, minutes):
        shown, record = team_tick.fresh(lines, NOW + timedelta(minutes=minutes), self.path)
        self.assertIsNone(team_tick.remember(record, self.path))
        return shown

    def test_an_unchanged_line_waits_an_hour_and_a_cleared_one_comes_back_at_once(self):
        self.assertEqual(self.fresh(['a', 'b'], 0), ['a', 'b'])
        self.assertEqual(self.fresh(['a', 'b', 'c'], 5), ['c'])
        self.assertEqual(self.fresh(['b'], 10), [])
        self.assertEqual(self.fresh(['a', 'b'], 15), ['a'])
        self.assertEqual(self.fresh(['a', 'b'], 60), ['b'])

    def test_a_line_whose_minutes_grow_is_the_same_item(self):
        self.assertEqual(self.fresh(['presence: James idle 31m: set delta to autopilot'], 0), [
            'presence: James idle 31m: set delta to autopilot'])
        self.assertEqual(self.fresh(['presence: James idle 36m: set delta to autopilot'], 5), [])

    def test_an_unreadable_record_prints_everything(self):
        self.path.parent.mkdir()
        self.path.write_text('not json', encoding='utf-8')
        self.assertEqual(self.fresh(['a'], 0), ['a'])

    def test_an_unwritable_record_is_a_line_not_a_crash(self):
        self.path.parent.write_text('a file, not a folder', encoding='utf-8')
        self.assertIn('could not record', team_tick.remember({'a': NOW.isoformat()}, self.path))


class TestJamesLines(unittest.TestCase):
    LISTS = {Path('work.txt'): 'work'}

    def test_each_open_james_thread_names_its_owner_and_a_failed_read_is_unknown(self):
        pr = {'createdBy': {'id': 'james'}}

        def thread(thread_id, content, status='active'):
            return {'id': thread_id, 'status': status, 'comments': [
                {'commentType': 'text', 'author': {'id': 'james'}, 'content': content}]}
        reads = {1: (pr, [thread(7, 'Should this be\ninside network.bicep?'), thread(8, 'Code-review-bot: done'),
                          thread(9, 'Old', status='fixed')]),
                 2: OSError('timed out'), 3: None}
        wips = [('a', {'Owner': 'Ann'}, '1 2'), ('b', {'Owner': 'Bea'}, '1 3'), ('c', None, 'unreadable: x')]

        def read(dev, org, project, repo, pr_id, closed_since=None):
            if isinstance(reads[pr_id], Exception):
                raise reads[pr_id]
            return reads[pr_id]
        with patch.object(team_tick.team_downtime, 'active_wips', return_value=wips), \
                patch.object(team_tick.work_check, '_linked_prs',
                             side_effect=lambda text: [('o', 'p', 'r', int(pr_id)) for pr_id in text.split()]), \
                patch.object(team_tick.team_downtime, 'read_threads', side_effect=read) as reader:
            found, failed, unknown, _ = team_tick.james_lines(self.LISTS, None)
        self.assertEqual(found, {'1:7': 'james: new thread 7 on !1 for Bea (b): Should this be inside network.bicep?'})
        self.assertEqual((failed, unknown), ({2}, ['james: unknown: !2: timed out']))
        self.assertEqual(reader.call_count, 3)


class TestFinalLookLines(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 17, 0).astimezone()

    def found(self, *texts):
        wips = [(f'w{index}', {'Owner': 'Ann'}, text) for index, text in enumerate(texts)]
        with patch.object(team_tick.team_downtime, 'active_wips', return_value=wips):
            return team_tick.final_look_lines({Path('work.txt'): 'work'}, self.NOW)

    def test_a_handoff_older_than_30_minutes_with_no_ready_line_is_flagged(self):
        section = '## Review coverage\n\n| Box | Check |\n| --- | --- |\n| Site | Pass |\n\n'
        stale = section + 'Handed to Lee for her final look (Bea, 2026-12-15 10:28 PST, head `abc1234`).\n'
        fresh = section + 'Handed to Lee for her final look (Bea, 2026-12-15 16:45 PST).\n'
        done = stale + 'Ready for James: 2026-12-15 17:10 PST, head `abc1234`.\n'
        undated = section + 'Handed to Lee for her final look (Bea, before lunch).\n'
        found = self.found(stale, fresh, done, undated, '# No coverage\n')
        self.assertEqual(sorted(line.split(' handed')[0] for line in found.values()),
                         ['final look: w0 (Ann)', 'final look: w3 (Ann)'])
        self.assertIn('since 12-15 10:28, no result', found[next(key for key in found if key.startswith('w0:'))])
        self.assertIn('time unknown', found[next(key for key in found if key.startswith('w3:'))])

    def test_a_ready_line_for_the_handoffs_head_clears_it_wherever_it_sits(self):
        section = '## Review coverage\n\n| Box | Check |\n| --- | --- |\n| Site | Pass |\n\n'
        ready = 'Ready for James: 2026-12-15 20:06, head `168ad48c9d`.\n'
        handoff = 'Handed to Lee for her final look (Bea, 2026-12-15 10:28 PST, head `168ad48c9d`).\n'
        other = 'Handed to Lee for her final look (Bea, 2026-12-15 10:28 PST, head `aaaa000000`).\n'
        unpinned = 'Handed to Lee for her final look (Bea, 2026-12-15 10:28 PST).\n'
        found = self.found(section + ready + handoff, section + handoff + '\n## References\n\n' + ready,
                           section + ready + other, section + ready + unpinned)
        self.assertEqual(sorted(key.split(':')[0] for key in found), ['w2', 'w3'])

    def test_a_handoff_whose_pr_needs_a_fresh_run_is_held_for_its_owner(self):
        text = ('## Review coverage\n\n| Box | Check |\n| --- | --- |\n| Site | Pass |\n\n'
                'Handed to Lee for her final look (Bea, 2026-12-15 10:28 PST, head `abc1234`).\n')
        stale = {'status': 'approved', 'context': {'buildId': 5, 'isExpired': True},
                 'configuration': {'isBlocking': True, 'type': {'displayName': 'Build'}, 'settings': {'displayName': 'EoL'}}}
        pr = {'isDraft': True, 'creationDate': '2026-12-15T10:00:00Z'}

        def run(read):
            with patch.object(team_tick.work_check, '_linked_prs', return_value=[('o', 'p', 'r', 5)]), \
                    patch.object(team_tick.team_downtime, 'read_pr', side_effect=read):
                return self.found(text)
        held = run(lambda *_: (pr, [], [], [stale]))
        self.assertEqual(list(held.values()), ['final look: w0 handed off since 12-15 10:28, held: !5 needs a fresh run '
                                               '(expired): EoL: Ann'])
        self.assertTrue(next(iter(held)).endswith(':held'))
        fresh = run(lambda *_: (pr, [], [], [{**stale, 'context': {'buildId': 5}}]))
        self.assertEqual(list(fresh.values()), ['final look: w0 (Ann) handed off for the final look since 12-15 10:28, '
                                                'no result'])

        def fail(*_):
            raise OSError('timed out')
        self.assertIn('(checks unknown: timed out)', next(iter(run(fail).values())))

    def test_a_stall_flags_once_and_again_only_after_a_new_handoff(self):
        found = {'w0:Handed A': 'final look: w0 ...'}
        new, record = team_tick._flag_once(found, {}, self.NOW, team_tick.FINAL)  # pylint: disable=protected-access
        self.assertEqual(new, ['final look: w0 ...'])
        self.assertEqual(team_tick._flag_once(found, record, self.NOW, team_tick.FINAL)[0], [])  # pylint: disable=protected-access
        self.assertEqual(team_tick._flag_once({'w0:Handed B': 'again'}, record, self.NOW,  # pylint: disable=protected-access
                                              team_tick.FINAL)[0], ['again'])


class TestHandoffLines(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)
    HEAD = 'abc1234def0'
    TABLE = ('## Review coverage\n\n| Box | Check |\n| --- | --- |\n| Site | Pass (Dee @ `{}`/`9999999`) |\n'
             '| Docs | N/A |\n')

    def found(self, text, header=None, pr=None, evaluations=(), threads=(), progress=40, read=None):
        pr = {'creationDate': (self.NOW - timedelta(minutes=progress)).isoformat(), 'isDraft': True,
              'lastMergeSourceCommit': {'commitId': self.HEAD + '1' * 29}, **(pr or {})}
        wips = [('w', {'Owner': 'Ann', **(header or {})}, text)]
        with patch.object(team_tick.team_downtime, 'active_wips', return_value=wips), \
                patch.object(team_tick.work_check, '_linked_prs', return_value=[('o', 'p', 'r', 5)]), \
                patch.object(team_tick.team_downtime, 'read_pr',
                             side_effect=read or (lambda *_: (pr, [], list(threads), list(evaluations)))):
            return team_tick.handoff_lines({Path('work.txt'): 'work'}, None, self.NOW)

    def test_a_green_draft_passing_at_its_head_with_no_handoff_names_its_author(self):
        found, unknown = self.found(self.TABLE.format('abc1234'))
        self.assertEqual(found, {'5:abc1234def': 'handoff: !5 (w) passes every cell at head abc1234def with green '
                                                'checks, idle 0h40m, but has no final-look handoff: Ann'})
        self.assertEqual(unknown, [])

    def test_a_gate_another_head_a_ready_line_or_a_matching_handoff_is_not_flagged(self):
        table = self.TABLE.format('abc1234')
        running = {'status': 'running', 'context': {'buildId': 1},
                   'configuration': {'isBlocking': True, 'type': {'displayName': 'Build'}, 'settings': {}}}
        cases = {'pending gate': self.found(table, evaluations=[running]),
                 'other head': self.found(self.TABLE.format('aaaa000')),
                 'ready': self.found(table + 'Ready for James: 2026-12-15 11:00, head `abc1234`.\n'),
                 'handed off': self.found(table + 'Handed to Lee for her final look (Bea, head `abc1234`).\n'),
                 'open cell': self.found(table.replace('| Docs | N/A |', '| Docs | Fail |')),
                 'waiting on': self.found(table, header={'Waiting on': 'James since 2026-12-15 11:00'}),
                 'published': self.found(table, pr={'isDraft': False}),
                 'not idle yet': self.found(table, progress=10)}
        self.assertEqual({name: found for name, (found, _) in cases.items() if found}, {})
        stale = self.found(table + 'Handed to Lee for her final look (Bea, head `aaaa000`).\n')[0]
        self.assertEqual(list(stale), ['5:abc1234def'])

    def test_a_failed_read_is_unknown(self):
        def fail(*_):
            raise OSError('timed out')
        self.assertEqual(self.found(self.TABLE.format('abc1234'), read=fail), ({}, ['handoff: unknown: !5: timed out']))


class _Clock(datetime):
    moment = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.moment


class TestMain(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(team_tick.team_watchdog, 'state_dir', return_value=self.folder))
        self.enterContext(patch.object(team_tick.app_bridge, 'github_command', return_value='github'))
        self.enterContext(patch.object(team_tick, 'tick', return_value=['check: delta: drift']))
        self.enterContext(patch.object(team, 'roster', return_value=['delta']))
        self.enterContext(patch.object(team_tick.work_check, 'configured', return_value={}))
        self.enterContext(patch.object(team, 'members', return_value={'delta': {'name': 'Delta', 'scheduled': True}}))
        self.enterContext(patch.object(team, 'live_survey', return_value={'members': {'delta': {'row': {'id': 'run-1'}}}}))
        self.enterContext(patch.dict(team_tick.os.environ, {team_tick.RUNNER_ENV: 'run-1'}))
        self.enterContext(patch.object(team_tick, 'hourly_line', return_value='hourly: downtime worst: a'))
        self.order = self.enterContext(patch.object(team_tick.team_order, 'lines_for_tick', return_value=[]))
        self.enterContext(patch.object(team_tick.team_box, 'tick_lines', return_value=[]))
        self.james = self.enterContext(patch.object(team_tick, 'james_lines', return_value=({}, set(), [], None)))
        self.enterContext(patch.object(team_tick, 'final_look_lines', return_value={}))
        self.handoffs = self.enterContext(patch.object(team_tick, 'handoff_lines', return_value=({}, [])))
        self.enterContext(patch.object(team_tick, 'datetime', _Clock))
        _Clock.moment = NOW.astimezone().replace(minute=50)

    def run_tick(self, *arguments):
        with redirect_stdout(io.StringIO()) as out:
            status = team_tick.main({'delta': {}}, {'state': 's.md', 'presence': 'delta'}, [], {}, str,
                                    arguments)
        return status, out.getvalue()

    def test_only_the_scheduled_members_live_session_consumes_the_scheduled_tick(self):
        with patch.dict(team_tick.os.environ, {team_tick.RUNNER_ENV: 'old-host'}):
            status, out = self.run_tick('--new')
        self.assertEqual((status, out), (1, "tick: refused, nothing consumed: session old-host is not delta's live "
                                            'session run-1\n'))
        self.assertFalse((self.folder / 'tick.json').exists())
        self.assertEqual(self.run_tick('--new'), (1, 'check: delta: drift\nhourly: downtime worst: a\n'))
        with patch.dict(team_tick.os.environ, {team_tick.RUNNER_ENV: 'old-host'}):
            self.assertEqual(self.run_tick('--new')[0], 1)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        lines = team_tick.team_watchdog.refusals(_Clock.moment)
        self.assertEqual(len(lines), 1)
        self.assertIn('2 scheduled tick(s) refused in the last hour', lines[0])
        self.assertIn('from session old-host', lines[0])
        with patch.dict(team_tick.os.environ, {}, clear=True):
            self.assertIn('(COPILOT_AGENT_SESSION_ID is unset)', self.run_tick('--new')[1])
        self.assertEqual(self.run_tick(), (1, 'check: delta: drift\n'))

    def test_with_the_keepalive_only_its_run_consumes_the_scheduled_tick(self):
        self.assertIn('only with ai.teamTick keepalive', team_tick.run(
            {'delta': {}}, {'state': 's.md', 'presence': 'delta'}, [], {}, str, True, team_tick.KEEPALIVE)[0][0])
        options = {'state': 's.md', 'presence': 'delta', 'keepalive': True}
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(team_tick.main({'delta': {}}, options, [], {}, str, ['--new']), 1)
        self.assertIn('the keepalive runs the scheduled tick (ai.teamTick keepalive); stop the 5-minute automation in '
                      'session run-1', out.getvalue())
        self.assertFalse((self.folder / 'tick.json').exists())
        self.assertEqual(team_tick.run({'delta': {}}, options, [], {}, str, True, team_tick.KEEPALIVE)[0],
                         ['check: delta: drift', 'hourly: downtime worst: a'])
        self.assertTrue((self.folder / 'tick.json').exists())

    def test_a_missing_handoff_flags_once_per_head_and_again_after_it_clears(self):
        self.handoffs.return_value = ({'5:abc': 'handoff: !5 ...'}, [])
        self.assertIn('handoff: !5 ...', self.run_tick('--new')[1])
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        self.handoffs.return_value = ({}, [])
        _Clock.moment += timedelta(minutes=5)
        self.run_tick('--new')
        self.handoffs.return_value = ({'5:abc': 'handoff: !5 ...'}, [])
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new')[1], 'handoff: !5 ...\n')

    def test_the_review_order_check_joins_the_hourly_pass(self):
        self.order.return_value = ['order: gated waits on James since 2026-12-16 09:00 but the Review order misses it']
        self.assertEqual(self.run_tick('--new')[1], 'check: delta: drift\nhourly: downtime worst: a\n'
                                                    'order: gated waits on James since 2026-12-16 09:00 but the '
                                                    'Review order misses it\n')
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))

    def test_a_manual_run_records_nothing_so_the_scheduled_one_still_wakes(self):
        self.assertEqual(self.run_tick(), (1, 'check: delta: drift\n'))
        self.assertFalse((self.folder / 'tick.json').exists())
        self.assertEqual(self.run_tick('--new'), (1, 'check: delta: drift\nhourly: downtime worst: a\n'))
        self.assertEqual(self.run_tick('--new'), (0, ''))

    def test_the_hourly_line_prints_once_in_each_clock_hour_even_when_unchanged(self):
        self.assertEqual(self.run_tick('--new')[1], 'check: delta: drift\nhourly: downtime worst: a\n')
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        _Clock.moment += timedelta(minutes=10)
        self.assertEqual(self.run_tick('--new'), (1, 'hourly: downtime worst: a\n'))
        _Clock.moment += timedelta(minutes=50)
        self.assertEqual(self.run_tick('--new'), (1, 'check: delta: drift\n'))
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (1, 'hourly: downtime worst: a\n'))

    def test_the_hourly_metrics_line_follows_the_downtime_line(self):
        with redirect_stdout(io.StringIO()) as out:
            team_tick.main({'delta': {}}, {'state': 's.md', 'presence': 'delta'}, [], {}, str, ['--new'],
                           metrics=lambda now: ['corrections 12-16 3', 'goals P1-P2 2: 2 confirmed'])
        self.assertEqual(out.getvalue(), 'check: delta: drift\nhourly: downtime worst: a\n'
                                         'hourly: metrics: corrections 12-16 3; goals P1-P2 2: 2 confirmed\n')

    def test_a_james_thread_flags_once_while_open_and_again_after_it_reopens(self):
        thread = {'1:7': 'james: new thread 7 on !1 for Ann (x): Why here?'}
        _Clock.moment = NOW.astimezone().replace(minute=10)
        self.james.return_value = (thread, set(), [], None)
        self.assertIn('james: new thread 7', self.run_tick()[1])
        self.assertIn('james: new thread 7', self.run_tick('--new')[1])
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        self.james.return_value = ({}, {1}, ['james: unknown: !1: could not read PR 1'], None)
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new')[1], 'james: unknown: !1: could not read PR 1\n')
        self.james.return_value = (thread, set(), [], None)
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        self.james.return_value = ({}, set(), [], None)
        _Clock.moment += timedelta(minutes=1)
        self.run_tick('--new')
        self.james.return_value = (thread, set(), [], None)
        _Clock.moment += timedelta(minutes=1)
        self.assertEqual(self.run_tick('--new'), (1, 'james: new thread 7 on !1 for Ann (x): Why here?\n'))


if __name__ == '__main__':
    unittest.main()
