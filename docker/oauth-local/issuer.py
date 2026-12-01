"""Lokalny wystawca tokenów OAuth 2.0 (client_credentials) wyłącznie dla stacku LOCAL.

Zastępuje tenant Auth0 w lokalnym Compose: wydaje tokeny RS256 dla relacji
next-to-you -> event-ai i event-ai -> MCP next-to-you. Własny klucz i własny
`iss` sprawiają, że tokeny LOCAL nie przechodzą weryfikacji DEV/PROD.

Celowo używa tylko biblioteki standardowej: testy local-infra działają bez
instalowania pakietów, a obraz nie pobiera zależności z PyPI. Nigdy nie loguje
ani nie zwraca wartości sekretów, tokenów ani treści żądań.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

LOGGER = logging.getLogger("oauth-local")
KEY_FILE = "signing_key.pem"
REGISTRY_FILE = "clients.json"
TOKEN_TTL_SECONDS = 300
MAX_BODY_BYTES = 16 * 1024
# DigestInfo SHA-256 dla podpisu RSASSA-PKCS1-v1_5 (RFC 8017, sekcja 9.2).
SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


class ConfigError(Exception):
    """Brak lub błąd konfiguracji; `names` zawiera wyłącznie nazwy pozycji."""

    def __init__(self, names: list[str]):
        super().__init__(", ".join(names))
        self.names = names


@dataclass(frozen=True)
class RsaKey:
    n: int
    e: int
    d: int

    @property
    def size(self) -> int:
        return (self.n.bit_length() + 7) // 8

    @property
    def kid(self) -> str:
        digest = hashlib.sha256(_int_bytes(self.n) + _int_bytes(self.e)).digest()
        return b64url(digest)[:16]

    def jwk(self) -> dict[str, str]:
        return {
            "kty": "RSA",
            "use": "sig",
            "alg": "RS256",
            "kid": self.kid,
            "n": b64url(_int_bytes(self.n)),
            "e": b64url(_int_bytes(self.e)),
        }

    def sign(self, message: bytes) -> bytes:
        encoded = _pkcs1_v15_encode(message, self.size)
        return pow(int.from_bytes(encoded, "big"), self.d, self.n).to_bytes(self.size, "big")


@dataclass(frozen=True)
class Client:
    client_id: str
    secret_sha256: str
    audience: str
    scopes: tuple[str, ...]
    secret_name: str


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_bytes(value: int) -> bytes:
    return value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")


def _pkcs1_v15_encode(message: bytes, size: int) -> bytes:
    digest_info = SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    padding = size - len(digest_info) - 3
    if padding < 8:
        raise ValueError("klucz RSA jest za krótki dla RS256")
    return b"\x00\x01" + b"\xff" * padding + b"\x00" + digest_info


def _der_read(data: bytes, offset: int) -> tuple[int, bytes, int]:
    tag = data[offset]
    length = data[offset + 1]
    offset += 2
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(data[offset:offset + count], "big")
        offset += count
    end = offset + length
    if end > len(data):
        raise ValueError("uszkodzony DER")
    return tag, data[offset:end], end


def _der_children(data: bytes) -> list[tuple[int, bytes]]:
    items, offset = [], 0
    while offset < len(data):
        tag, value, offset = _der_read(data, offset)
        items.append((tag, value))
    return items


def parse_private_key(pem: str) -> RsaKey:
    """Czyta klucz RSA PEM w formacie PKCS#1 albo PKCS#8 (domyślny OpenSSL 3+)."""
    match = re.search(r"-----BEGIN (RSA )?PRIVATE KEY-----(.+?)-----END (RSA )?PRIVATE KEY-----", pem, re.S)
    if not match:
        raise ValueError("oczekiwano klucza RSA PEM")
    der = base64.b64decode("".join(match.group(2).split()))
    tag, body, _ = _der_read(der, 0)
    children = _der_children(body)
    if match.group(1) is None:
        # PKCS#8: SEQUENCE { version, AlgorithmIdentifier, OCTET STRING { RSAPrivateKey } }
        if len(children) < 3 or children[2][0] != 0x04:
            raise ValueError("nieobsługiwany klucz PKCS#8")
        _, body, _ = _der_read(children[2][1], 0)
        children = _der_children(body)
    integers = [int.from_bytes(value, "big") for tag, value in children if tag == 0x02]
    if len(integers) < 4:
        raise ValueError("niepełny klucz RSA")
    _, n, e, d = integers[:4]
    if n.bit_length() < 2048:
        raise ValueError("klucz RSA krótszy niż 2048 bitów")
    return RsaKey(n=n, e=e, d=d)


def load_clients(path: Path) -> dict[str, Client]:
    document = json.loads(path.read_text(encoding="utf-8"))
    clients: dict[str, Client] = {}
    missing: list[str] = []
    for entry in document.get("clients", []):
        secret_name = str(entry.get("secret_name") or "")
        id_name = str(entry.get("client_id_name") or "")
        if not entry.get("client_id"):
            missing.append(id_name or "client_id")
            continue
        if not entry.get("secret_sha256"):
            missing.append(secret_name or "client_secret")
            continue
        clients[entry["client_id"]] = Client(
            client_id=entry["client_id"],
            secret_sha256=entry["secret_sha256"],
            audience=entry["audience"],
            scopes=tuple(entry.get("scopes", [])),
            secret_name=secret_name,
        )
    if missing:
        raise ConfigError(missing)
    if not clients:
        raise ConfigError([f"oauth-local/{REGISTRY_FILE}: brak klientów"])
    return clients


def load_state(config_dir: Path) -> tuple[RsaKey, dict[str, Client]]:
    missing = [f"oauth-local/{name}" for name in (KEY_FILE, REGISTRY_FILE)
               if not (config_dir / name).is_file() or (config_dir / name).stat().st_size == 0]
    if missing:
        raise ConfigError(missing)
    try:
        key = parse_private_key((config_dir / KEY_FILE).read_text(encoding="ascii"))
    except (ValueError, UnicodeDecodeError) as error:
        raise ConfigError([f"oauth-local/{KEY_FILE} ({error})"]) from None
    try:
        clients = load_clients(config_dir / REGISTRY_FILE)
    except (ValueError, KeyError, TypeError) as error:
        raise ConfigError([f"oauth-local/{REGISTRY_FILE} (niepoprawny format: {type(error).__name__})"]) from None
    return key, clients


def issue_token(key: RsaKey, issuer: str, client: Client, scopes: tuple[str, ...], now: int | None = None) -> str:
    issued_at = int(time.time()) if now is None else now
    header = {"alg": "RS256", "typ": "JWT", "kid": key.kid}
    payload = {
        "iss": issuer,
        "sub": f"{client.client_id}@clients",
        "aud": client.audience,
        "azp": client.client_id,
        "iat": issued_at,
        "exp": issued_at + TOKEN_TTL_SECONDS,
        "jti": uuid.uuid4().hex,
        "scope": " ".join(scopes),
        "gty": "client-credentials",
    }
    signing_input = ".".join(
        b64url(json.dumps(part, separators=(",", ":")).encode()) for part in (header, payload)
    ).encode("ascii")
    return signing_input.decode("ascii") + "." + b64url(key.sign(signing_input))


class TokenError(Exception):
    def __init__(self, status: int, error: str, description: str, log_detail: str | None = None):
        super().__init__(description)
        self.status, self.error, self.description = status, error, description
        self.log_detail = log_detail or description


def authorize(clients: dict[str, Client], params: dict[str, str]) -> tuple[Client, tuple[str, ...]]:
    """Waliduje żądanie client_credentials; zwraca klienta i przyznane scope."""
    if params.get("grant_type") != "client_credentials":
        raise TokenError(400, "unsupported_grant_type", "only client_credentials is supported")
    client = clients.get(params.get("client_id", ""))
    supplied = hashlib.sha256(params.get("client_secret", "").encode()).hexdigest()
    if client is None:
        raise TokenError(401, "invalid_client", "client authentication failed", "nieznany client_id")
    if not hmac.compare_digest(supplied, client.secret_sha256):
        raise TokenError(401, "invalid_client", "client authentication failed",
                         f"sekret nie zgadza się z rejestrem (wpis {client.secret_name})")
    if params.get("audience") != client.audience:
        raise TokenError(403, "access_denied", "audience not allowed for this client",
                         f"audience spoza rejestru dla {client.secret_name}")
    requested = tuple(params.get("scope", "").split())
    if not requested:
        return client, client.scopes
    if any(scope not in client.scopes for scope in requested):
        raise TokenError(400, "invalid_scope", "scope not allowed for this client",
                         f"scope spoza rejestru dla {client.secret_name}")
    return client, requested


def parse_token_request(content_type: str, body: bytes, authorization: str | None) -> dict[str, str]:
    if content_type.split(";")[0].strip().lower() == "application/json":
        try:
            document = json.loads(body or b"{}")
        except ValueError:
            raise TokenError(400, "invalid_request", "malformed JSON body") from None
        if not isinstance(document, dict):
            raise TokenError(400, "invalid_request", "malformed JSON body")
        params = {key: str(value) for key, value in document.items() if isinstance(value, (str, int))}
    else:
        params = {key: values[0] for key, values in parse_qs(body.decode("utf-8", "replace")).items()}
    if authorization and authorization.lower().startswith("basic "):
        try:
            client_id, _, secret = base64.b64decode(authorization[6:]).decode().partition(":")
        except ValueError:
            raise TokenError(401, "invalid_client", "malformed basic credentials") from None
        params.setdefault("client_id", client_id)
        params.setdefault("client_secret", secret)
    return params


class Handler(BaseHTTPRequestHandler):
    server_version = "oauth-local"
    sys_version = ""
    config_dir = Path("/run/oauth-local")
    issuer = "http://oauth-local:9400/"

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - sygnatura bazowa
        # Domyślny log zawiera pełną linię żądania; zapisujemy tylko metodę, ścieżkę i status.
        return

    def _send(self, status: int, document: dict) -> None:
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        LOGGER.info("%s %s -> %s", self.command, self.path.split("?")[0], status)

    def _base_url(self) -> str:
        return self.issuer.rstrip("/")

    def do_GET(self) -> None:  # noqa: N802 - API http.server
        path = self.path.split("?")[0]
        if path == "/health":
            try:
                load_state(self.config_dir)
            except ConfigError as error:
                LOGGER.error("Konfiguracja niekompletna, uruchom make secrets-init: %s", ", ".join(error.names))
                self._send(503, {"status": "unavailable", "missing": error.names})
                return
            self._send(200, {"status": "ok"})
        elif path == "/.well-known/jwks.json":
            try:
                key, _ = load_state(self.config_dir)
            except ConfigError as error:
                self._send(503, {"error": "temporarily_unavailable", "missing": error.names})
                return
            self._send(200, {"keys": [key.jwk()]})
        elif path == "/.well-known/openid-configuration":
            base = self._base_url()
            self._send(200, {
                "issuer": self.issuer,
                "jwks_uri": f"{base}/.well-known/jwks.json",
                "token_endpoint": f"{base}/oauth/token",
                "grant_types_supported": ["client_credentials"],
                "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
                "id_token_signing_alg_values_supported": ["RS256"],
            })
        else:
            self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - API http.server
        if self.path.split("?")[0] != "/oauth/token":
            self._send(404, {"error": "not_found"})
            return
        try:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise TokenError(400, "invalid_request", "invalid Content-Length") from None
            if length < 0:
                raise TokenError(400, "invalid_request", "invalid Content-Length")
            if length > MAX_BODY_BYTES:
                raise TokenError(413, "invalid_request", "request body too large")
            body = self.rfile.read(length)
            params = parse_token_request(self.headers.get("Content-Type", ""), body, self.headers.get("Authorization"))
            try:
                key, clients = load_state(self.config_dir)
            except ConfigError as error:
                LOGGER.error("Token niewydany, konfiguracja niekompletna: %s", ", ".join(error.names))
                self._send(503, {"error": "temporarily_unavailable", "missing": error.names})
                return
            client, scopes = authorize(clients, params)
        except TokenError as error:
            LOGGER.warning("Token odrzucony: %s (%s)", error.error, error.log_detail)
            self._send(error.status, {"error": error.error, "error_description": error.description})
            return
        token = issue_token(key, self.issuer, client, scopes)
        self._send(200, {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": TOKEN_TTL_SECONDS,
            "scope": " ".join(scopes),
        })


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    issuer = os.environ.get("OAUTH_LOCAL_ISSUER", "").strip()
    if not issuer:
        LOGGER.error("Brak OAUTH_LOCAL_ISSUER")
        return 2
    Handler.issuer = issuer
    Handler.config_dir = Path(os.environ.get("OAUTH_LOCAL_DIR", "/run/oauth-local"))
    port = int(os.environ.get("OAUTH_LOCAL_PORT", "9400"))
    try:
        load_state(Handler.config_dir)
        LOGGER.info("Wystawca LOCAL gotowy: %s", issuer)
    except ConfigError as error:
        # Bez awarii kontenera: healthcheck pokaże brak, a stack bez AI działa dalej.
        LOGGER.error("Konfiguracja niekompletna, uruchom make secrets-init: %s", ", ".join(error.names))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
