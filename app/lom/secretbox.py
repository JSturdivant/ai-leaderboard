"""Authenticated encryption at rest for stored secrets and sensitive logs, standard library only.

What it protects: values a copy of the database alone must not reveal (webhook signing secrets, the Chooser log's
request and response bodies). It does not protect against someone who also has LOM_SECRET_KEY: keep that out of the
database's backups and snapshots.

Construction (encrypt-then-MAC, keys derived from LOM_SECRET_KEY with domain separation):
  k_enc, k_mac = HMAC-SHA256(secret_key, "lom/secretbox/v1/enc"), HMAC-SHA256(secret_key, "lom/secretbox/v1/mac")
  keystream    = SHAKE-256(k_enc || nonce)         (a keyed XOF as a stream cipher; fixed-length key and nonce)
  ciphertext   = plaintext XOR keystream
  tag          = HMAC-SHA256(k_mac, "sb1" || nonce || ciphertext)
  stored text  = "sb1." + base64url(nonce[16] || tag[32] || ciphertext)

Rotating LOM_SECRET_KEY already signs everyone out and revokes every API key (they are stored as HMACs under it); it
also makes sealed values unreadable: webhook secrets must be rotated and old Chooser log bodies read as unavailable.
"""

import base64
import hashlib
import hmac
import secrets

from . import settings

PREFIX = "sb1."
_NONCE, _TAG = 16, 32


def _keys():
    root = settings.get().secret_key.encode()
    return (hmac.new(root, b"lom/secretbox/v1/enc", hashlib.sha256).digest(),
            hmac.new(root, b"lom/secretbox/v1/mac", hashlib.sha256).digest())


def _xor(data, k_enc, nonce):
    if not data:
        return b""
    stream = hashlib.shake_256(k_enc + nonce).digest(len(data))
    return (int.from_bytes(data, "little") ^ int.from_bytes(stream, "little")).to_bytes(len(data), "little")


def is_sealed(value):
    return isinstance(value, str) and value.startswith(PREFIX)


def seal(plaintext):
    """The sealed text for a str (or bytes)."""
    pt = plaintext.encode("utf-8") if isinstance(plaintext, str) else bytes(plaintext)
    k_enc, k_mac = _keys()
    nonce = secrets.token_bytes(_NONCE)
    ct = _xor(pt, k_enc, nonce)
    tag = hmac.new(k_mac, b"sb1" + nonce + ct, hashlib.sha256).digest()
    return PREFIX + base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii")


def open_(sealed):
    """The plaintext str, or None if the value was tampered with, is malformed or was sealed under another key."""
    if not is_sealed(sealed):
        return None
    try:
        raw = base64.urlsafe_b64decode(sealed[len(PREFIX):].encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return None
    if len(raw) < _NONCE + _TAG:
        return None
    nonce, tag, ct = raw[:_NONCE], raw[_NONCE:_NONCE + _TAG], raw[_NONCE + _TAG:]
    k_enc, k_mac = _keys()
    if not hmac.compare_digest(tag, hmac.new(k_mac, b"sb1" + nonce + ct, hashlib.sha256).digest()):
        return None
    try:
        return _xor(ct, k_enc, nonce).decode("utf-8")
    except UnicodeDecodeError:
        return None


def reveal(value):
    """A stored value as plaintext: sealed values are opened (None if they cannot be), legacy plaintext passes through."""
    if value is None or not is_sealed(value):
        return value
    return open_(value)
