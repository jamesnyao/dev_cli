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

    def test_a_remote_members_group_post_is_never_flagged_unlogged(self):
        self.check()
        self.posts = [('🔶 M', clock(4), '🔶 M to 🟧 P, 19:26: logged on her own machine')]
        unlogged = proxy_monitor.unlogged_speakers({'mara': {'location': 'macbook'}, 'nell': {'occasional': True},
                                                    'pat': {'location': 'local'}, 'cloud': {'location': 'cloud'}})
        self.assertEqual(unlogged, {'M'})  # away from this computer's location, not merely sometimes off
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


class TestCallRoster(TestTeamCalls):
    """The call roster: who's on the user's call, from proxy's joined and left lines, for the relay guard."""

    def run_at(self, minutes=0, sessions=None):
        return proxy_monitor.mismatches('github', PROXY, NOW + timedelta(minutes=minutes), log=self.log,
                                        settings=lambda found: {s: {'agent': self.agents.get(s)} for s in found},
                                        sessions=sessions)

    def roster(self):
        return proxy_monitor.read_roster(self.folder / 'calls.roster.json')

    def test_the_minute_fold_takes_a_joined_line_before_the_full_check_runs(self):
        # 12-30 13:56: proxy's 13:55 joined line reached the roster only at the next 5-minute check.
        self.posts = [(f'*joined* 🟥 L 🟧 P — *{clock(30)}*', ''), (f'*joined* 🟦 A — *{clock(2)}*', '')]
        with patch.object(proxy_monitor, 'log_path', return_value=self.log):
            proxy_monitor.fold_calls('github', PROXY, NOW)
        self.assertEqual(proxy_monitor.on_call(self.roster(), NOW), {'L', 'P', 'A'})
        self.assertFalse(self.log.exists())  # the call check's logs are left for the full run
        # S-MC-2: the roster folds before the posts are kept, so a failed write never delays a removal.
        self.posts.append((f'*left* 🟦 A (User: remove A) — *{clock(1)}*', ''))
        with patch.object(proxy_monitor, 'log_path', return_value=self.log), \
                patch.object(proxy_monitor, '_keep', side_effect=OSError('disk full')), \
                patch.object(proxy_monitor.core_user, 'name', return_value='User'), self.assertRaises(OSError):
            proxy_monitor.fold_calls('github', PROXY, NOW)
        self.assertEqual((proxy_monitor.on_call(self.roster(), NOW), self.roster()['removed']), ({'L', 'P'}, ['A']))

    def test_a_post_the_minute_fold_read_still_matches_after_it_leaves_her_chat(self):
        # 12-30 15:49: P's relay to M reached the user at 3:50, but a long message pushed it out of proxy's chat
        # window before the 5-minute check, which then read P's send as never reaching him.
        body = 'the string fix is ready for your build.'
        self.entry(5, text=f'🟧 P to 🍎 M, 19:25: {body}', body=body)
        self.posts = [(f'*relay* 🟧 P to 🍎 M — *{clock(4)}*', body)]
        with patch.object(proxy_monitor, 'log_path', return_value=self.log):
            proxy_monitor.fold_calls('github', PROXY, NOW - timedelta(minutes=3))
        self.posts = []  # evicted before the check
        self.assertEqual(self.run_at(), [])

    def test_joined_and_left_lines_keep_who_is_on_the_call_and_a_relay_is_a_group_post(self):
        self.posts = [(f'*joined* 🟥 L 🟧 P 🍎 M — *{clock(30)}*', '')]
        self.run_at(sessions={'lola-session': 'L', PAT: 'P'})
        roster = self.roster()
        self.assertEqual(set(roster['members']), {'L', 'P', 'M'})
        self.assertEqual(roster['sessions'], {'lola-session': 'L', PAT: 'P'})
        self.assertEqual(proxy_monitor.on_call(roster, NOW), {'L', 'P', 'M'})
        # Max leaves; the joined line still in the window isn't folded in again, and the map stays without a survey.
        self.posts.append((f'*left* 🍎 M — *{clock(20)}*', ''))
        self.run_at()
        self.assertEqual((set(self.roster()['members']), self.roster()['sessions']),
                         ({'L', 'P'}, {'lola-session': 'L', PAT: 'P'}))
        # L to P on the call, shown as a relay without its header, matches her logged send, but traffic the guard
        # makes members send doesn't keep the call live by itself (S-CMG-1).
        body = 'the build is green.'
        self.entry(5, text=f'🟥 L to 🟧 P, 19:25: {body}', sender='lola-session', speaker='L', body=body)
        self.agents['lola-session'] = 'lola'
        self.posts.append((f'*relay* 🟥 L to 🟧 P — *{clock(5)}*', body))
        self.assertEqual(self.run_at(), [])
        self.assertEqual(datetime.fromisoformat(self.roster()['active']), NOW - timedelta(minutes=20))
        # Quiet for over 12 hours, it reads as over, so a missed left line can't hold it open.
        self.assertEqual(proxy_monitor.on_call(self.roster(), NOW + timedelta(hours=13)), set())

    def test_a_stale_roster_starts_empty_so_later_activity_never_revives_it(self):
        # S-CMG-1: yesterday's L and P, whose left line was missed, came back with today's first joined line.
        self.posts = [(f'*joined* 🟥 L 🟧 P — *{clock(30)}*', '')]
        self.run_at()
        later = 13 * 60
        self.posts = [(f'*relay* 🟥 L to 🟧 P — *{clock(-later + 1)}*', 'working detail')]
        self.run_at(later)
        self.assertEqual(proxy_monitor.on_call(self.roster(), NOW + timedelta(minutes=later)), set())
        self.posts.append((f'*joined* 🟩 E — *{clock(-later + 1)}*', ''))
        self.run_at(later)
        self.assertEqual(proxy_monitor.on_call(self.roster(), NOW + timedelta(minutes=later)), {'E'})

    def test_the_lead_is_on_any_live_call_and_comma_lists_and_lines_before_a_set_read_right(self):
        config = {'ai': {'team': {'lola': {'color': '🟥'}, 'pat': {'color': '🟧'}, 'emma': {'color': '🟩'}},
                         'teamTick': {'presence': 'lola'}}}
        self.posts = [(f'*joined* 🟧 P, 🟩 E — *{clock(30)}*', '')]
        proxy_monitor.mismatches('github', PROXY, NOW, log=self.log, settings=lambda found: {}, lead='L')
        self.assertEqual(proxy_monitor.on_call(self.roster(), NOW), {'L', 'P', 'E'})
        self.posts.append((f'*left* 🟧 P, 🟩 E — *{clock(20)}*', ''))
        self.run_at()
        self.assertEqual(proxy_monitor.on_call(self.roster(), NOW), set())  # nobody else on it: no call, lead or not
        with patch.object(proxy_monitor, 'log_path', return_value=self.log), redirect_stdout(io.StringIO()) as out:
            proxy_monitor.call_main(config, ['set', 'P'], now=NOW)
        self.assertIn('🟥 L (the lead), 🟧 P since', out.getvalue())
        # S-CMG-4: a left line stamped before the set, read after it, doesn't undo it.
        self.posts.append((f'*left* 🟧 P — *{clock(2)}*', ''))
        self.run_at(1)
        self.assertEqual(proxy_monitor.on_call(self.roster(), NOW + timedelta(minutes=1)), {'L', 'P'})

    def test_ai_call_sets_and_clears_the_roster_and_an_old_joined_line_never_undoes_it(self):
        config = {'ai': {'team': {'lola': {'color': '🟥'}, 'pat': {'color': '🟧'}, 'cloud': {'location': 'cloud'}}}}
        self.posts = [(f'*joined* 🟥 L 🟧 P — *{clock(30)}*', '')]
        self.run_at()

        def call(*arguments):
            with patch.object(proxy_monitor, 'log_path', return_value=self.log), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(proxy_monitor.call_main(config, list(arguments), now=NOW), 0)
            return out.getvalue()
        self.assertEqual(call('status'), f'on the call: 🟥 L since {(NOW - timedelta(minutes=30)).astimezone():%H:%M}, '
                                         f'🟧 P since {(NOW - timedelta(minutes=30)).astimezone():%H:%M} (from '
                                         f"proxy's joined line at {(NOW - timedelta(minutes=30)).astimezone():%H:%M}; "
                                         f'last activity {(NOW - timedelta(minutes=30)).astimezone():%H:%M})\n')
        self.assertEqual(call('clear'), f'no call live (last: ai call clear at {NOW.astimezone():%H:%M})\n')
        self.run_at(1)
        self.assertEqual(self.roster()['members'], {})
        self.assertIn('on the call: 🟥 L since', call('set', '🟥', 'L'))
        self.assertEqual(set(self.roster()['members']), {'L'})
        for wrong in (['C'], ['proxy']):
            with self.assertRaises(ValueError):
                call('set', *wrong)

    def test_a_removal_the_user_asked_for_holds_until_he_adds_her_back(self):
        # 12-30 14:23, rule 2: "anyone you remove stays off until you add her back"; a left line for any other reason
        # isn't a removal (L, 14:37).
        self.posts = [(f'*joined* 🟥 L 🟦 A 🟩 E — *{clock(30)}*', ''), (f'*left* 🟩 E — *{clock(25)}*', ''),
                      (f'*left* 🟦 A (User: remove A) — *{clock(20)}*', '')]
        with patch.object(proxy_monitor.core_user, 'name', return_value='User'):
            self.run_at()
            self.assertEqual((set(self.roster()['members']), self.roster()['removed']), ({'L'}, ['A']))
            self.posts.append((f'*joined* 🟦 A — *{clock(10)}*', ''))
            self.assertEqual([line for line in self.run_at() if 'removed' in line],
                             [f'call: proxy added A at {(NOW - timedelta(minutes=10)).astimezone():%H:%M}, whom User '
                              'removed, without his asking'])
            self.posts.append((f'*joined* 🟦 A (User: add A back) — *{clock(5)}*', ''))
            self.run_at()
        self.assertEqual(self.roster()['removed'], [])

    def test_only_what_the_rules_show_the_user_is_expected_in_his_chat(self):
        # L, 14:24: P's 14:20 copy to R, both on the host and R off the call, rightly stayed out of his chat.
        roster = {'remote': ['N'], 'mirror': ['L', 'P']}
        for speaker, heads, want in (('P', ['R'], False), ('P', ['L'], True), ('A', ['N'], True), ('P', ['all'], True),
                                     ('P', None, True)):
            entry = {'speaker': speaker, **({'heads': heads} if heads else {})}
            self.assertEqual(proxy_monitor.expected(entry, roster), want, (speaker, heads))
        self.assertFalse(proxy_monitor.expected({'speaker': 'P', 'heads': ['L']}, {'remote': [], 'mirror': []}))
        with self.log.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'at': (NOW - timedelta(minutes=5)).isoformat(), 'from': PAT, 'speaker': 'P',
                                     'to': [PROXY], 'heads': ['R'], 'sha256': proxy_monitor.fingerprint('x')}) + '\n')
        self.assertEqual(self.run_at(), [])

    def test_her_own_text_is_flagged_only_when_it_answers_no_message(self):
        # 12-30 14:30: "proxy why do you keep saying that", after her notes on messages she kept out of his chat.
        loose = [{'text': "I forwarded H's message to L and kept it out of your chat.", 'after': 'For L: thanks'},
                 {'text': '☁️ proxy: readings: the build, or the branch?', 'after': 'is it green'},
                 {'text': 'proxy: i kept that one back.', 'after': '🟧 P to 🟪 R, 14:20: the log is attached'},
                 {'text': "Here's where the team stands at 2:30 PM. No changes since 2:25 PM.", 'after': ''},
                 {'text': 'Watchdog: box 2 touched', 'after': ''}]
        self.assertEqual(proxy_monitor.narrated(loose), [loose[0]['text'], loose[2]['text']])
        self.posts = [("I kept P's note to R out of your chat.", '')]
        self.assertEqual(len([line for line in self.run_at() if 'answers no message' in line]), 1)
        self.assertEqual([line for line in self.run_at() if 'answers no message' in line], [])  # told once

    def test_a_status_late_or_altered_in_her_chat_is_flagged_once(self):
        # 12-30 14:59 sweep: the 22:38 and 22:44 statuses reached the user at 22:45, and the quiet one read 2:37, not
        # 2:43 (11:32: "proxy, you shouldnt need to hold the status").
        sent_at = NOW - timedelta(minutes=10)
        text = f"Here's where the team stands at {clock(10)}. No changes since {clock(15)}."
        altered = f"Here's where the team stands at {clock(12)}. No changes since {clock(15)}."
        sent = [{'at': (NOW - timedelta(minutes=40)).isoformat(), 'words': 'an earlier status'},
                {'at': sent_at.isoformat(), 'words': proxy_monitor.words(text)}]
        on_time = {'words': proxy_monitor.words(text), 'text': text, 'at': sent_at + timedelta(seconds=30)}
        self.assertEqual(proxy_monitor.status_problems([on_time], sent, NOW), [])
        (self.folder / 'status-sent.json').write_text(json.dumps({'sent': sent}), encoding='utf-8')
        self.posts = [(f'*status* 🟥 L — *{clock(3)}*', text), (altered, '')]
        want = [f"call: the {sent_at.astimezone():%H:%M} status reached the user's chat 7 min late, at "
                f"{(NOW - timedelta(minutes=3)).astimezone():%H:%M}",
                f"call: proxy posted a {(NOW - timedelta(minutes=12)).astimezone():%H:%M} status that matches none "
                'sent, word for word (relabeled or cut)']
        self.assertEqual([line for line in self.run_at() if 'status' in line], want)
        self.assertEqual([line for line in self.run_at() if 'status' in line], [])  # told once

    def test_ai_call_remove_holds_her_off_and_add_brings_her_back(self):
        config = {'ai': {'team': {'lola': {'color': '🟥'}, 'abel': {'color': '🟦'}, 'cloud': {'location': 'cloud'}}}}

        def call(*arguments):
            with patch.object(proxy_monitor, 'log_path', return_value=self.log), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(proxy_monitor.call_main(config, list(arguments), now=NOW), 0)
            return out.getvalue()
        call('set', 'L', 'A')
        self.assertIn('removed until added back: A', call('remove', 'A'))
        self.assertEqual((set(self.roster()['members']), self.roster()['removed']), ({'L'}, ['A']))
        call('add', 'A')
        self.assertEqual((set(self.roster()['members']), self.roster()['removed']), ({'L', 'A'}, []))
        with patch.object(proxy_monitor, 'log_path', return_value=self.log):
            self.assertFalse(proxy_monitor.routing_on())
            self.assertEqual(call('routing', 'on'), 'routing line on\n')
            self.assertTrue(proxy_monitor.routing_on())

    def test_the_session_map_leaves_out_the_cloud_member_and_missing_sessions(self):
        roster = {'lola': {}, 'cloud': {'location': 'cloud'}, 'pat': {}}
        rows = {'lola': {'id': 'l-1'}, 'cloud': {'id': 'c-1'}, 'pat': None}
        self.assertEqual(proxy_monitor.call_sessions(roster, rows), {'l-1': 'L'})


if __name__ == '__main__':
    unittest.main()
