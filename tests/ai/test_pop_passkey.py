"""Passkeys: a key is stored only from a real registration for the page's host, once its typed fingerprint matches,
and approves only an open box's exact current text, once."""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature
except ImportError:  # only passkey approvals need it
    ec = None

from dev_cli.ai import _pop_passkey as team_passkey
from dev_cli.ai import pop as team_box

HOST = 'owner.github.io'
PAGE = f'https://{HOST}/approve/'
ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551  # P-256's group order, n
NOW = datetime(2026, 12, 18, 1, 0, tzinfo=timezone.utc)
PIN = 'a' * 40 + '..' + 'b' * 40
PUSH = 'push to PR {}, pin aaaaaaaaaa..bbbbbbbbbb, commit cccccccccc'


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def unb64(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def challenge(text):
    return b64(hashlib.sha256(text.encode()).digest())


def malleate(code):
    """The same code with its signature's other valid form, (r, n - s)."""
    parts = code.split('.')
    r, s = decode_dss_signature(unb64(parts[4]))
    parts[4] = b64(encode_dss_signature(r, ORDER - s))
    return '.'.join(parts)


class Phone:
    """A software ES256 key standing in for a phone's passkey."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.id = b'credential-' + bytes(range(8))
        self.spki = self.key.public_key().public_bytes(serialization.Encoding.DER,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo)

    def cose(self):
        numbers = self.key.public_key().public_numbers()
        return (bytes([0xa5, 0x01, 0x02, 0x03, 0x26, 0x20, 0x01, 0x21, 0x58, 0x20]) + numbers.x.to_bytes(32, 'big')
                + bytes([0x22, 0x58, 0x20]) + numbers.y.to_bytes(32, 'big'))

    def register(self, host=HOST, flags=0x45, origin=None, extra=None, spki=None):
        auth = (hashlib.sha256(host.encode()).digest() + bytes([flags]) + bytes(4) + bytes(16)
                + len(self.id).to_bytes(2, 'big') + self.id + self.cose())
        client = {'type': 'webauthn.create', 'challenge': b64(b'x' * 32), 'origin': origin or f'https://{host}',
                  **(extra or {})}
        return '.'.join(['k1', b64(self.id), b64(spki or self.spki), b64(auth), b64(json.dumps(client).encode())])

    def sign(self, text, rp=HOST, flags=0x05, tail=b'', client=None, **fields):
        """A `p1.` approval code over `text`: `fields` change the client data, `client` replaces its bytes, and
        `tail` extends the authenticator data."""
        auth = hashlib.sha256(rp.encode()).digest() + bytes([flags]) + bytes(4) + tail
        client = client or json.dumps({'type': 'webauthn.get', 'challenge': challenge(text),
                                       'origin': f'https://{HOST}', **fields}).encode()
        signature = self.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return '.'.join(['p1', b64(self.id), b64(auth), b64(client), b64(signature)])


@unittest.skipIf(ec is None, 'passkey approvals need the cryptography package')
class RegistrationTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.path = folder / 'approval-keys.json'
        self.phone = Phone()

    def add(self, code, typed=None, label='iphone', page=PAGE):
        return team_passkey.add_key(label, code, typed or team_passkey.fingerprint(self.phone.spki), page, self.path)

    def test_a_registration_with_its_typed_fingerprint_is_stored(self):
        printed = self.add(self.phone.register(), team_passkey.fingerprint(self.phone.spki).lower().replace('-', ' '))
        stored = team_passkey.read_keys(self.path)['iphone']
        self.assertEqual((stored['fingerprint'], stored['host'], stored['revoked']), (printed, HOST, None))
        self.assertEqual(stored['key'], b64(self.phone.spki))
        team_passkey.revoke_key('iphone', self.path)
        self.assertIn('REVOKED', team_passkey.key_lines(self.path)[0])

    def test_nothing_is_stored_without_a_matching_fingerprint_or_a_valid_registration(self):
        other = Phone()
        cases = {'typed fingerprint differs': (self.phone.register(), '0000-0000-0000-0000'),
                 'another origin': (self.phone.register(origin='https://evil.github.io'), None),
                 'another RP ID': (self.phone.register(host='github.io'), None),
                 'framed': (self.phone.register(extra={'crossOrigin': True}), None),
                 'top origin': (self.phone.register(extra={'topOrigin': 'https://evil.github.io'}), None),
                 'no user verification': (self.phone.register(flags=0x41), None),
                 'key differs from the authenticator data': (self.phone.register(spki=other.spki),
                                                             team_passkey.fingerprint(other.spki)),
                 'truncated': (self.phone.register().rsplit('.', 1)[0], None)}
        with self.assertRaisesRegex(ValueError, 'not an approval page'):
            self.add(self.phone.register(), page=f'http://{HOST}/approve/')
        for name, (code, typed) in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.add(code, typed)
        self.assertFalse(self.path.exists())

    def test_a_label_or_passkey_registers_once(self):
        self.add(self.phone.register())
        other = Phone()
        with self.assertRaisesRegex(ValueError, 'already labeled'):
            self.add(other.register(), team_passkey.fingerprint(other.spki))
        with self.assertRaisesRegex(ValueError, 'already registered'):
            self.add(self.phone.register(), label='android')


@unittest.skipIf(ec is None, 'passkey approvals need the cryptography package')
class AssertionTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.path = folder / 'approval-keys.json'
        self.phone = Phone()
        team_passkey.add_key('iphone', self.phone.register(), team_passkey.fingerprint(self.phone.spki), PAGE,
                             self.path)
        self.text = team_passkey.canonical(1, 'push 17809434', PIN, 'a' * 32, '2026-12-18T01:10:00+00:00')

    def check(self, code):
        return team_passkey.check_assertion(code, self.text, team_passkey.read_keys(self.path))

    def test_the_registered_phone_signing_the_text_passes(self):
        self.assertEqual(self.check(self.phone.sign(self.text)), 'iphone')

    def test_anything_else_is_refused(self):
        stranger, impostor = Phone(), Phone()  # the impostor claims the registered credential ID
        stranger.id = b'another-credential'
        code = self.phone.sign(self.text)
        parts = code.split('.')
        duplicate = (f'{{"type":"webauthn.get","challenge":"{challenge(self.text)}",'
                     f'"origin":"https://evil.github.io","origin":"https://{HOST}"}}').encode()
        cases = {'wrong origin': self.phone.sign(self.text, origin='https://evil.github.io'),
                 'framed': self.phone.sign(self.text, crossOrigin=True),
                 'top origin': self.phone.sign(self.text, topOrigin='https://evil.github.io'),
                 'no user verification': self.phone.sign(self.text, flags=0x01),
                 'no user presence': self.phone.sign(self.text, flags=0x04),
                 'unknown credential': stranger.sign(self.text),
                 'wrong key for the credential': impostor.sign(self.text),
                 'client data swapped': '.'.join(parts[:3] + [self.phone.sign(self.text, note='x').split('.')[3],
                                                              parts[4]]),
                 'apex RP ID': self.phone.sign(self.text, rp='github.io'),
                 'duplicate JSON keys': self.phone.sign(self.text, client=duplicate),
                 'truncated': code.rsplit('.', 1)[0],
                 'authenticator data with extra bytes': self.phone.sign(self.text, tail=b'\xa0')}
        for name, bad in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.check(bad)
        team_passkey.revoke_key('iphone', self.path)
        with self.subTest('revoked key'), self.assertRaises(ValueError):
            self.check(code)


@unittest.skipIf(ec is None, 'passkey approvals need the cryptography package')
class BoxApprovalTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.keys, self.boxes = self.folder / 'approval-keys.json', self.folder / 'approval-boxes.json'
        self.phone = Phone()
        team_passkey.add_key('iphone', self.phone.register(), team_passkey.fingerprint(self.phone.spki), PAGE,
                             self.keys)

    def record(self):
        return json.loads(self.boxes.read_text(encoding='utf-8'))

    def box(self, number, action=PUSH.format(17809434), nonce='a' * 32):
        """Writes open box `number`, as `arm` records it, and returns the text the page signs for it."""
        boxes = self.record() if self.boxes.exists() else {}
        expires = (NOW + timedelta(minutes=10)).isoformat(timespec='seconds')
        boxes[str(number)] = {'doc': str(self.folder / 'review.md'), 'action': action, 'pin': PIN, 'sha256': '0' * 64,
                              'armed': NOW.isoformat(timespec='seconds'), 'state': 'open', 'logs': {},
                              'nonce': nonce, 'expires': expires}
        self.boxes.write_text(json.dumps(boxes), encoding='utf-8')
        return team_passkey.canonical(number, action, PIN, nonce, expires)

    def approve(self, number, code, now=NOW, page=PAGE):
        return team_box.approve(number, code, self.boxes, self.keys, now, page)

    def refused(self, number, code, now=NOW, page=PAGE):
        """Box `number` refuses `code`, keeps its state, and records the attempt."""
        before = self.record()[str(number)]
        with self.assertRaises(ValueError):
            self.approve(number, code, now, page)
        after = self.record()[str(number)]
        self.assertEqual(after['state'], before['state'])
        self.assertEqual(len(after['attempts']), len(before.get('attempts', [])) + 1)

    def test_a_signed_open_box_is_approved_once(self):
        code = self.phone.sign(self.box(1))
        box = self.approve(1, code)
        self.assertEqual((box['state'], box['via']), ('approved', 'passkey'))
        self.assertIn('iphone', box.values())
        self.assertIn(team_passkey.fingerprint(self.phone.spki), box.values())
        self.assertEqual((self.record()['1']['state'], len(self.record()['1']['attempts'])), ('approved', 1))
        again = malleate(code)
        parts = again.split('.')  # still a valid signature, so only the spent box refuses it
        self.phone.key.public_key().verify(unb64(parts[4]), unb64(parts[2]) + hashlib.sha256(unb64(parts[3])).digest(),
                                           ec.ECDSA(hashes.SHA256()))
        for name, replay in {'replay': code, 'malleated signature': again}.items():
            with self.subTest(name):
                self.refused(1, replay)

    def test_a_box_takes_only_its_own_current_text(self):
        first, _ = self.box(1), self.box(2)
        self.refused(2, self.phone.sign(first))
        self.box(1, action=PUSH.format(17809441), nonce='b' * 32)
        self.refused(1, self.phone.sign(first))
        current = self.box(1, nonce='c' * 32)  # the edit reverted: the same text but for its nonce
        self.refused(1, self.phone.sign(first))
        self.assertEqual(self.approve(1, self.phone.sign(current))['state'], 'approved')

    def test_only_an_unexpired_push_box_whose_pin_matches_is_approved_by_a_key_for_the_page(self):
        self.refused(1, self.phone.sign(self.box(1)), now=NOW + timedelta(minutes=11))
        for number, action in enumerate(('push to Prod', 'queue prod_writer 4698', PUSH.format(1).replace('a', 'd')),
                                        2):
            with self.subTest(action):
                self.refused(number, self.phone.sign(self.box(number, action=action)))
        self.refused(6, self.phone.sign(self.box(6)), page='https://other.github.io/approve/')
        with self.assertRaisesRegex(ValueError, 'printable ASCII'):
            team_passkey.canonical(7, PUSH.format(1) + '\npin: ' + 'e' * 40, PIN, 'a' * 32, 'x')
        with self.assertRaisesRegex(ValueError, 'printable ASCII'):
            team_passkey.canonical(7, PUSH.format(1) + '\u202e', PIN, 'a' * 32, 'x')


if __name__ == '__main__':
    unittest.main()
