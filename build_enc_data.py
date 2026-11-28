import base64
import hashlib
import json
import os
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

INPUT_FILE = Path("data.json")
OUTPUT_FILE = Path("data.enc.json")
ITERATIONS = 100_000


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def encrypt_for_radar(raw_bytes: bytes, username: str, password: str, iterations: int = ITERATIONS) -> dict:
    salt = os.urandom(16)
    iv = os.urandom(12)
    secret = f"{username}\n{password}".encode("utf-8")

    key = hashlib.pbkdf2_hmac(
        "sha256",
        secret,
        salt,
        iterations=iterations,
        dklen=32,
    )
    # AESGCM.encrypt returns ciphertext + 16-byte tag appended, matching Web Crypto AES-GCM
    ct_with_tag = AESGCM(key).encrypt(iv, raw_bytes, associated_data=None)

    return {
        "v": 1,
        "alg": "AES-GCM",
        "kdf": "PBKDF2-SHA256",
        "iter": iterations,
        "salt": b64url(salt),
        "iv": b64url(iv),
        "ct": b64url(ct_with_tag),
    }


def main() -> None:
    username = os.environ.get("RADAR_USER", "").strip()
    password = os.environ.get("RADAR_PASS", "")
    if not username or not password:
        raise RuntimeError("Set both RADAR_USER and RADAR_PASS environment variables.")

    if not INPUT_FILE.exists():
        raise FileNotFoundError(f"Missing {INPUT_FILE}")

    parsed = json.loads(INPUT_FILE.read_text(encoding="utf-8"))
    minified = json.dumps(parsed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    envelope = encrypt_for_radar(minified, username, password)
    OUTPUT_FILE.write_text(json.dumps(envelope, indent=2), encoding="utf-8")
    print(f"Wrote {OUTPUT_FILE} ({len(minified)} bytes -> {len(envelope['ct'])} base64 chars)")


if __name__ == "__main__":
    main()