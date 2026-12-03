"""WhatsApp Flows end-to-end payload encryption.

Meta encrypts every Flow data-exchange request with a one-off AES-128 key that
is itself wrapped with the clinic's RSA public key. Responses must be encrypted
with the same AES key and a bitwise-inverted copy of the request IV.

Only the standard library and ``cryptography`` are used here so this module
stays import-safe for tests and for the webhook layer.
"""

from __future__ import annotations

import base64
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Union

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class FlowDecryptionError(Exception):
    """Raised when a Flow request cannot be authenticated or decrypted.

    The HTTP layer maps this to ``421 Misdirected Request`` so Meta re-fetches
    the public key and retries with a fresh AES key.
    """


def _normalise_pem(raw: str) -> str:
    value = str(raw or "").strip()
    # Environment variables commonly store PEM newlines as literal ``\n``.
    if "\\n" in value and "-----BEGIN" in value:
        value = value.replace("\\r\\n", "\n").replace("\\n", "\n")
    return value


@lru_cache(maxsize=8)
def _load_private_key_cached(raw: str) -> rsa.RSAPrivateKey:
    value = _normalise_pem(raw)
    if not value:
        raise FlowDecryptionError("missing_private_key")

    try:
        if value.startswith("-----BEGIN"):
            key = serialization.load_pem_private_key(
                value.encode("utf-8"), password=None
            )
        else:
            candidate: Path | None = None
            if len(value) < 4096:
                try:
                    possible = Path(value).expanduser()
                    if possible.is_file():
                        candidate = possible
                except OSError:
                    candidate = None
            if candidate is not None:
                key = serialization.load_pem_private_key(
                    candidate.read_bytes(), password=None
                )
            else:
                # Last resort: base64-encoded DER, handy on hosts that only
                # allow single-line environment values.
                key = serialization.load_der_private_key(
                    base64.b64decode(value), password=None
                )
    except FlowDecryptionError:
        raise
    except Exception as exc:
        raise FlowDecryptionError("invalid_private_key") from exc

    if not isinstance(key, rsa.RSAPrivateKey):
        raise FlowDecryptionError("not_an_rsa_key")
    return key


def load_private_key(private_key: str = "") -> rsa.RSAPrivateKey:
    """Loads (and caches) the clinic's RSA private key.

    Accepts a PEM string, a PEM file path, or base64-encoded DER. When
    ``private_key`` is blank the ``WHATSAPP_FLOW_PRIVATE_KEY`` setting is used.
    """
    if not private_key:
        from config import get_settings

        private_key = get_settings().WHATSAPP_FLOW_PRIVATE_KEY
    return _load_private_key_cached(str(private_key or ""))


def _b64decode(value: Union[str, bytes]) -> bytes:
    if isinstance(value, bytes):
        return base64.b64decode(value)
    return base64.b64decode(str(value))


def decrypt_flow_data(
    encrypted_flow_data: Union[str, bytes],
    encrypted_aes_key: Union[str, bytes],
    initial_vector: Union[str, bytes],
    private_key: str = "",
) -> tuple[bytes, bytes, bytes]:
    """Decrypts a Meta Flow request.

    Returns ``(aes_key, plaintext_bytes, initial_vector)``. Raises
    :class:`FlowDecryptionError` for any malformed or unauthenticated input.
    """
    rsa_key = load_private_key(private_key)

    try:
        aes_key = rsa_key.decrypt(
            _b64decode(encrypted_aes_key),
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
    except FlowDecryptionError:
        raise
    except Exception as exc:
        raise FlowDecryptionError("aes_key_decrypt_failed") from exc

    if len(aes_key) not in (16, 24, 32):
        raise FlowDecryptionError("invalid_aes_key_length")

    try:
        encrypted = _b64decode(encrypted_flow_data)
        iv = _b64decode(initial_vector)
        if len(encrypted) < 16:
            raise FlowDecryptionError("encrypted_payload_too_short")
        if not iv:
            raise FlowDecryptionError("missing_initial_vector")

        tag = encrypted[-16:]
        ciphertext = encrypted[:-16]
        decryptor = Cipher(algorithms.AES(aes_key), modes.GCM(iv, tag)).decryptor()
        plaintext = decryptor.update(ciphertext) + decryptor.finalize()
    except FlowDecryptionError:
        raise
    except Exception as exc:
        raise FlowDecryptionError("flow_data_decrypt_failed") from exc

    return aes_key, plaintext, iv


def decrypt_flow_request(
    encrypted_flow_data: Union[str, bytes],
    encrypted_aes_key: Union[str, bytes],
    initial_vector: Union[str, bytes],
    private_key: str = "",
) -> tuple[bytes, bytes, bytes]:
    """Alias matching Meta's reference implementation naming."""
    return decrypt_flow_data(
        encrypted_flow_data,
        encrypted_aes_key,
        initial_vector,
        private_key,
    )


def flip_initial_vector(initial_vector: bytes) -> bytes:
    """Returns the response IV: every bit of the request IV inverted."""
    return bytes(byte ^ 0xFF for byte in initial_vector)


def encrypt_flow_data(
    aes_key: bytes,
    initial_vector: bytes,
    payload: Any,
) -> str:
    """Encrypts an outgoing Flow payload and returns a Base64 text/plain body."""
    if isinstance(payload, bytes):
        plaintext = payload
    elif isinstance(payload, str):
        plaintext = payload.encode("utf-8")
    else:
        plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )

    flipped_iv = flip_initial_vector(initial_vector)
    try:
        encryptor = Cipher(algorithms.AES(aes_key), modes.GCM(flipped_iv)).encryptor()
        ciphertext = encryptor.update(plaintext) + encryptor.finalize()
    except Exception as exc:
        raise FlowDecryptionError("flow_data_encrypt_failed") from exc

    return base64.b64encode(ciphertext + encryptor.tag).decode("ascii")


def encrypt_flow_response(
    aes_key: bytes,
    initial_vector: bytes,
    payload: Any,
) -> str:
    """Alias matching Meta's reference implementation naming."""
    return encrypt_flow_data(aes_key, initial_vector, payload)


def decrypt_request(
    encrypted_flow_data: Union[str, bytes],
    encrypted_aes_key: Union[str, bytes],
    initial_vector: Union[str, bytes],
    private_key: str = "",
) -> tuple[dict[str, Any], bytes, bytes]:
    """Meta-docs-compatible helper returning ``(json_payload, aes_key, iv)``."""
    aes_key, plaintext, iv = decrypt_flow_data(
        encrypted_flow_data,
        encrypted_aes_key,
        initial_vector,
        private_key,
    )
    payload = json.loads(plaintext.decode("utf-8"))
    return payload, aes_key, iv


def encrypt_response(
    response: Any,
    aes_key: bytes,
    iv: bytes,
) -> str:
    """Meta-docs-compatible helper: ``encrypt_response(response, aes_key, iv)``."""
    return encrypt_flow_data(aes_key, iv, response)
