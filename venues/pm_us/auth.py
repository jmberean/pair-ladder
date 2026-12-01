"""Polymarket US retail API authentication.

Each keyed request carries three headers: X-PM-Access-Key (key ID), X-PM-Timestamp (Unix
ms) and X-PM-Signature, a base64 Ed25519 signature of f"{timestamp}{METHOD}{path}". The
path excludes the query string and the body is not signed (as in the official
polymarket-us SDK 2.4.1, auth.py). The server accepts timestamps within 30 s.

The secret is base64; a 64-byte value is a seed followed by its public key, and only the
32-byte seed is used.

Credentials come from the macOS Keychain, never from code, config or environment.
"""

from __future__ import annotations

import base64
import subprocess
import time
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


class CredentialError(RuntimeError):
    pass


@dataclass(frozen=True)
class Signer:
    key_id: str
    _key: Ed25519PrivateKey

    @classmethod
    def from_secret(cls, key_id: str, secret_b64: str) -> Signer:
        try:
            raw = base64.b64decode(secret_b64.strip(), validate=True)
        except ValueError as e:
            raise CredentialError("secret is not valid base64") from e
        if len(raw) == 64:
            raw = raw[:32]
        if len(raw) != 32:
            raise CredentialError(f"secret decodes to {len(raw)} bytes, expected 32 or 64")
        return cls(key_id.strip(), Ed25519PrivateKey.from_private_bytes(raw))

    def headers(self, method: str, path: str, ts_ms: int | None = None) -> dict[str, str]:
        if "?" in path:
            raise ValueError("sign the path without its query string")
        ts = str(ts_ms if ts_ms is not None else int(time.time() * 1000))
        sig = self._key.sign(f"{ts}{method.upper()}{path}".encode())
        return {"X-PM-Access-Key": self.key_id, "X-PM-Timestamp": ts,
                "X-PM-Signature": base64.b64encode(sig).decode()}

    def __repr__(self) -> str:  # never print key material
        return f"Signer(key_id={self.key_id[:8]}…)"


def _keychain(service: str, account: str) -> str:
    r = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account,
                        "-w"], capture_output=True, text=True, check=False)
    if r.returncode != 0 or not r.stdout.strip():
        raise CredentialError(
            f"no Keychain item {service!r} for account {account!r}. Add it with:\n"
            f"  security add-generic-password -U -a {account} -s {service} -w")
    return r.stdout.strip()


def load_signer(cfg: dict) -> Signer:
    kc = cfg["us"]["keychain"]
    return Signer.from_secret(_keychain(kc["key_id_service"], kc["account"]),
                              _keychain(kc["secret_service"], kc["account"]))
