"""Passkey registration: a key is stored only from a real registration for the page's host, once its typed
fingerprint matches."""

import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
except ImportError:  # only passkey approvals need it
    ec = None

import team_passkey

HOST = 'owner.github.io'
PAGE = f'https://{HOST}/approve/'


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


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


if __name__ == '__main__':
    unittest.main()
