"""Passkey approvals for `ai team box`: registered phone keys, and the signed approval of one box.

A phone registers a passkey on a static approval page and shows a key code and a short fingerprint. `key add` stores
the key only when the fingerprint typed at the PC matches the code's, and only after checking the registration: the
exact origin and RP ID of the page's host, user presence and verification, and an ES256 key matching the one in the
authenticator data. An approval is an assertion over SHA-256 of a box's canonical text (`canonical`), which the page
shows and signs; `check_assertion` accepts it only from a registered, unrevoked key, for that exact text.

Keys live next to the private config `DEVCONFIG` names, so every change shows in its history. Signatures are checked
with the `cryptography` package, which only these commands need.
"""

import base64
import binascii
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

VERSION = 'dev-box-approval/v1'
UP, UV, AT, ED = 0x01, 0x04, 0x40, 0x80
# The only box a passkey approves: a push from `dev pr push-review`. Everything else stays at the PC.
PUSH = re.compile(r'push to PR \d+, pin (?P<base>[0-9a-f]{10})\.\.(?P<tree>[0-9a-f]{10}), '
                  r'(commit [0-9a-f]{10}|commit after review \(uncommitted changes\))')
PRINTABLE = re.compile(r'[\x20-\x7e]*')


def approvable(action, pin):
    """Why a box with `action` and full `pin` can't be approved by passkey, or None when it can: only a push box whose
    short pin matches its full pin."""
    match = PUSH.fullmatch(action or '')
    if not match:
        return 'only a push box from dev pr push-review is approved away from the PC'
    base, _, tree = (pin or '').partition('..')
    if not base.startswith(match['base']) or not tree.rpartition(':')[2].startswith(match['tree']):
        return f"its action's pin doesn't match its full pin {pin or 'none'}"
    return None


def keys_path():
    config = os.environ.get('DEVCONFIG')
    return (Path(config).parent if config else Path.home() / '.dev_temp' / 'dev_cli') / 'approval-keys.json'


def _b64(text):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', text or ''):
        raise ValueError('a field is not unpadded base64url')
    try:
        return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
    except (binascii.Error, ValueError) as error:
        raise ValueError(f'a field is not base64url: {error}') from error


def _b64e(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def fingerprint(spki):
    """The short fingerprint the page shows: the first 8 bytes of SHA-256 of the key, as four groups of 4 hex."""
    digits = hashlib.sha256(spki).hexdigest()[:16].upper()
    return '-'.join(digits[index:index + 4] for index in range(0, 16, 4))


def _typed(text):
    return re.sub(r'[^0-9A-F]', '', (text or '').upper())


def _key(spki):
    from cryptography.hazmat.primitives.asymmetric import ec  # pylint: disable=import-outside-toplevel
    from cryptography.hazmat.primitives.serialization import load_der_public_key  # pylint: disable=import-outside-toplevel
    try:
        key = load_der_public_key(spki)
    except ValueError as error:
        raise ValueError(f'the public key does not load: {error}') from error
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError('the public key is not an ES256 (P-256) key')
    return key


def _cbor(data, at):
    """One CBOR item at `at` (integers, byte strings and maps: all a COSE key uses) and the offset after it."""
    major, info, at = data[at] >> 5, data[at] & 31, at + 1
    if info == 24:
        info, at = data[at], at + 1
    elif info == 25:
        info, at = int.from_bytes(data[at:at + 2], 'big'), at + 2
    elif info > 23:
        raise ValueError('unexpected CBOR in the authenticator data')
    if major == 0:
        return info, at
    if major == 1:
        return -1 - info, at
    if major == 2:
        return data[at:at + info], at + info
    if major == 5:
        found = {}
        for _ in range(info):
            name, at = _cbor(data, at)
            found[name], at = _cbor(data, at)
        return found, at
    raise ValueError('unexpected CBOR in the authenticator data')


def _client(raw, kind, host):
    """The parsed clientDataJSON, after checking its type, exact origin, and that no other page framed it."""
    def unique(pairs):
        names = [name for name, _ in pairs]
        if len(names) != len(set(names)):
            raise ValueError('clientDataJSON repeats a key')
        return dict(pairs)
    try:
        client = json.loads(raw.decode('utf-8'), object_pairs_hook=unique)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f'clientDataJSON is not JSON: {error}') from error
    if client.get('type') != kind:
        raise ValueError(f"clientDataJSON type is {client.get('type')!r}, not {kind}")
    if client.get('origin') != f'https://{host}':
        raise ValueError(f"origin {client.get('origin')!r} is not https://{host}")
    if client.get('crossOrigin') not in (None, False) or 'topOrigin' in client:
        raise ValueError('the page ran inside another page (crossOrigin or topOrigin)')
    return client


def _flags(auth, host):
    """The authenticator data's flags, after checking its RP ID hash and that the user was present and verified."""
    if len(auth) < 37:
        raise ValueError('the authenticator data is too short')
    if auth[:32] != hashlib.sha256(host.encode('ascii')).digest():
        raise ValueError(f'the authenticator data is not for RP ID {host}')
    flags = auth[32]
    if not flags & UP or not flags & UV:
        raise ValueError('the user was not present and verified (UP and UV)')
    if flags & 0x10 and not flags & 0x08:
        raise ValueError('the authenticator data has backup state without backup eligibility')
    return flags


def parse_registration(code, host):
    """(credential ID, SPKI) from a page's `k1.` key code, after checking the registration for `host`."""
    parts = (code or '').strip().split('.')
    if len(parts) != 5 or parts[0] != 'k1':
        raise ValueError('a key code is k1.<id>.<key>.<authenticator data>.<client data>')
    credential, spki, auth, raw = (_b64(part) for part in parts[1:])
    key = _key(spki)
    _client(raw, 'webauthn.create', host)
    flags = _flags(auth, host)
    if not flags & AT or flags & ED or len(auth) < 55:
        raise ValueError('the authenticator data holds no credential, or holds extensions')
    length = int.from_bytes(auth[53:55], 'big')
    if auth[55:55 + length] != credential:
        raise ValueError('the credential ID differs from the one in the authenticator data')
    cose, end = _cbor(auth, 55 + length)
    if end != len(auth):
        raise ValueError('the authenticator data has bytes after its key')
    numbers = key.public_numbers()
    if (cose.get(1), cose.get(3), cose.get(-1)) != (2, -7, 1) or cose.get(-2) != numbers.x.to_bytes(32, 'big') or \
            cose.get(-3) != numbers.y.to_bytes(32, 'big'):
        raise ValueError('the key differs from the ES256 key in the authenticator data')
    return credential, spki


def read_keys(path=None):
    try:
        data = json.loads(Path(path or keys_path()).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f'{path or keys_path()} is not a JSON object')
    return data


def _write(keys, path=None):
    path = Path(path or keys_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False, newline='\n') as stream:
        json.dump(keys, stream, indent=1, sort_keys=True)
        stream.write('\n')
    os.replace(stream.name, path)


def page_host(page):
    """The host of an approval page URL, its passkey RP ID: an https URL with no query or fragment."""
    parts = urlsplit(page or '')
    host = parts.hostname or ''
    extras = parts.port or parts.query or parts.fragment or parts.username
    if parts.scheme != 'https' or extras or not re.fullmatch(r'[a-z0-9.-]+', host) or host.count('.') < 2:
        raise ValueError(f'{page!r} is not an approval page URL such as https://owner.github.io/approve/')
    return host


def add_key(label, code, typed, page, path=None, now=None):
    """Store the key in `code` as `label`, for the approval page at `page`, when `typed` is its fingerprint; returns
    the fingerprint."""
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}', label or ''):
        raise ValueError('a label is lowercase letters, digits and dashes, such as iphone')
    host = page_host(page)
    credential, spki = parse_registration(code, host)
    printed = fingerprint(spki)
    if _typed(typed) != _typed(printed):
        raise ValueError(f'the typed fingerprint {typed!r} does not match the key code ({printed}); nothing stored')
    keys = read_keys(path)
    if label in keys:
        raise ValueError(f'a key is already labeled {label}; revoke it or choose another label')
    if any(entry['id'] == _b64e(credential) for entry in keys.values()):
        raise ValueError('this passkey is already registered')
    keys[label] = {'id': _b64e(credential), 'key': _b64e(spki), 'host': host, 'page': page, 'fingerprint': printed,
                   'added': (now or datetime.now(timezone.utc)).isoformat(timespec='seconds'), 'revoked': None}
    _write(keys, path)
    return printed


def revoke_key(label, path=None, now=None):
    keys = read_keys(path)
    if label not in keys:
        raise ValueError(f'no key labeled {label}')
    keys[label]['revoked'] = (now or datetime.now(timezone.utc)).isoformat(timespec='seconds')
    _write(keys, path)


def key_lines(path=None):
    return [f"{label}  {entry['fingerprint']}  {entry['host']}  added {entry['added']}"
            + (f"  REVOKED {entry['revoked']}" if entry['revoked'] else '')
            for label, entry in read_keys(path).items()] or ['no keys registered']


def canonical(number, action, pin, nonce, expires):
    """The exact text a box approval signs and the page shows: facts only, one per line."""
    lines = [VERSION, f'box: {number}', f'action: {action}', f"pin: {pin or 'none'}", f'nonce: {nonce}',
             f'expires: {expires}']
    if not all(PRINTABLE.fullmatch(line) for line in lines):
        raise ValueError('a box field holds a line break or a character outside printable ASCII')
    return '\n'.join(lines) + '\n'


def link(text, page):
    """The link to approval page `page` that shows and signs `text`."""
    return f"{page}#{_b64e(text.encode('ascii'))}"


def check_assertion(code, text, keys):
    """The label of the registered, unrevoked key whose passkey signed `text`, checked in this order: the code's four
    fields (and an optional user handle); a registered credential; the ES256 signature over the authenticator data and
    the SHA-256 of the raw client data, before that data is parsed; the client data's type, exact origin and no
    framing; its challenge, SHA-256 of `text`; and the authenticator data's RP ID hash, user presence and
    verification, and exact length. Raises ValueError at the first failure."""
    from cryptography.exceptions import InvalidSignature  # pylint: disable=import-outside-toplevel
    from cryptography.hazmat.primitives import hashes  # pylint: disable=import-outside-toplevel
    from cryptography.hazmat.primitives.asymmetric import ec  # pylint: disable=import-outside-toplevel
    parts = (code or '').strip().split('.')
    if len(parts) not in (5, 6) or parts[0] != 'p1':
        raise ValueError('an approval code is p1.<id>.<authenticator data>.<client data>.<signature>')
    credential, auth, raw, signature, *_ = (_b64(part) for part in parts[1:])
    found = [(label, entry) for label, entry in keys.items() if entry.get('id') == _b64e(credential)]
    if not found:
        raise ValueError('the approval comes from no registered passkey')
    label, entry = found[0]
    if entry.get('revoked'):
        raise ValueError(f'key {label} is revoked')
    try:
        _key(_b64(entry['key'])).verify(signature, auth + hashlib.sha256(raw).digest(), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as error:
        raise ValueError(f'the signature does not verify with key {label}') from error
    client = _client(raw, 'webauthn.get', entry['host'])
    if _b64(client.get('challenge') or '') != hashlib.sha256(text.encode('utf-8')).digest():
        raise ValueError('the approval signs different text than this box')
    flags = _flags(auth, entry['host'])
    if len(auth) != 37 or flags & (AT | ED):
        raise ValueError('the authenticator data has extra content')
    return label
