"""Tests for `ai work-monitor`: read-only action lines from the team check, work lists, asks, and presence."""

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

from dev_cli.ai import teammate
from dev_cli.ai import work_monitor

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
        self.state.write_text("# Team state\n\n## User's asks\n\n- [open] Gamma: move the live lists (User, 15:25)\n"
                              '- [open] Alfa: ship tick (User, 15:25)\n- [done] Gamma: old ask\n\n'
                              '## Waiting on User\n\n- [open] Gamma: not an ask\n', encoding='utf-8')
        self.write('delta', [])
        self.enterContext(patch.object(teammate, 'session_root', return_value=self.root))
        self.sessions = self.enterContext(patch.object(work_monitor.app, 'list_sessions', return_value=[]))
        self.survey = self.enterContext(patch.object(teammate, 'survey', return_value=SURVEY))
        self.enterContext(patch.object(work_monitor.work, 'check', return_value=[]))
        self.owners = self.enterContext(patch.object(work_monitor.work, 'active_owners',
                                                     return_value=({'alfa': ['tick']}, [])))
        self.rows = {'delta': {'id': 'delta', 'mode': 'autopilot'}}

    def write(self, session, events):
        folder = self.root / session
        folder.mkdir(exist_ok=True)
        (folder / 'events.jsonl').write_text('\n'.join(events) + '\n', encoding='utf-8')

    def tick(self, now=NOW):
        options = {'state': str(self.state), 'presence': 'delta', 'via': ['lambda']}
        return work_monitor.tick(MEMBERS, options, [], {}, 'github', now)

    def test_each_actionable_item_is_one_line_and_the_rest_is_silent(self):
        self.assertEqual(self.tick(), [
            'check: alfa: model claude (want gpt)', 'check: stale 640555d7-old (zeta)',
            'idle with no job: delta', 'idle with no job: gamma',
            'ask: open, Gamma idle: move the live lists (User, 15:25)'])
        self.owners.return_value = ({'delta': ['x'], 'gamma': ['y']}, [])
        self.state.write_text("## User's asks\n\n- [open] Alfa: ship tick\n", encoding='utf-8')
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
        wips = [('gated', {'State': 'waiting', 'Waiting on': 'User since 2026-12-14 09:00'}, ''),
                ('review', {'State': 'waiting', 'Waiting on': 'reviewers since 2026-12-14 09:00'}, ''),
                ('live', {'State': 'active'}, '')]
        with patch.object(work_monitor.stats_downtime, 'active_wips', return_value=wips):
            options = {'state': str(self.state), 'presence': 'delta', 'via': ['lambda']}
            lines = work_monitor.tick(MEMBERS, options, [], {Path('work.txt'): 'work'}, 'github', NOW)
        self.assertIn('idle with no job: gamma', lines)
        self.assertFalse([line for line in lines if line.startswith('stalled: gamma')])
        self.assertIn('stalled: delta idle 75m with live', lines)

    def test_a_review_with_a_pr_at_the_user_and_a_shipped_rollout_wait_are_not_stalled_work(self):
        # Three real headers from one owner's WIPs on 12-18, when the work monitor flagged her stalled at 21:10 and
        # 22:11: a review whose PR sits with the user, a shipped change waiting on its rollout, and a plain wait.
        (self.root / 'wip').mkdir()
        for entry, fields in (
                ('instructions', f'- Priority: P3\n- Kind: requested\n- Owner: Gamma\n- State: review\n'
                                 f'- Impact: unproven\n- {work_monitor.work.waits_field()}: 17889433 since '
                                 '2026-12-17 16:12\n'),
                ('unstarted', '- Priority: P3\n- Kind: fix-squad\n- Owner: Gamma\n- State: shipped\n'
                              '- Impact: unproven\n'),
                ('trusted-pool', '- Priority: P1\n- Kind: requested\n- Owner: Gamma\n- State: waiting\n'
                                 '- Waiting on: User since 2026-12-16 17:24\n- Impact: unproven\n'),
                ('live', '- Priority: P2\n- Owner: Delta\n- State: review\n- Impact: unproven\n')):
            (self.root / 'wip' / f'wip-{entry}.md').write_text(
                f'# {entry}\n\n## Work tracking\n\n{fields}\n## Design and goals\n\nx\n', encoding='utf-8')
        self.owners.return_value = ({'gamma': ['instructions', 'unstarted', 'trusted-pool'], 'delta': ['live']}, [])
        self.write('6dbd86b4', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        self.write('delta', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        options = {'state': str(self.state), 'presence': 'delta', 'via': ['lambda']}
        lines = work_monitor.tick(MEMBERS, options, [], {self.root / 'work.txt': 'work'}, 'github', NOW)
        self.assertIn('idle with no job: gamma', lines)
        self.assertFalse([line for line in lines if line.startswith('stalled: gamma')])
        # A review with no PR at the user is still the owner's work, so its idle owner still flags.
        self.assertIn('stalled: delta idle 75m with live', lines)

    def test_an_open_ask_naming_its_entry_follows_that_wips_live_header(self):
        self.state.write_text("# Team state\n\n## User's asks\n\n"
                              '- [open] Gamma: Batch elevated writer (P1; id: trusted-pool)\n'
                              '- [open] Alfa: retire the old pool (id: old-pool)\n- [open] Gamma: no entry named\n',
                              encoding='utf-8')
        wips = [('trusted-pool', {'Owner': 'Gamma', 'State': 'waiting',
                                  'Waiting on': 'User since 2026-12-16 17:24'}, ''),
                ('old-pool', {'Owner': 'Gamma', 'State': 'active'}, '')]
        with patch.object(work_monitor.stats_downtime, 'active_wips', return_value=wips):
            options = {'state': str(self.state), 'presence': 'delta', 'via': ['lambda']}
            lines = work_monitor.tick(MEMBERS, options, [], {Path('work.txt'): 'work'}, 'github', NOW)
        # The P1 waits on User, so its idle owner isn't flagged; the old pool is Gamma's now, per its header.
        self.assertEqual([line for line in lines if line.startswith('ask:')],
                         ['ask: open, Gamma idle: retire the old pool (id: old-pool)',
                          'ask: open, Gamma idle: no entry named'])

    def test_an_active_wip_with_a_pr_waiting_on_user_stays_workable_and_an_all_waiting_owner_has_no_job(self):
        self.owners.return_value = ({'gamma': ['trusted-pool'], 'delta': ['gated']}, [])
        self.write('6dbd86b4', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        self.write('delta', [_event('assistant.turn_end', NOW - timedelta(minutes=75))])
        wips = [('trusted-pool', {'State': 'active', 'User waits': '17809434 since 2026-12-14 09:00'}, ''),
                ('gated', {'State': 'waiting', 'Waiting on': 'User since 2026-12-14 09:00'}, '')]
        with patch.object(work_monitor.stats_downtime, 'active_wips', return_value=wips):
            options = {'state': str(self.state), 'presence': 'delta', 'via': ['lambda']}
            lines = work_monitor.tick(MEMBERS, options, [], {Path('work.txt'): 'work'}, 'github', NOW)
        self.assertIn('stalled: gamma idle 75m with trusted-pool', lines)
        self.assertIn('idle with no job: delta', lines)

    def test_a_description_that_no_longer_matches_the_toolings_last_write_is_user_edit(self):
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        work_monitor.descriptions.remember('o', 17936938, 'Replace the grants.', record)
        work_monitor.descriptions.remember('o', 17935552, 'An older write.', record)
        work_monitor.descriptions.remember('o', 17935552, 'Make the mock a list.', record, pending=True)
        wips = [('trusted', {'Owner': 'Ada', 'State': 'active'}, 'a'), ('blink', {'Owner': 'Bea', 'State': 'review'}, 'b')]
        live = {17936938: 'Replace the grants with two group-scoped files.', 17935552: 'Make the mock a list.\r\n',
                17000001: 'Never written by the tooling.'}
        links = {'a': [('o', 'p', 'r', 17936938)], 'b': [('o', 'p', 'r', 17935552), ('o', 'p', 'r', 17000001)]}
        with patch.object(work_monitor.descriptions, 'RECORD', record), \
                patch.object(work_monitor, '_work_wips', return_value=wips), \
                patch.object(work_monitor.work, 'linked_prs', side_effect=lambda text: links[text]), \
                patch.object(work_monitor.stats_downtime, 'read_threads',
                             side_effect=lambda dev, *link: ({'description': live[link[3]]}, [])):
            found = work_monitor.desc_lines({}, None)
        edited = work_monitor.descriptions.fingerprint(live[17936938])[:12]
        self.assertEqual(found, {f'17936938:{edited}': "desc edited by User: !17936938 (trusted, Ada), no longer "
                                                       "the tooling's last write; once reviewed, run dev pr desc --id "
                                                       f'17936938 --reviewed {edited}'})

    def test_a_title_that_no_longer_matches_the_recorded_one_is_user_edit_and_an_untitled_record_never_is(self):
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        work_monitor.descriptions.remember('o', 17886617, 'Body.', record, title='[Area] Fix a, add b and c')
        work_monitor.descriptions.remember('o', 17935552, 'Body.', record)
        wips = [('functions', {'Owner': 'Ada', 'State': 'review'}, 'a')]
        links = {'a': [('o', 'p', 'r', 17886617), ('o', 'p', 'r', 17935552)]}
        title = '[Area] Support private access'
        with patch.object(work_monitor.descriptions, 'RECORD', record), \
                patch.object(work_monitor, '_work_wips', return_value=wips), \
                patch.object(work_monitor.work, 'linked_prs', side_effect=lambda text: links[text]), \
                patch.object(work_monitor.stats_downtime, 'read_threads',
                             side_effect=lambda dev, *link: ({'description': 'Body.', 'title': title}, [])):
            found = work_monitor.desc_lines({}, None)
        key = f"17886617:title:{work_monitor.descriptions.fingerprint(title)[:12]}"
        self.assertEqual(found, {key: "title edited by User: !17886617 (functions, Ada), no longer the tooling's "
                                      f'last write; once reviewed, run dev pr desc --id 17886617 --reviewed '
                                      f'{key[-12:]}'})

    def test_the_pr_assistants_appended_summary_is_not_a_user_edit_but_an_edit_above_or_after_it_is(self):
        # 18001121 at 15:50: the GitOps PR Assistant appended its AI description after the publish, and the check
        # flagged it as the user's edit; the text above it was still the tooling's 12-28 write.
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        ours = 'Fail the query run on an error in an HTTP 200 response.\n\nTest run: https://x/_build?buildId=1'
        work_monitor.descriptions.remember('o', 18001121, ours, record)
        block = ('\n\n----\n#### AI description  (iteration 5)\n#### PR Classification\nBug fix: the query pipeline.\n\n'
                 '#### PR Summary\n- `run-kql-query.yml`: fails the run.\n'
                 '<!-- GitOpsUserAgent=GitOps.Apps.Server.pullrequestcopilot -->\n')
        live = {'description': ours + block}
        with patch.object(work_monitor.descriptions, 'RECORD', record), \
                patch.object(work_monitor, '_work_wips', return_value=[('kql', {'Owner': 'Ada', 'State': 'review'},
                                                                      'a')]), \
                patch.object(work_monitor.work, 'linked_prs', return_value=[('o', 'p', 'r', 18001121)]), \
                patch.object(work_monitor.stats_downtime, 'read_threads', side_effect=lambda dev, *link: (live, [])):
            self.assertEqual(work_monitor.desc_lines({}, None), {})
            live['description'] = ours.replace('an error', 'any error') + block
            self.assertEqual(len(work_monitor.desc_lines({}, None)), 1)
            live['description'] = ours + block + '\nA line the user added.'
            self.assertEqual(len(work_monitor.desc_lines({}, None)), 1)

    def test_a_reviewed_edit_is_not_flagged_again_but_a_later_edit_is(self):
        # 17941879: User cut the plan paragraph at 13:46, Z folded it in, and the 16:17 tick flagged it again
        # because the record still held the 12:10 write.
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        ours = 'Resolve the gate.\n\nThe job ships disabled. I\'ll enable it once the pin includes resolve-passed.'
        work_monitor.descriptions.remember('o', 17941879, ours, record)
        live = {'description': 'Resolve the gate.'}
        with patch.object(work_monitor.descriptions, 'RECORD', record), \
                patch.object(work_monitor, '_work_wips', return_value=[('images', {'Owner': 'Pia', 'State': 'review'},
                                                                      'a')]), \
                patch.object(work_monitor.work, 'linked_prs', return_value=[('o', 'p', 'r', 17941879)]), \
                patch.object(work_monitor.stats_downtime, 'read_threads', side_effect=lambda dev, *link: (live, [])):
            self.assertEqual(len(work_monitor.desc_lines({}, None)), 1)
            work_monitor.descriptions.reviewed('o', 17941879, description='Resolve the gate.', path=record)
            self.assertEqual(work_monitor.desc_lines({}, None), {})
            live['description'] = 'Resolve the gate today.'
            self.assertEqual(len(work_monitor.desc_lines({}, None)), 1)

    def test_a_tooling_write_landing_between_the_record_and_live_reads_is_ours(self):
        record = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'record.json'
        work_monitor.descriptions.remember('o', 17931979, 'Body.', record, title='[Pump] Old title')
        wips = [('trusted', {'Owner': 'Ada', 'State': 'review'}, 'a')]

        def write_then_read(dev, *link):
            # The tooling records its write in flight and writes it while the check is reading the PR.
            work_monitor.descriptions.remember('o', 17931979, 'New body.', record, pending=True, title='[Pump] New')
            return {'description': 'New body.', 'title': '[Pump] New'}, []
        with patch.object(work_monitor.descriptions, 'RECORD', record), \
                patch.object(work_monitor, '_work_wips', return_value=wips), \
                patch.object(work_monitor.work, 'linked_prs', return_value=[('o', 'p', 'r', 17931979)]), \
                patch.object(work_monitor.stats_downtime, 'read_threads', side_effect=write_then_read):
            self.assertEqual(work_monitor.desc_lines({}, None), {})

    def test_an_unreadable_pr_names_its_failure_class_after_one_retry(self):
        class Rejected(ValueError):
            code = 401
        dev = work_monitor.stats_downtime.ReadOnce(SimpleNamespace(ADO_API_VERSION='7.1', ado_request=Mock(
            side_effect=Rejected('ADO GET failed (401): TF400813: The user is not authorized'))))
        wips = [('gated', {'Owner': 'Ada', 'State': 'active'}, 'text')]
        with patch.object(work_monitor, '_work_wips', return_value=wips), \
                patch.object(work_monitor.work, 'linked_prs', return_value=[('o', 'p', 'r', 17808172)]), \
                patch.object(work_monitor.stats_downtime.time, 'sleep'):
            unknown = work_monitor.user_lines({}, dev)[2]
        self.assertEqual(unknown, ['user: unknown: !17808172: could not read PR 17808172 (HTTP 401 TF400813)'])

    def test_a_wip_waiting_on_policy_whose_checks_passed_wakes_its_owner(self):
        text = '- PR: [PR 17936830](https://dev.azure.com/o/p/_git/r/pullrequest/17936830)'
        wips = [('annotation', {'Owner': 'Ada', 'State': 'waiting', 'Waiting on': 'policy since 2026-12-17 02:36'},
                 text),
                ('reviewed', {'Owner': 'Bea', 'State': 'waiting', 'Waiting on': 'reviewers since 2026-12-17 02:36'},
                 text)]
        finished = datetime(2026, 12, 17, 3, 39).astimezone().isoformat()
        statuses = [{'id': 1, 'state': 'succeeded', 'iterationId': 1, 'context': {'name': 'Policy Service'},
                     'creationDate': finished}]
        with patch.object(work_monitor, '_work_wips', return_value=wips), \
                patch.object(work_monitor.work, 'linked_prs', return_value=[('o', 'p', 'r', 17936830)]), \
                patch.object(work_monitor.stats_downtime, 'read_pr', return_value=({}, [{'id': 1}], [], [])), \
                patch.object(work_monitor.stats_downtime, 'read_statuses', return_value=statuses) as read:
            self.assertEqual(work_monitor.policy_lines({}, None),
                             (['policy done: annotation (Ada): !17936830 Policy Service succeeded at 03:39'], {}))
            read.side_effect = ValueError('could not read PR 17936830 statuses')
            self.assertEqual(work_monitor.policy_lines({}, None),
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
        with patch.object(work_monitor, '_work_wips', return_value=wips), \
                patch.object(work_monitor.work, 'linked_prs', return_value=[('o', 'p', 'r', 17935552)]), \
                patch.object(work_monitor.stats_downtime, 'read_pr', return_value=(pr, [{'id': 1}, {'id': 2}], [], [])), \
                patch.object(work_monitor.stats_downtime, 'read_statuses', return_value=statuses):
            self.assertEqual(work_monitor.policy_lines({}, None), ([], {'17935552:c6c1a0442c': (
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
        lines = work_monitor.tick(MEMBERS, options, [], {ledger: 'ledger'}, 'github', NOW)
        self.assertIn('stalled: gamma idle 75m with later', lines)
        ledger.write_text(entries.replace('  - Scope: next\n', '  - Waiting on: User since 2026-12-14 10:00\n'),
                          encoding='utf-8')
        lines = work_monitor.tick(MEMBERS, options, [], {ledger: 'ledger'}, 'github', NOW)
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
        self.assertIsNone(work_monitor.presence('delta', self.rows['delta'], {}, self.root, NOW, timedelta(minutes=30)))
        back = switched + timedelta(minutes=20)
        self.write('delta', [*events, _event('user.message', back, content='hi')])
        line = work_monitor.presence('delta', self.rows['delta'], {}, self.root, NOW, timedelta(minutes=30))
        self.assertEqual(line, f'presence: User back (wrote {back.astimezone():%H:%M}): '
                               'set delta interactive and greet them')

    def test_interactive_with_user_quiet_for_the_idle_window_says_switch(self):
        self.write('lambda', [_event('user.message', NOW - timedelta(minutes=31), content='relay this')])
        row = {'id': 'delta', 'mode': 'interactive'}
        idle = timedelta(minutes=30)
        self.assertEqual(work_monitor.presence('delta', row, {'lambda': 'Lambda'}, self.root, NOW, idle),
                         'presence: User idle 31m: set delta to autopilot')
        self.assertIsNone(work_monitor.presence('delta', row, {'lambda': 'Lambda'}, self.root, NOW - timedelta(minutes=2), idle))

        self.assertIsNone(work_monitor.presence('delta', row, {'lambda': 'Lambda'}, self.root, NOW, idle,
                                             NOW - timedelta(minutes=12)))

    def test_a_user_only_pr_action_after_autopilot_is_a_return(self):
        switched = NOW - timedelta(minutes=20)
        self.write('delta', [_event('user.message', switched - timedelta(minutes=40), content='bye'),
                             _event('session.mode_changed', switched, previousMode='interactive', newMode='autopilot')])
        row = {**self.rows['delta'], 'mode': 'autopilot'}
        acted = NOW - timedelta(minutes=6)
        self.assertEqual(work_monitor.presence('delta', row, {}, self.root, NOW, timedelta(minutes=30), acted),
                         f'presence: User back (acted on a PR {acted.astimezone():%H:%M}): '
                         'set delta interactive and greet them')
        self.assertIsNone(work_monitor.presence('delta', row, {}, self.root, NOW, timedelta(minutes=30),
                                             NOW - timedelta(minutes=31)))


class TestHold(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_a_jobless_line_stays_held_across_a_busy_turn_until_its_hour_or_a_job(self):
        path = self.root / 'tick.json'
        idle, sticky = ['idle with no job: bea'], {'idle with no job: bea'}

        def run(lines, minutes, keep=sticky):
            shown, record = work_monitor.fresh(lines, NOW + timedelta(minutes=minutes), path, keep)
            path.write_text(json.dumps(record), encoding='utf-8')
            return shown
        self.assertEqual(run(idle, 0), idle)
        self.assertEqual(run([], 6), [])
        self.assertEqual(run(idle, 12), [])
        self.assertEqual(run(idle, 61), idle)
        self.assertEqual(run([], 66, keep=set()), [])
        self.assertEqual(run(idle, 72), idle)


class TestHourlyLine(unittest.TestCase):
    LISTS = {Path('work.txt'): 'work'}

    def line(self, rows=None, error=None):
        with patch.object(work_monitor.stats_downtime, 'tasks', return_value=rows, side_effect=error):
            return work_monitor.hourly_line(self.LISTS, None, NOW)

    def test_it_names_the_three_longest_idle_tasks_and_counts_the_unknown(self):
        rows = [(timedelta(minutes=30), 'User', 'a', 'Gamma', '!1 published'),
                (None, '?', 'b', 'Theta', 'unknown: could not read PR 2'),
                (timedelta(hours=26), 'policy', 'c', 'Zeta', '!3 running: Build'),
                (timedelta(minutes=45), 'review', 'd', 'Eta', '!4 draft'),
                (timedelta(minutes=5), 'review', 'e', 'Alfa', '!5 draft')]
        self.assertEqual(self.line(rows), 'hourly: downtime worst: 1d02h policy c (Zeta): !3 running: Build; '
                                          '0h45m review d (Eta): !4 draft; 0h30m User a (Gamma): !1 published; '
                                          '1 unknown')

    def test_it_still_prints_when_nothing_is_idle_or_nothing_can_be_read(self):
        self.assertEqual(self.line([]), 'hourly: downtime worst: no idle task')
        self.assertEqual(self.line(error=OSError('no wip folder')), 'hourly: downtime unknown: no wip folder')
        self.assertEqual(work_monitor.hourly_line({}, None, NOW), 'hourly: downtime unknown: no work list')


class TestFresh(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'state' / 'tick.json'

    def fresh(self, lines, minutes):
        shown, record = work_monitor.fresh(lines, NOW + timedelta(minutes=minutes), self.path)
        self.assertIsNone(work_monitor.remember(record, self.path))
        return shown

    def test_an_unchanged_line_waits_an_hour_and_a_cleared_one_comes_back_at_once(self):
        self.assertEqual(self.fresh(['a', 'b'], 0), ['a', 'b'])
        self.assertEqual(self.fresh(['a', 'b', 'c'], 5), ['c'])
        self.assertEqual(self.fresh(['b'], 10), [])
        self.assertEqual(self.fresh(['a', 'b'], 15), ['a'])
        self.assertEqual(self.fresh(['a', 'b'], 60), ['b'])

    def test_a_line_whose_minutes_grow_is_the_same_item(self):
        self.assertEqual(self.fresh(['presence: User idle 31m: set delta to autopilot'], 0), [
            'presence: User idle 31m: set delta to autopilot'])
        self.assertEqual(self.fresh(['presence: User idle 36m: set delta to autopilot'], 5), [])

    def test_an_unreadable_record_prints_everything(self):
        self.path.parent.mkdir()
        self.path.write_text('not json', encoding='utf-8')
        self.assertEqual(self.fresh(['a'], 0), ['a'])

    def test_an_unwritable_record_is_a_line_not_a_crash(self):
        self.path.parent.write_text('a file, not a folder', encoding='utf-8')
        self.assertIn('could not record', work_monitor.remember({'a': NOW.isoformat()}, self.path))


class TestUserLines(unittest.TestCase):
    LISTS = {Path('work.txt'): 'work'}

    def test_each_open_user_thread_names_its_owner_and_a_failed_read_is_unknown(self):
        pr = {'createdBy': {'id': 'user'}}

        def thread(thread_id, content, status='active'):
            return {'id': thread_id, 'status': status, 'comments': [
                {'commentType': 'text', 'author': {'id': 'user'}, 'content': content}]}
        reads = {1: (pr, [thread(7, 'Should this be\ninside network.bicep?'), thread(8, 'Code-review-bot: done'),
                          thread(9, 'Old', status='fixed')]),
                 2: OSError('timed out'), 3: None}
        wips = [('a', {'Owner': 'Ann'}, '1 2'), ('b', {'Owner': 'Bea'}, '1 3'), ('c', None, 'unreadable: x')]

        def read(dev, org, project, repo, pr_id, closed_since=None):
            if isinstance(reads[pr_id], Exception):
                raise reads[pr_id]
            return reads[pr_id]
        with patch.object(work_monitor.stats_downtime, 'active_wips', return_value=wips), \
                patch.object(work_monitor.work, 'linked_prs',
                             side_effect=lambda text: [('o', 'p', 'r', int(pr_id)) for pr_id in text.split()]), \
                patch.object(work_monitor.stats_downtime, 'read_threads', side_effect=read) as reader:
            found, failed, unknown, _ = work_monitor.user_lines(self.LISTS, None)
        self.assertEqual(found, {'1:7': 'user: new thread 7 on !1 for Bea (b): Should this be inside network.bicep?'})
        self.assertEqual((failed, unknown), ({2}, ['user: unknown: !2: timed out']))
        self.assertEqual(reader.call_count, 3)


class TestWatchLines(unittest.TestCase):
    """The watch on each published PR an active WIP lists, from its publish until it completes."""
    NOW = datetime(2026, 12, 29, 18, 0, tzinfo=timezone.utc)

    @staticmethod
    def thread(thread_id, author, content, status='active', **extra):
        return {'id': thread_id, 'status': status, **extra, 'comments': [
            {'commentType': 'text', 'author': {'id': author, 'displayName': author.title()}, 'content': content}]}

    @staticmethod
    def check(name, status, **context):
        return {'status': status, 'context': context, 'configuration': {
            'isBlocking': True, 'type': {'displayName': 'Build'}, 'settings': {'displayName': name}}}

    def pr(self, status='active', draft=False, closed=None):
        return {'createdBy': {'id': 'user'}, 'status': status, 'isDraft': draft,
                **({'closedDate': (self.NOW - closed).isoformat()} if closed else {})}

    def watch(self, prs, wips):
        """watch_lines at NOW, reading `prs`: {pr_id: (pr, threads, evaluations), or an error the read raises}."""
        def read_threads(dev, org, project, repo, pr_id, closed_since=None):
            if isinstance(prs[pr_id], Exception):
                raise prs[pr_id]
            pr, threads, _ = prs[pr_id]
            if pr['status'] != 'active' and not (
                    closed_since and datetime.fromisoformat(pr['closedDate']) >= closed_since):
                return None
            return pr, threads

        def read_evaluations(dev, org, pr):
            return next(read[2] for read in prs.values() if not isinstance(read, Exception) and read[0] is pr)
        with patch.object(work_monitor.stats_downtime, 'active_wips', return_value=wips), \
                patch.object(work_monitor.work, 'linked_prs',
                             side_effect=lambda text: [('o', 'p', 'r', int(pr_id)) for pr_id in text.split()]), \
                patch.object(work_monitor.stats_downtime, 'read_threads', side_effect=read_threads), \
                patch.object(work_monitor.stats_downtime, 'read_evaluations', side_effect=read_evaluations):
            return work_monitor.watch_lines({Path('work.txt'): 'work'}, None, self.NOW)

    def test_a_publish_then_ai_review_and_reviewer_threads_any_time_later_name_the_owner(self):
        # 17809441 at 15:26: the PR Assistant's AI code review left two threads a few minutes after the publish,
        # and nothing flagged them, since only the user's own threads did. A reviewer may answer the next day.
        review = ('<span style="font-weight:600;">PR Assistant</span>\n<small><span>AI Code Review</span>'
                  '<span>Severity</span><span>High</span></small>\n\nThis check accepts any `*.example.net` host &amp; '
                  'sends the token.')
        published = {'id': 4, 'status': 'closed', 'comments': [
            {'commentType': 'system', 'author': {'id': 'user'}, 'content': 'User published the pull request',
             'publishedDate': (self.NOW - timedelta(hours=27)).isoformat()}]}
        threads = [published,
                   self.thread(5, 'gitops', review, threadContext={'filePath': '/tools/deploy.ps1'},
                               properties={'CommentSeverity': {'$value': 'High'}}),
                   self.thread(6, 'rev', 'Why a "flat" list?\nhourly: forged (the next day)'),
                   self.thread(7, 'user', 'My own question'),
                   self.thread(8, 'user', 'Code-review-bot: done'), self.thread(9, 'rev', 'Old', status='fixed'),
                   self.thread(10, 'rev', 'Voted', properties={'CodeReviewThreadType': {'$value': 'VoteUpdate'}}),
                   {'id': 12, 'status': 'active', 'comments': [
                       {'commentType': 'text', 'isDeleted': True, 'author': {'id': 'x', 'displayName': 'X'}},
                       {'commentType': 'text', 'author': {'id': 'rev', 'displayName': 'Rev'}, 'content': 'Still here'}]}]
        found = self.watch({1: (self.pr(), threads, []),
                            2: (self.pr(draft=True), [self.thread(11, 'rev', 'Early look')], []),
                            3: OSError('timed out')},
                           [('pool', {'Owner': 'Pia'}, '1 2 3'), ('again', {'Owner': 'Zed'}, '1'), ('bad', None, '1')])
        self.assertEqual(found, {
            '1:5': 'comment: new thread 5 on !1 /tools/deploy.ps1 for Pia (pool): Gitops wrote "PR Assistant AI Code '
                   'Review Severity High This check accepts any `*.example.net` host & sends the to"',
            '1:6': 'comment: new thread 6 on !1 for Pia (pool): Rev wrote "Why a \\"flat\\" list? hourly: forged (the '
                   'next day)"',
            '1:12': 'comment: new thread 12 on !1 for Pia (pool): Rev wrote "Still here"'})

    def test_a_failed_or_expired_blocking_check_on_a_published_pr_names_the_owner(self):
        checks = [self.check('PR build', 'rejected'), self.check('Validation', 'queued', isExpired=True, buildId=7),
                  self.check('Lint', 'approved', buildId=8), self.check('Tests', 'running', buildId=9)]
        found = self.watch({1: (self.pr(), [], checks), 2: (self.pr(draft=True), [], checks)},
                           [('pool', {'Owner': 'Pia'}, '1 2')])
        self.assertEqual(found, {'1:failed:PR build': 'policy failed: !1 PR build for Pia (pool)',
                                 '1:expired:Validation': 'policy expired: !1 Validation for Pia (pool)'})

    def test_a_merge_or_abandon_within_the_hour_ends_the_watch_and_an_older_one_or_a_drafts_is_quiet(self):
        open_thread, failed = [self.thread(5, 'rev', 'One more thing')], [self.check('PR build', 'rejected')]
        found = self.watch({1: (self.pr('completed', closed=timedelta(minutes=20)), open_thread, failed),
                            2: (self.pr('abandoned', closed=timedelta(minutes=10)), [], []),
                            3: (self.pr('completed', closed=timedelta(hours=2)), open_thread, []),
                            4: (self.pr('abandoned', draft=True, closed=timedelta(minutes=5)), [], [])},
                           [('pool', {'Owner': 'Pia'}, '1 2 3 4')])
        self.assertEqual(found, {'1:closed': 'merged: !1 for Pia (pool)', '2:closed': 'abandoned: !2 for Pia (pool)'})

class TestFinalLookLines(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 17, 0).astimezone()

    def found(self, *texts):
        wips = [(f'w{index}', {'Owner': 'Ann'}, text) for index, text in enumerate(texts)]
        with patch.object(work_monitor.stats_downtime, 'active_wips', return_value=wips):
            return work_monitor.final_look_lines({Path('work.txt'): 'work'}, self.NOW)

    def test_a_handoff_older_than_30_minutes_with_no_ready_line_is_flagged(self):
        section = '## Review coverage\n\n| Box | Check |\n| --- | --- |\n| Site | Pass |\n\n'
        stale = section + 'Handed to Lee for her final look (Bea, 2026-12-15 10:28 PST, head `abc1234`).\n'
        fresh = section + 'Handed to Lee for her final look (Bea, 2026-12-15 16:45 PST).\n'
        done = stale + 'Ready for User: 2026-12-15 17:10 PST, head `abc1234`.\n'
        undated = section + 'Handed to Lee for her final look (Bea, before lunch).\n'
        found = self.found(stale, fresh, done, undated, '# No coverage\n')
        self.assertEqual(sorted(line.split(' handed')[0] for line in found.values()),
                         ['final look: w0 (Ann)', 'final look: w3 (Ann)'])
        self.assertIn('since 12-15 10:28, no result', found[next(key for key in found if key.startswith('w0:'))])
        self.assertIn('time unknown', found[next(key for key in found if key.startswith('w3:'))])

    def test_a_ready_line_for_the_handoffs_head_clears_it_wherever_it_sits(self):
        section = '## Review coverage\n\n| Box | Check |\n| --- | --- |\n| Site | Pass |\n\n'
        ready = 'Ready for User: 2026-12-15 20:06, head `168ad48c9d`.\n'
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
            with patch.object(work_monitor.work, 'linked_prs', return_value=[('o', 'p', 'r', 5)]), \
                    patch.object(work_monitor.stats_downtime, 'read_pr', side_effect=read):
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
        new, record = work_monitor._flag_once(found, {}, self.NOW, work_monitor.FINAL)  # pylint: disable=protected-access
        self.assertEqual(new, ['final look: w0 ...'])
        self.assertEqual(work_monitor._flag_once(found, record, self.NOW, work_monitor.FINAL)[0], [])  # pylint: disable=protected-access
        self.assertEqual(work_monitor._flag_once({'w0:Handed B': 'again'}, record, self.NOW,  # pylint: disable=protected-access
                                              work_monitor.FINAL)[0], ['again'])


class TestHandoffLines(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)
    HEAD = 'abc1234def0'
    TABLE = ('## Review coverage\n\n| Box | Check |\n| --- | --- |\n| Site | Pass (Dee @ `{}`/`9999999`) |\n'
             '| Docs | N/A |\n')

    def found(self, text, header=None, pr=None, evaluations=(), threads=(), progress=40, read=None):
        pr = {'creationDate': (self.NOW - timedelta(minutes=progress)).isoformat(), 'isDraft': True,
              'lastMergeSourceCommit': {'commitId': self.HEAD + '1' * 29}, **(pr or {})}
        wips = [('w', {'Owner': 'Ann', **(header or {})}, text)]
        with patch.object(work_monitor.stats_downtime, 'active_wips', return_value=wips), \
                patch.object(work_monitor.work, 'linked_prs', return_value=[('o', 'p', 'r', 5)]), \
                patch.object(work_monitor.stats_downtime, 'read_pr',
                             side_effect=read or (lambda *_: (pr, [], list(threads), list(evaluations)))):
            return work_monitor.handoff_lines({Path('work.txt'): 'work'}, None, self.NOW)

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
                 'ready': self.found(table + 'Ready for User: 2026-12-15 11:00, head `abc1234`.\n'),
                 'handed off': self.found(table + 'Handed to Lee for her final look (Bea, head `abc1234`).\n'),
                 'open cell': self.found(table.replace('| Docs | N/A |', '| Docs | Fail |')),
                 'waiting on': self.found(table, header={'Waiting on': 'User since 2026-12-15 11:00'}),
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
        self.enterContext(patch.object(work_monitor.session_runtime, 'state_dir', return_value=self.folder))
        self.enterContext(patch.object(work_monitor.app, 'github_command', return_value='github'))
        self.enterContext(patch.object(work_monitor, 'tick', return_value=['check: delta: drift']))
        self.enterContext(patch.object(teammate, 'roster', return_value=['delta']))
        self.enterContext(patch.object(work_monitor.work, 'configured', return_value={}))
        self.enterContext(patch.object(teammate, 'members', return_value={'delta': {'name': 'Delta', 'scheduled': True}}))
        self.enterContext(patch.object(teammate, 'live_survey', return_value={'members': {'delta': {'row': {'id': 'run-1'}}}}))
        self.enterContext(patch.dict(work_monitor.os.environ, {work_monitor.RUNNER_ENV: 'run-1'}))
        self.enterContext(patch.object(work_monitor, 'hourly_line', return_value='hourly: downtime worst: a'))
        self.order = self.enterContext(patch.object(work_monitor.blocked, 'lines_for_tick', return_value=[]))
        self.enterContext(patch.object(work_monitor.pop, 'tick_lines', return_value=[]))
        self.user = self.enterContext(patch.object(work_monitor, 'user_lines', return_value=({}, set(), [], None)))
        self.enterContext(patch.object(work_monitor, 'final_look_lines', return_value={}))
        self.handoffs = self.enterContext(patch.object(work_monitor, 'handoff_lines', return_value=({}, [])))
        self.watch = self.enterContext(patch.object(work_monitor, 'watch_lines', return_value={}))
        self.enterContext(patch.object(work_monitor, 'datetime', _Clock))
        _Clock.moment = NOW.astimezone().replace(minute=50)

    def run_tick(self, *arguments):
        verb = ['run'] if '--new' in arguments else ['status']  # the scheduled pass, or the read-only one
        with redirect_stdout(io.StringIO()) as out:
            status = work_monitor.main({'delta': {}}, {'state': 's.md', 'presence': 'delta'}, [], {}, str, verb)
        return status, out.getvalue()

    def test_only_the_scheduled_members_live_session_consumes_the_scheduled_tick(self):
        with patch.dict(work_monitor.os.environ, {work_monitor.RUNNER_ENV: 'old-host'}):
            status, out = self.run_tick('--new')
        self.assertEqual((status, out), (1, "work-monitor: refused, nothing consumed: session old-host is not delta's live "
                                            'session run-1\n'))
        self.assertFalse((self.folder / 'tick.json').exists())
        self.assertEqual(self.run_tick('--new'), (1, 'check: delta: drift\nhourly: downtime worst: a\n'))
        with patch.dict(work_monitor.os.environ, {work_monitor.RUNNER_ENV: 'old-host'}):
            self.assertEqual(self.run_tick('--new')[0], 1)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        lines = work_monitor.session_runtime.refusals(_Clock.moment)
        self.assertEqual(len(lines), 1)
        self.assertIn('2 scheduled work-monitor run(s) refused in the last hour', lines[0])
        self.assertIn('from session old-host', lines[0])
        with patch.dict(work_monitor.os.environ, {}, clear=True):
            self.assertIn('(COPILOT_AGENT_SESSION_ID is unset)', self.run_tick('--new')[1])
        self.assertEqual(self.run_tick(), (1, 'check: delta: drift\n'))

    def test_with_the_heartbeat_only_its_run_consumes_the_scheduled_pass(self):
        self.assertIn('only with ai.teamTick keepalive', work_monitor.run(
            {'delta': {}}, {'state': 's.md', 'presence': 'delta'}, [], {}, str, True, work_monitor.HEARTBEAT)[0][0])
        options = {'state': 's.md', 'presence': 'delta', 'keepalive': True}
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(work_monitor.main({'delta': {}}, options, [], {}, str, ['run']), 1)
        self.assertIn('the session heartbeat runs the work monitor (ai.teamTick keepalive); use ai work-monitor '
                      'status here (caller run-1)', out.getvalue())
        self.assertFalse((self.folder / 'tick.json').exists())
        self.assertEqual(work_monitor.run({'delta': {}}, options, [], {}, str, True, work_monitor.HEARTBEAT)[0],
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
        self.order.return_value = ['order: gated waits on User since 2026-12-16 09:00 but the Review order misses it']
        self.assertEqual(self.run_tick('--new')[1], 'check: delta: drift\nhourly: downtime worst: a\n'
                                                    'order: gated waits on User since 2026-12-16 09:00 but the '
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
            work_monitor.main({'delta': {}}, {'state': 's.md', 'presence': 'delta'}, [], {}, str, ['run'],
                           metrics=lambda now: ['corrections 12-16 3', 'goals P1-P2 2: 2 confirmed'])
        self.assertEqual(out.getvalue(), 'check: delta: drift\nhourly: downtime worst: a\n'
                                         'hourly: metrics: corrections 12-16 3; goals P1-P2 2: 2 confirmed\n')

    def test_a_user_thread_flags_once_while_open_and_again_after_it_reopens(self):
        thread = {'1:7': 'user: new thread 7 on !1 for Ann (x): Why here?'}
        _Clock.moment = NOW.astimezone().replace(minute=10)
        self.user.return_value = (thread, set(), [], None)
        self.assertIn('user: new thread 7', self.run_tick()[1])
        self.assertIn('user: new thread 7', self.run_tick('--new')[1])
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        self.user.return_value = ({}, {1}, ['user: unknown: !1: could not read PR 1'], None)
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new')[1], 'user: unknown: !1: could not read PR 1\n')
        self.user.return_value = (thread, set(), [], None)
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        self.user.return_value = ({}, set(), [], None)
        _Clock.moment += timedelta(minutes=1)
        self.run_tick('--new')
        self.user.return_value = (thread, set(), [], None)
        _Clock.moment += timedelta(minutes=1)
        self.assertEqual(self.run_tick('--new'), (1, 'user: new thread 7 on !1 for Ann (x): Why here?\n'))

    def test_a_watched_prs_changes_flag_once_and_a_thread_stays_held_while_its_pr_is_unread(self):
        # A publish, the AI code review's thread minutes later, then the merge.
        thread = {'1:5': 'comment: new thread 5 on !1 for Pia (pool): Gitops wrote "PR Assistant AI Code Review"'}
        _Clock.moment = NOW.astimezone().replace(minute=10)
        self.run_tick('--new')
        self.watch.return_value = thread
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (1, f"{thread['1:5']}\n"))
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        self.user.return_value, self.watch.return_value = ({}, {1}, ['user: unknown: !1: timed out'], None), {}
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new')[1], 'user: unknown: !1: timed out\n')
        self.user.return_value, self.watch.return_value = ({}, set(), [], None), thread
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))
        self.watch.return_value = {'1:closed': 'merged: !1 for Pia (pool)'}
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (1, 'merged: !1 for Pia (pool)\n'))
        _Clock.moment += timedelta(minutes=5)
        self.assertEqual(self.run_tick('--new'), (0, ''))


if __name__ == '__main__':
    unittest.main()
