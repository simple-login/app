#!/usr/bin/env python3
"""Create the keys a self-hosted SimpleLogin needs, if they don't exist yet.

Reads the same environment variables as app/config.py:
  DKIM_PRIVATE_KEY_PATH    DKIM signing key (skipped when unset)
  OPENID_PRIVATE_KEY_PATH  OpenID id_token signing key (default local_data/jwtRS256.key)
  OPENID_PUBLIC_KEY_PATH   its public key (default local_data/jwtRS256.key.pub)
  GNUPGHOME                GnuPG home directory, created with mode 700 when set
  EMAIL_DOMAIN             only used to print the DKIM DNS record
  DKIM_KEY_SIZE            DKIM key length, default 1024 (see README: some registrars
                           don't handle the long TXT record of a 2048-bit key)

Existing files are never overwritten, so it is safe to run on every start
(e.g. as a one-shot container before the app starts). It does not import
app.config on purpose: that module reads the key files at import time.

Usage: python scripts/generate_keys.py
"""

import base64
import os
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
OPENID_KEY_SIZE = 2048
DEFAULT_DKIM_KEY_SIZE = 1024


def get_abs_path(file_path: str) -> str:
    """Same rule as app.config.get_abs_path: relative paths are relative to ROOT_DIR."""
    return file_path if file_path.startswith("/") else os.path.join(ROOT_DIR, file_path)


def ensure_key_pair(private_path: str, public_path: str | None, key_size: int):
    """Load the private key at private_path, or create it. Write the public key if missing."""
    os.makedirs(os.path.dirname(private_path) or ".", exist_ok=True)
    if os.path.exists(private_path):
        with open(private_path, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        # 0o600 from the start: the key is never readable by others, even briefly
        fd = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        print(f"Generated {private_path}")
    if public_path and not os.path.exists(public_path):
        with open(public_path, "wb") as f:
            f.write(
                key.public_key().public_bytes(
                    serialization.Encoding.PEM,
                    serialization.PublicFormat.SubjectPublicKeyInfo,
                )
            )
        print(f"Generated {public_path}")
    return key


def dkim_dns_value(key) -> str:
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return "v=DKIM1; k=rsa; p=" + base64.b64encode(der).decode()


def main() -> int:
    gnupg_home = os.environ.get("GNUPGHOME")
    if gnupg_home:
        gnupg_home = get_abs_path(gnupg_home)
        os.makedirs(gnupg_home, mode=0o700, exist_ok=True)
        os.chmod(gnupg_home, 0o700)

    ensure_key_pair(
        get_abs_path(
            os.environ.get("OPENID_PRIVATE_KEY_PATH", "local_data/jwtRS256.key")
        ),
        get_abs_path(
            os.environ.get("OPENID_PUBLIC_KEY_PATH", "local_data/jwtRS256.key.pub")
        ),
        OPENID_KEY_SIZE,
    )

    dkim_path = os.environ.get("DKIM_PRIVATE_KEY_PATH")
    if not dkim_path:
        print("DKIM_PRIVATE_KEY_PATH is not set, skipping the DKIM key")
        return 0
    dkim_path = get_abs_path(dkim_path)
    dkim_key_size = int(os.environ.get("DKIM_KEY_SIZE", DEFAULT_DKIM_KEY_SIZE))
    key = ensure_key_pair(
        dkim_path, os.path.splitext(dkim_path)[0] + ".pub.key", dkim_key_size
    )
    domain = os.environ.get("EMAIL_DOMAIN", "<your-domain>")
    print(f'DKIM DNS record: dkim._domainkey.{domain} TXT "{dkim_dns_value(key)}"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
