"""Access to the HTTP endpoints of HeishaMon: web login and HTTPS."""
from __future__ import annotations

import asyncio
import hashlib
import re
import ssl
from functools import lru_cache

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_API_KEY, CONF_CERT_FINGERPRINT, CONF_USE_HTTPS, DOMAIN

_API_KEY_RE = re.compile(r"[0-9a-fA-F]{32}")
_FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}")
_FINGERPRINT_SEPARATORS = re.compile(r"[\s:]")


def normalize_api_key(value: str | None) -> str | None:
    """Return the key in lowercase, "" for no key, None if it is not valid."""
    value = (value or "").strip()
    if not value:
        return ""
    if _API_KEY_RE.fullmatch(value):
        return value.lower()
    return None


def normalize_fingerprint(value: str | None) -> str | None:
    """Return the SHA-256 fingerprint as 64 lowercase hex characters.

    Colons and whitespace are dropped, so "AB:CD:..." as shown by browsers
    and OpenSSL works. "" means no fingerprint, None that it is not valid.
    """
    value = _FINGERPRINT_SEPARATORS.sub("", value or "").lower()
    if not value:
        return ""
    if _FINGERPRINT_RE.fullmatch(value):
        return value
    return None


def api_key_headers(entry: ConfigEntry) -> dict[str, str]:
    """Authorization header for the HeishaMon HTTP endpoints, if a key is set."""
    key = entry.options.get(CONF_API_KEY)
    return {"Authorization": f"Bearer {key}"} if key else {}


@lru_cache(maxsize=8)
def _fingerprint(fingerprint: str) -> aiohttp.Fingerprint:
    """One Fingerprint object per pin: aiohttp keys its connection pool on it."""
    return aiohttp.Fingerprint(bytes.fromhex(fingerprint))


def board_connection(
    entry: ConfigEntry, host: str
) -> tuple[str, bool | aiohttp.Fingerprint]:
    """Base URL of the board and the ``ssl`` argument for aiohttp requests.

    - HTTPS off: ``http://<host>``; ``ssl`` is the default (True), which aiohttp
      ignores for plain HTTP.
    - HTTPS on with a fingerprint: ``https://<host>`` and an
      ``aiohttp.Fingerprint``. aiohttp then skips CA and hostname checks and
      instead requires the SHA-256 of the board's (leaf) certificate to match,
      which is what makes the self-signed certificate of HeishaMon usable.
    - HTTPS on without a fingerprint: ``https://<host>`` and True, i.e. the
      verifying SSL context of the Home Assistant session (certifi CA bundle
      and hostname check), for a certificate uploaded to the board.

    There is no unverified mode and no fallback to HTTP once HTTPS is on.
    """
    if not entry.options.get(CONF_USE_HTTPS):
        return f"http://{host}", True
    fingerprint = entry.options.get(CONF_CERT_FINGERPRINT)
    if fingerprint:
        return f"https://{host}", _fingerprint(fingerprint)
    return f"https://{host}", True


def tls_error(err: Exception, host: str) -> HomeAssistantError | None:
    """Translated error for a certificate problem, None for other errors."""
    if isinstance(err, aiohttp.ServerFingerprintMismatch):
        key = "certificate_fingerprint_mismatch"
    elif isinstance(err, aiohttp.ClientConnectorCertificateError):
        key = "certificate_verification_failed"
    else:
        return None
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={"host": str(host)},
    )


HTTPS_PORT = 443
PROBE_TIMEOUT = 10


def _probe_context() -> ssl.SSLContext:
    """TLS context that accepts any certificate: only for reading its fingerprint."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


async def async_served_fingerprint(host: str, port: int = HTTPS_PORT) -> str:
    """SHA-256 of the certificate the board serves, 64 lowercase hex characters.

    The certificate is not verified here: the caller compares the result with
    a fingerprint the user confirmed. Nothing is sent over the connection.
    Raises OSError (including ssl.SSLError) or TimeoutError when no TLS
    connection can be made.
    """
    async with asyncio.timeout(PROBE_TIMEOUT):
        _reader, writer = await asyncio.open_connection(
            host, port, ssl=_probe_context(), ssl_handshake_timeout=PROBE_TIMEOUT
        )
    try:
        ssl_object = writer.get_extra_info("ssl_object")
        der = ssl_object.getpeercert(binary_form=True) if ssl_object else None
    finally:
        writer.close()
    if not der:
        raise OSError("the board served no certificate")
    return hashlib.sha256(der).hexdigest()
