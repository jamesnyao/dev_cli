"""Network-free tests for the group-call check."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dev_cli.ai import proxy_monitor

PROXY = 'proxy-session'
PAT = 'pat-session'
CORA = 'cora-session'
NOW = datetime(2026, 12, 19, 3, 30, tzinfo=timezone.utc)
TEXT = '🟧 P to 🟨 C, 19:20: Thanks for carrying the iOS evidence.'


def clock(minutes_ago):
    return f'{(NOW - timedelta(minutes=minutes_ago)).astimezone():%I:%M %p}'.lstrip('0')


def reply(post):
    """Proxy's reply line for a (marker, time, text) post, or a (line, text) post's own line."""
    return post[0] if len(post) == 2 else f'*reply* {post[0]} *{post[1]}*'


class TestTeamCalls(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.log = self.folder / 'calls.jsonl'
        self.posts, self.user = [], 'hi'
        self.agents = {PAT: 'pat', CORA: 'cora'}
        run = self.enterContext(patch.object(proxy_monitor.subprocess, 'run'))
        run.side_effect = lambda command, **_: subprocess.CompletedProcess(command, 0, json.dumps(
            {'transcript': '(Showing the last 4 of 100 messages.)\n\n' + ''.join(
                f'User:\n{self.user}\n\nAssistant:\n{reply(post)}\n\n{post[-1]}\n\n' for post in self.posts)}), '')

    def entry(self, minutes_ago, text=TEXT, to=PROXY, sender=PAT, speaker='P', body=None):
        at = (NOW - timedelta(minutes=minutes_ago)).isoformat().replace('+00:00', 'Z')
        fields = {'sha256': proxy_monitor.fingerprint(text), **({'bodySha256': proxy_monitor.fingerprint(body)} if body else {})}
        with self.log.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'at': at, 'from': sender, 'speaker': speaker, 'to': [to], **fields}) + '\n')

    def check(self):
        return proxy_monitor.mismatches('github', PROXY, NOW, log=self.log,
                                     settings=lambda sessions: {s: {'agent': self.agents.get(s)} for s in sessions})

    def test_status_counts_what_waits_and_consumes_nothing(self):
        self.entry(5)
        self.entry(1, text='🟧 P to all, 19:29: still settling')
        before = self.log.read_text(encoding='utf-8')
        with patch.object(proxy_monitor, 'log_path', return_value=self.log), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(proxy_monitor.main({}, ['status'], now=NOW), 0)
        self.assertEqual(out.getvalue(), '2 logged send(s) waiting for a check, 1 still settling (under 2 minutes old)\n')
        self.assertEqual(self.log.read_text(encoding='utf-8'), before)

    def test_a_posted_message_matches_and_is_pruned_while_a_young_one_waits(self):
        self.check()
        self.entry(5)
        self.entry(5, to=CORA)
        self.entry(1, text='🟧 P to all, 19:29: still settling')
        self.posts = [('🟧 P', clock(5), TEXT)]
        self.assertEqual(self.check(), [])
        self.assertEqual(len((self.folder / 'calls.jsonl.pending').read_text(encoding='utf-8').splitlines()), 1)
        self.assertEqual(self.check(), [])

    def test_a_message_proxy_never_posted_is_missing(self):
        self.check()
        self.entry(5)
        self.assertEqual(self.check(), [f"call: P's {(NOW - timedelta(minutes=5)).astimezone():%H:%M} message never "
                                        "reached the user's chat"])

    def test_a_post_with_different_words_is_altered_not_missing_and_extra(self):
        self.check()
        self.entry(5)
        self.posts = [('🟧 P', clock(4), TEXT.replace('iOS', 'Android'))]
        [line] = self.check()
        self.assertIn('reached the user\'s chat with different text', line)

    def test_an_unlogged_group_post_is_extra_once_and_history_is_seeded_silently(self):
        self.posts = [('🟥 L', clock(30), '🟥 L to 🟧 P, 19:00: from before the guard')]
        self.assertEqual(self.check(), [])
        self.posts.append(('🟥 L', clock(4), '🟥 L to 🟧 P, 19:26: never logged'))
        self.posts.append(('🟥 L', clock(3), 'A headerless reply to User is not group chat.'))
        self.assertEqual(self.check(), [f'call: proxy posted a group message from L at '
                                        f'{(NOW - timedelta(minutes=4)).astimezone():%H:%M} that no teammate logged '
                                        'sending her'])
        self.assertEqual(self.check(), [])

    def test_an_occasional_members_group_post_is_never_flagged_unlogged(self):
        self.check()
        self.posts = [('🔶 M', clock(4), '🔶 M to 🟧 P, 19:26: logged on her own machine')]
        unlogged = proxy_monitor.unlogged_speakers({'mara': {'occasional': True}, 'pat': {}})
        self.assertEqual(unlogged, {'M'})
        self.assertEqual(proxy_monitor.mismatches('github', PROXY, NOW, log=self.log, settings=lambda _: {},
                                                  unlogged=unlogged), [])

    def test_a_reply_line_quoted_to_proxy_is_not_her_post(self):
        self.check()
        self.entry(5)
        self.posts = [('🟧 P', clock(5), TEXT)]
        self.user = f'per:\n\n>>\n\n*reply* 🟧 P *{clock(5)}*\n\n{TEXT}\n\n>>\n\nIt should just say this.'
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(), [])

    def test_a_group_post_without_its_header_matches_with_its_recipients_as_cc(self):
        body = TEXT.split(': ', 1)[1]
        for dash in ('—', '-'):
            with self.subTest(dash=dash):
                self.log.unlink(missing_ok=True)
                (self.folder / 'calls.posts.json').unlink(missing_ok=True)
                (self.folder / 'calls.shown.json').unlink(missing_ok=True)
                self.posts = []
                self.check()
                self.entry(5, text='🟦 A to User and 🟥 L, 21:40: ' + body, speaker='A', body=body)
                self.agents[PAT] = 'alice'
                self.posts = [(f'*reply* 🟦 A {dash} *{clock(5)} {dash} cc* 🟥 L', body),
                              (f'*status* 🟥 L {dash} *{clock(4)}*', "Here's where the team stands at 9:50 PM.")]
                self.assertEqual(self.check(), [])
                self.posts.append((f'*reply* 🟥 L {dash} *{clock(3)} {dash} cc* 🟦 A, 🟧 P', 'never logged'))
                self.assertEqual(self.check(), [f'call: proxy posted a group message from L at '
                                                f'{(NOW - timedelta(minutes=3)).astimezone():%H:%M} that no teammate '
                                                'logged sending her'])

    def test_a_reply_line_with_a_long_dash_and_no_cc_is_read(self):
        self.check()
        self.entry(5)
        self.posts = [(f'*reply* 🟧 P — *{clock(5)}*', TEXT)]
        self.assertEqual(self.check(), [])

    def test_a_post_laid_out_with_another_blank_line_matches_by_its_words(self):
        self.check()
        body = '1. Pull rcfiles.\nThen read your profile.'
        at = (NOW - timedelta(minutes=5)).isoformat().replace('+00:00', 'Z')
        with self.log.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'at': at, 'from': PAT, 'speaker': 'P', 'to': [PROXY],
                                     'sha256': proxy_monitor.fingerprint(f'🟧 P to 🟨 C, 19:20: {body}'),
                                     'bodySha256': proxy_monitor.fingerprint(body),
                                     'bodyWordsSha256': proxy_monitor.words(body)}) + '\n')
        self.posts = [(f'*reply* 🟧 P — *{clock(4)} — cc* 🟨 C', body.replace('\n', '\n\n'))]
        self.assertEqual(self.check(), [])

    def test_a_post_read_by_an_earlier_run_matches_after_it_leaves_the_transcript(self):
        # L's 18:18 send on 12-29: proxy's post was in the transcript at the 18:20 run, when the send was too young to
        # check, and had left the few minutes of chat the app kept by the 18:26 run, which said it never reached.
        self.check()
        self.entry(1)
        self.posts = [('🟧 P', clock(1), TEXT)]
        self.assertEqual(self.check(), [])
        self.posts = []
        for later, kept in ((6, 1), (125, 0)):
            self.assertEqual(proxy_monitor.mismatches('github', PROXY, NOW + timedelta(minutes=later), log=self.log,
                                                      settings=lambda sessions: {s: {'agent': 'pat'} for s in sessions}),
                             [])
            self.assertEqual(len(json.loads((self.folder / 'calls.shown.json').read_text(encoding='utf-8'))), kept)

    def test_a_kept_post_never_stands_in_for_a_later_send_of_the_same_body(self):
        self.check()
        self.entry(35, text='🟧 P to 🟨 C, 18:55: Done.', body='Done.')
        self.posts = [('🟧 P', clock(35), 'Done.')]
        settings = lambda sessions: {s: {'agent': 'pat'} for s in sessions}  # pylint: disable=unnecessary-lambda-assignment
        self.assertEqual(proxy_monitor.mismatches('github', PROXY, NOW - timedelta(minutes=30), log=self.log,
                                                  settings=settings), [])
        self.entry(5, text='🟧 P to 🟨 C, 19:25: Done.', body='Done.')
        self.posts = []
        self.assertEqual(proxy_monitor.mismatches('github', PROXY, NOW, log=self.log, settings=settings),
                         [f"call: P's {(NOW - timedelta(minutes=5)).astimezone():%H:%M} message never reached the "
                          "user's chat"])

    def test_a_header_naming_someone_else_is_flagged(self):
        self.check()
        self.entry(5, sender=CORA)
        self.posts = [('🟧 P', clock(5), TEXT)]
        self.assertEqual(self.check(), [f'call: a message headed P came from session {CORA}, which runs cora'])

    def test_two_replies_in_one_message_are_read_apart(self):
        self.check()
        self.entry(5)
        self.entry(5, text='🟥 L to 🟧 P, 19:25: second', sender='lola-session', speaker='L')
        self.agents['lola-session'] = 'lola'
        self.posts = [('🟧 P', clock(5), f'{TEXT}\n\n*reply* 🟥 L *{clock(5)}*\n\n🟥 L to 🟧 P, 19:25: second')]
        self.assertEqual(self.check(), [])

    def test_a_line_the_guard_appends_during_a_check_is_kept_for_the_next(self):
        self.check()
        self.entry(5)
        self.posts = [('🟧 P', clock(5), TEXT)]

        def appending(sessions):
            self.entry(4, text='🟧 P to all, 19:26: appended mid-check')
            return {session: {'agent': 'pat'} for session in sessions}

        self.assertEqual(proxy_monitor.mismatches('github', PROXY, NOW, log=self.log, settings=appending), [])
        self.assertEqual(self.check(), [f"call: P's {(NOW - timedelta(minutes=4)).astimezone():%H:%M} message never "
                                        "reached the user's chat"])

    def test_a_run_that_stopped_early_is_checked_again_without_false_alarms(self):
        self.check()
        self.entry(5)
        self.posts = [('🟧 P', clock(5), TEXT)]

        def failing(_sessions):
            raise ValueError('app database busy')

        with self.assertRaises(ValueError):
            proxy_monitor.mismatches('github', PROXY, NOW, log=self.log, settings=failing)
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(), [])

    def test_nothing_it_keeps_or_prints_holds_message_text(self):
        self.check()
        self.entry(5)
        self.entry(5, text=TEXT.replace('iOS', 'iPadOS'))
        self.posts = [('🟧 P', clock(5), TEXT), ('🟥 L', clock(4), '🟥 L to 🟧 P, 19:26: secret words')]
        output = '\n'.join(self.check())
        stored = ''.join(path.read_text(encoding='utf-8') for path in self.folder.iterdir())
        for text in (output, stored):
            self.assertNotIn('iOS', text)
            self.assertNotIn('secret', text)


if __name__ == '__main__':
    unittest.main()
