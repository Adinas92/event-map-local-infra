"""Testy lokalnego wystawcy tokenów S2S (ADR 0025): rejestr, klucz, tokeny i HTTP."""

import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

REPO = Path(__file__).resolve().parents[1]
ISSUER = "http://oauth-local:9400/"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


issuer = load_module("oauth_local_issuer", REPO / "docker/oauth-local/issuer.py")
registry = load_module("oauth_local_registry", REPO / "bin/oauth_local.py")


def b64decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def verify(token, jwk, expected_issuer, audience):
    """Niezależna weryfikacja RS256 kluczem publicznym JWK (jak konsument tokenu)."""
    head, payload, signature = token.split(".")
    header = json.loads(b64decode(head))
    if header.get("alg") != "RS256" or header.get("kid") != jwk["kid"]:
        return None
    n = int.from_bytes(b64decode(jwk["n"]), "big")
    e = int.from_bytes(b64decode(jwk["e"]), "big")
    size = (n.bit_length() + 7) // 8
    decoded = pow(int.from_bytes(b64decode(signature), "big"), e, n).to_bytes(size, "big")
    expected = issuer._pkcs1_v15_encode(f"{head}.{payload}".encode(), size)
    claims = json.loads(b64decode(payload))
    if decoded != expected or claims["iss"] != expected_issuer or claims["aud"] != audience:
        return None
    return claims


class SecretsRootMixin:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "secrets"
        self.root.mkdir(mode=0o700)

    def run_registry(self, command):
        return subprocess.run(
            [sys.executable, str(REPO / "bin/oauth_local.py"), command, str(self.root)],
            capture_output=True, text=True,
        )

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)


class RegistryTest(SecretsRootMixin, unittest.TestCase):
    def test_sync_generates_key_clients_and_hashed_registry_without_printing_values(self):
        result = self.run_registry("sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        key = self.root / "oauth-local/signing_key.pem"
        document = json.loads((self.root / "oauth-local/clients.json").read_text())
        for path in [key, self.root / "oauth-local/clients.json",
                     self.root / "next-to-you/NTY_EVENTMAP_AI_OAUTH_CLIENT_SECRET",
                     self.root / "event-ai/NTY_MCP_OAUTH_CLIENT_SECRET"]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
        self.assertEqual(stat.S_IMODE((self.root / "oauth-local").stat().st_mode), 0o700)
        for entry in document["clients"]:
            secret = (self.root / entry["secret_name"]).read_text()
            self.assertEqual(entry["secret_sha256"], hashlib.sha256(secret.encode()).hexdigest())
            self.assertNotIn(secret, json.dumps(document))
            self.assertNotIn(secret, result.stdout)
            client_id = (self.root / entry["client_id_name"]).read_text()
            self.assertTrue(client_id.startswith("local-"))
        self.assertEqual(self.run_registry("check").returncode, 0)

    def test_sync_keeps_existing_values_such_as_dev_credentials(self):
        self.write("next-to-you/NTY_EVENTMAP_AI_OAUTH_CLIENT_ID", "synthetic-dev-client\n")
        self.write("next-to-you/NTY_EVENTMAP_AI_OAUTH_CLIENT_SECRET", "synthetic-dev-secret")
        self.assertEqual(self.run_registry("sync").returncode, 0)
        before = (self.root / "oauth-local/signing_key.pem").read_bytes()
        self.assertEqual(self.run_registry("sync").returncode, 0)
        self.assertEqual((self.root / "oauth-local/signing_key.pem").read_bytes(), before)
        self.assertEqual((self.root / "next-to-you/NTY_EVENTMAP_AI_OAUTH_CLIENT_SECRET").read_text(), "synthetic-dev-secret")
        entry = json.loads((self.root / "oauth-local/clients.json").read_text())["clients"][0]
        self.assertEqual(entry["client_id"], "synthetic-dev-client")
        self.assertEqual(entry["secret_sha256"], hashlib.sha256(b"synthetic-dev-secret").hexdigest())

    def test_check_names_missing_and_stale_entries_without_values(self):
        result = self.run_registry("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING oauth-local/signing_key.pem", result.stdout)
        self.assertIn("MISSING event-ai/NTY_MCP_OAUTH_CLIENT_SECRET", result.stdout)
        self.run_registry("sync")
        self.write("event-ai/NTY_MCP_OAUTH_CLIENT_SECRET", "synthetic-rotated-secret")
        result = self.run_registry("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISMATCH", result.stdout)
        self.assertIn("event-ai/NTY_MCP_OAUTH_CLIENT_SECRET", result.stdout)
        self.assertNotIn("synthetic-rotated-secret", result.stdout)

    def test_check_names_missing_event_image_client_without_values(self):
        # R17: generowanie zdjęcia wydarzenia ma własnego klienta next-to-you; brak pliku daje nazwę pozycji.
        self.run_registry("sync")
        (self.root / "next-to-you/NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_SECRET").unlink()
        result = self.run_registry("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING next-to-you/NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_SECRET", result.stdout)
        self.run_registry("sync")
        self.assertEqual(self.run_registry("check").returncode, 0)
        self.write("next-to-you/NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_SECRET", "synthetic-rotated-image-secret")
        result = self.run_registry("check")
        self.assertIn("MISMATCH", result.stdout)
        self.assertIn("next-to-you/NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_SECRET", result.stdout)
        self.assertNotIn("synthetic-rotated-image-secret", result.stdout)

    def test_check_names_missing_chat_summary_client_without_values(self):
        # R19: streszczanie historii czatu ma własnego klienta next-to-you; brak pliku daje nazwę pozycji.
        self.run_registry("sync")
        (self.root / "next-to-you/NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_SECRET").unlink()
        result = self.run_registry("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING next-to-you/NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_SECRET", result.stdout)
        self.run_registry("sync")
        self.assertEqual(self.run_registry("check").returncode, 0)
        self.write("next-to-you/NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_SECRET", "synthetic-rotated-summary-secret")
        result = self.run_registry("check")
        self.assertIn("MISMATCH", result.stdout)
        self.assertIn("next-to-you/NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_SECRET", result.stdout)
        self.assertNotIn("synthetic-rotated-summary-secret", result.stdout)

    def test_check_names_missing_ingest_client_without_values(self):
        # R9: ingest event-ai -> next-to-you ma własnego klienta; brak pliku daje nazwę pozycji.
        self.run_registry("sync")
        (self.root / "event-ai/NTY_INGESTION_OAUTH_CLIENT_SECRET").unlink()
        result = self.run_registry("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING event-ai/NTY_INGESTION_OAUTH_CLIENT_SECRET", result.stdout)
        self.run_registry("sync")
        self.assertEqual(self.run_registry("check").returncode, 0)
        self.write("event-ai/NTY_INGESTION_OAUTH_CLIENT_SECRET", "synthetic-rotated-ingest-secret")
        result = self.run_registry("check")
        self.assertIn("MISMATCH", result.stdout)
        self.assertIn("event-ai/NTY_INGESTION_OAUTH_CLIENT_SECRET", result.stdout)
        self.assertNotIn("synthetic-rotated-ingest-secret", result.stdout)

    def test_bin_secrets_check_full_ai_reports_registry(self):
        env = {**os.environ, "EVENT_MAP_SECRETS_DIR": str(self.root), "EVENT_MAP_ENV_FILE": str(self.root / "none.env")}
        secrets_tool = str(REPO / "bin/secrets")
        before = subprocess.run([secrets_tool, "check", "full-ai"], env=env, capture_output=True, text=True)
        # check nie generuje plików, więc widzi braki klucza i klientów.
        self.assertIn("MISSING oauth-local/signing_key.pem", before.stdout)
        self.assertFalse((self.root / "oauth-local/clients.json").exists())
        self.assertEqual(subprocess.run([secrets_tool, "init"], env=env, capture_output=True).returncode, 0)
        result = subprocess.run([secrets_tool, "check", "full-ai"], env=env, capture_output=True, text=True)
        # po init brakuje tylko klucza dostawcy LLM.
        self.assertNotIn("NTY_MCP_OAUTH", result.stdout)
        self.assertNotIn("NTY_EVENT_IMAGE_GENERATION", result.stdout)
        self.assertNotIn("NTY_AI_CHAT_HISTORY_SUMMARY", result.stdout)
        self.assertNotIn("MISMATCH", result.stdout)
        self.assertIn("MISSING ai-provider", result.stdout)


class IssuerTest(SecretsRootMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.write("next-to-you/NTY_EVENTMAP_AI_OAUTH_CLIENT_ID", "synthetic-nty")
        self.write("next-to-you/NTY_EVENTMAP_AI_OAUTH_CLIENT_SECRET", "synthetic-nty-secret")
        self.write("event-ai/NTY_MCP_OAUTH_CLIENT_ID", "synthetic-ai")
        self.write("event-ai/NTY_MCP_OAUTH_CLIENT_SECRET", "synthetic-ai-secret")
        self.assertEqual(self.run_registry("sync").returncode, 0)
        self.config = self.root / "oauth-local"
        self.key, self.clients = issuer.load_state(self.config)

    def params(self, **overrides):
        base = {"grant_type": "client_credentials", "client_id": "synthetic-nty",
                "client_secret": "synthetic-nty-secret", "audience": "https://event-map-ai/api",  # pragma: allowlist secret -- synthetic test credential
                "scope": "ai:event-search"}
        return {**base, **overrides}

    def test_token_is_verifiable_rs256_with_local_issuer_audience_and_scope(self):
        client, scopes = issuer.authorize(self.clients, self.params())
        token = issuer.issue_token(self.key, ISSUER, client, scopes, now=1_000)
        claims = verify(token, self.key.jwk(), ISSUER, "https://event-map-ai/api")
        self.assertIsNotNone(claims)
        self.assertEqual(claims["scope"], "ai:event-search")
        self.assertEqual(claims["exp"] - claims["iat"], issuer.TOKEN_TTL_SECONDS)
        self.assertEqual(claims["sub"], "synthetic-nty@clients")

    def test_local_token_is_rejected_by_other_issuer_or_key(self):
        client, scopes = issuer.authorize(self.clients, self.params())
        token = issuer.issue_token(self.key, ISSUER, client, scopes)
        self.assertIsNone(verify(token, self.key.jwk(), "https://dev-tenant.invalid/", "https://event-map-ai/api"))
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        other_key = Path(other.name) / "k.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
                        "-out", str(other_key)], check=True, capture_output=True)
        foreign = issuer.parse_private_key(other_key.read_text())
        self.assertIsNone(verify(token, foreign.jwk(), ISSUER, "https://event-map-ai/api"))

    def test_authorize_rejects_bad_client_audience_scope_and_grant(self):
        cases = [
            (self.params(client_secret="wrong"), 401, "invalid_client"),  # pragma: allowlist secret -- synthetic test credential
            (self.params(client_id="unknown"), 401, "invalid_client"),
            (self.params(audience="https://next-to-you/api"), 403, "access_denied"),
            (self.params(scope="events:search"), 400, "invalid_scope"),
            (self.params(grant_type="password"), 400, "unsupported_grant_type"),
        ]
        for params, status, error in cases:
            with self.subTest(error=error, params=sorted(params)):
                with self.assertRaises(issuer.TokenError) as raised:
                    issuer.authorize(self.clients, params)
                self.assertEqual((raised.exception.status, raised.exception.error), (status, error))
                self.assertNotIn("synthetic-nty-secret", raised.exception.log_detail)
        with self.assertRaises(issuer.TokenError) as raised:
            issuer.authorize(self.clients, self.params(client_secret="wrong"))  # pragma: allowlist secret -- synthetic test credential
        self.assertIn("next-to-you/NTY_EVENTMAP_AI_OAUTH_CLIENT_SECRET", raised.exception.log_detail)

    def ingest_params(self, **overrides):
        entry = next(c for c in json.loads((self.config / "clients.json").read_text())["clients"]
                     if c["client_id_name"] == "event-ai/NTY_INGESTION_OAUTH_CLIENT_ID")
        base = {"grant_type": "client_credentials", "client_id": entry["client_id"],
                "client_secret": (self.root / "event-ai/NTY_INGESTION_OAUTH_CLIENT_SECRET").read_text(),
                "audience": "https://next-to-you/api", "scope": "events:ingest"}
        return {**base, **overrides}

    def test_ingest_client_gets_events_ingest_token_for_next_to_you_audience(self):
        client, scopes = issuer.authorize(self.clients, self.ingest_params())
        token = issuer.issue_token(self.key, ISSUER, client, scopes, now=1_000)
        claims = verify(token, self.key.jwk(), ISSUER, "https://next-to-you/api")
        self.assertIsNotNone(claims)
        self.assertEqual(claims["scope"], "events:ingest")
        _, default_scopes = issuer.authorize(self.clients, self.ingest_params(scope=""))
        self.assertEqual(default_scopes, ("events:ingest",))

    def image_params(self, **overrides):
        entry = next(c for c in json.loads((self.config / "clients.json").read_text())["clients"]
                     if c["client_id_name"] == "next-to-you/NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_ID")
        base = {"grant_type": "client_credentials", "client_id": entry["client_id"],
                "client_secret": (self.root / "next-to-you/NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_SECRET").read_text(),
                "audience": "https://event-map-ai/api", "scope": "event-image.generate"}
        return {**base, **overrides}

    def test_event_image_client_gets_only_generation_scope_for_event_ai_audience(self):
        client, scopes = issuer.authorize(self.clients, self.image_params())
        token = issuer.issue_token(self.key, ISSUER, client, scopes, now=1_000)
        claims = verify(token, self.key.jwk(), ISSUER, "https://event-map-ai/api")
        self.assertIsNotNone(claims)
        self.assertEqual(claims["scope"], "event-image.generate")
        _, default_scopes = issuer.authorize(self.clients, self.image_params(scope=""))
        self.assertEqual(default_scopes, ("event-image.generate",))

    def test_event_image_client_is_limited_to_its_audience_scope_and_secret(self):
        cases = [
            (self.image_params(audience="https://next-to-you/api"), 403, "access_denied"),
            (self.image_params(scope="ai:event-search"), 400, "invalid_scope"),
            (self.image_params(scope="event-data.search-project"), 400, "invalid_scope"),
            (self.image_params(scope="event-image.generate ai:event-search"), 400, "invalid_scope"),
            (self.image_params(client_secret="wrong"), 401, "invalid_client"),  # pragma: allowlist secret -- synthetic test credential
        ]
        for params, status, error in cases:
            with self.subTest(error=error, scope=params["scope"], audience=params["audience"]):
                with self.assertRaises(issuer.TokenError) as raised:
                    issuer.authorize(self.clients, params)
                self.assertEqual((raised.exception.status, raised.exception.error), (status, error))

    def test_search_client_cannot_request_generation_scope(self):
        with self.assertRaises(issuer.TokenError) as raised:
            issuer.authorize(self.clients, self.params(scope="event-image.generate"))
        self.assertEqual((raised.exception.status, raised.exception.error), (400, "invalid_scope"))

    def summary_params(self, **overrides):
        entry = next(c for c in json.loads((self.config / "clients.json").read_text())["clients"]
                     if c["client_id_name"] == "next-to-you/NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_ID")
        base = {"grant_type": "client_credentials", "client_id": entry["client_id"],
                "client_secret": (self.root / "next-to-you/NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_SECRET").read_text(),
                "audience": "https://event-map-ai/api", "scope": "ai-chat.summarize"}
        return {**base, **overrides}

    def test_chat_summary_client_gets_only_summarize_scope_for_event_ai_audience(self):
        client, scopes = issuer.authorize(self.clients, self.summary_params())
        token = issuer.issue_token(self.key, ISSUER, client, scopes, now=1_000)
        claims = verify(token, self.key.jwk(), ISSUER, "https://event-map-ai/api")
        self.assertIsNotNone(claims)
        self.assertEqual(claims["scope"], "ai-chat.summarize")
        _, default_scopes = issuer.authorize(self.clients, self.summary_params(scope=""))
        self.assertEqual(default_scopes, ("ai-chat.summarize", "evi.daily-digest"))

    def test_chat_summary_client_gets_daily_digest_scope_for_r20(self):
        client, scopes = issuer.authorize(self.clients, self.summary_params(scope="evi.daily-digest"))
        token = issuer.issue_token(self.key, ISSUER, client, scopes, now=1_000)
        claims = verify(token, self.key.jwk(), ISSUER, "https://event-map-ai/api")
        self.assertIsNotNone(claims)
        self.assertEqual(claims["scope"], "evi.daily-digest")

    def test_chat_summary_client_is_limited_to_its_audience_scope_and_secret(self):
        cases = [
            (self.summary_params(audience="https://next-to-you/api"), 403, "access_denied"),
            (self.summary_params(scope="ai:event-search"), 400, "invalid_scope"),
            (self.summary_params(scope="event-data.search-project"), 400, "invalid_scope"),
            (self.summary_params(scope="event-image.generate"), 400, "invalid_scope"),
            (self.summary_params(scope="ai-chat.summarize ai:event-search"), 400, "invalid_scope"),
            (self.summary_params(client_secret="wrong"), 401, "invalid_client"),  # pragma: allowlist secret -- synthetic test credential
        ]
        for params, status, error in cases:
            with self.subTest(error=error, scope=params["scope"], audience=params["audience"]):
                with self.assertRaises(issuer.TokenError) as raised:
                    issuer.authorize(self.clients, params)
                self.assertEqual((raised.exception.status, raised.exception.error), (status, error))

    def test_other_clients_cannot_request_summarize_scope(self):
        for params in (self.params(scope="ai-chat.summarize"), self.image_params(scope="ai-chat.summarize")):
            with self.subTest(client_id=params["client_id"]):
                with self.assertRaises(issuer.TokenError) as raised:
                    issuer.authorize(self.clients, params)
                self.assertEqual((raised.exception.status, raised.exception.error), (400, "invalid_scope"))

    def test_ingest_client_is_limited_to_its_audience_scope_and_secret(self):
        cases = [
            (self.ingest_params(audience="https://event-map-ai/api"), 403, "access_denied"),
            (self.ingest_params(scope="events:search"), 400, "invalid_scope"),
            (self.ingest_params(scope="ai:event-search"), 400, "invalid_scope"),
            (self.ingest_params(client_secret="wrong"), 401, "invalid_client"),  # pragma: allowlist secret -- synthetic test credential
        ]
        for params, status, error in cases:
            with self.subTest(error=error, scope=params["scope"], audience=params["audience"]):
                with self.assertRaises(issuer.TokenError) as raised:
                    issuer.authorize(self.clients, params)
                self.assertEqual((raised.exception.status, raised.exception.error), (status, error))
        with self.assertRaises(issuer.TokenError) as raised:
            issuer.authorize(self.clients, self.ingest_params(client_secret="wrong"))  # pragma: allowlist secret -- synthetic test credential
        self.assertIn("event-ai/NTY_INGESTION_OAUTH_CLIENT_SECRET", raised.exception.log_detail)
        self.assertNotIn("synthetic-ai-secret", raised.exception.log_detail)

    def test_ingest_token_signature_is_not_valid_for_other_key(self):
        client, scopes = issuer.authorize(self.clients, self.ingest_params())
        token = issuer.issue_token(self.key, ISSUER, client, scopes)
        head, payload, signature = token.split(".")
        raw = b64decode(signature)[::-1]
        forged = f"{head}.{payload}." + base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
        self.assertIsNone(verify(forged, self.key.jwk(), ISSUER, "https://next-to-you/api"))

    def test_empty_scope_grants_registered_scopes(self):
        _, scopes = issuer.authorize(self.clients, self.params(scope=""))
        self.assertEqual(scopes, ("ai:event-search", "event-data.search-project", "event-data.search-projection-read"))

    def test_explicit_scope_limits_token_to_one_relation(self):
        for scope in ("ai:event-search", "event-data.search-project", "event-data.search-projection-read"):
            _, scopes = issuer.authorize(self.clients, self.params(scope=scope))
            self.assertEqual(scopes, (scope,))

    def test_parse_token_request_accepts_form_json_and_basic(self):
        form = urllib.parse.urlencode(self.params()).encode()
        self.assertEqual(issuer.parse_token_request("application/x-www-form-urlencoded", form, None), self.params())
        body = json.dumps(self.params()).encode()
        self.assertEqual(issuer.parse_token_request("application/json; charset=utf-8", body, None), self.params())
        basic = "Basic " + base64.b64encode(b"synthetic-nty:synthetic-nty-secret").decode()
        params = issuer.parse_token_request("application/x-www-form-urlencoded",
                                            b"grant_type=client_credentials&audience=x", basic)
        self.assertEqual((params["client_id"], params["client_secret"]), ("synthetic-nty", "synthetic-nty-secret"))

    def test_pkcs1_private_key_is_supported(self):
        path = self.config / "pkcs1.pem"
        subprocess.run(["openssl", "genrsa", "-traditional", "-out", str(path), "2048"], check=True, capture_output=True)
        key = issuer.parse_private_key(path.read_text())
        self.assertEqual(pow(pow(12345, key.e, key.n), key.d, key.n), 12345)


class IssuerHttpTest(SecretsRootMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.config = self.root / "oauth-local"
        handler = type("Handler", (issuer.Handler,), {"config_dir": self.config, "issuer": ISSUER})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, path, body=None, content_type="application/json"):
        headers = {"Content-Type": content_type} if body is not None else {}
        request = urllib.request.Request(self.base + path, data=body, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def test_health_names_missing_configuration_then_issues_tokens(self):
        with self.assertLogs("oauth-local", level="ERROR") as logs:
            status, document = self.call("/health")
        self.assertEqual(status, 503)
        self.assertEqual(document["missing"], ["oauth-local/signing_key.pem", "oauth-local/clients.json"])
        self.assertIn("oauth-local/signing_key.pem", "".join(logs.output))

        self.assertEqual(self.run_registry("sync").returncode, 0)
        self.assertEqual(self.call("/health"), (200, {"status": "ok"}))
        status, jwks = self.call("/.well-known/jwks.json")
        self.assertEqual(status, 200)
        status, metadata = self.call("/.well-known/openid-configuration")
        self.assertEqual(metadata["issuer"], ISSUER)
        self.assertEqual(metadata["jwks_uri"], "http://oauth-local:9400/.well-known/jwks.json")

        secret = (self.root / "event-ai/NTY_MCP_OAUTH_CLIENT_SECRET").read_text()
        client_id = (self.root / "event-ai/NTY_MCP_OAUTH_CLIENT_ID").read_text()
        body = json.dumps({"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret,
                           "audience": "https://next-to-you/api", "scope": "events:search"}).encode()
        status, token = self.call("/oauth/token", body)
        self.assertEqual(status, 200)
        self.assertEqual(token["token_type"], "Bearer")
        self.assertIsNotNone(verify(token["access_token"], jwks["keys"][0], ISSUER, "https://next-to-you/api"))

        with self.assertLogs("oauth-local", level="WARNING") as logs:
            status, error = self.call("/oauth/token", body.replace(secret.encode(), b"wrong"))
        self.assertEqual((status, error["error"]), (401, "invalid_client"))
        self.assertIn("event-ai/NTY_MCP_OAUTH_CLIENT_SECRET", "".join(logs.output))
        self.assertNotIn(secret, "".join(logs.output) + json.dumps(error))

        for length in ("-1", "abc"):
            request = urllib.request.Request(self.base + "/oauth/token", data=b"", method="POST",
                                             headers={"Content-Length": length})
            with self.subTest(length=length), self.assertLogs("oauth-local", level="WARNING"):
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(request, timeout=5)
                with raised.exception:
                    self.assertEqual(raised.exception.code, 400)


class ComposeContractTest(unittest.TestCase):
    def test_compose_audiences_and_issuer_match_registry(self):
        compose = (REPO / "compose.yaml").read_text()
        for client in registry.CLIENTS:
            self.assertIn(client["audience"], compose)
            for scope in client["scopes"]:
                self.assertIn(scope, compose)
        self.assertIn("OAUTH_LOCAL_ISSUER: http://oauth-local:9400/", compose)
        self.assertIn("EVENT_AI_AUTH_ISSUER: http://oauth-local:9400/", compose)
        self.assertIn("NTY_S2S_SCOPE: events:ingest event-data.ingest-authorize events:search", compose)
        self.assertIn("NTY_SEARCH_PROJECTION_OAUTH_SCOPE: event-data.search-project", compose)
        self.assertIn("EVENT_AI_AUTH_SEARCH_PROJECTION_SCOPE: event-data.search-project", compose)
        self.assertIn("NTY_SEARCH_PROJECTION_STATE_OAUTH_SCOPE: event-data.search-projection-read", compose)
        self.assertIn("EVENT_AI_AUTH_SEARCH_PROJECTION_READ_SCOPE: event-data.search-projection-read", compose)
        self.assertIn("NTY_EVENT_IMAGE_GENERATION_OAUTH_SCOPE: event-image.generate", compose)
        self.assertIn("EVENT_AI_AUTH_EVENT_IMAGE_SCOPE: event-image.generate", compose)
        self.assertIn("NTY_EVENT_IMAGE_GENERATION_OAUTH_AUDIENCE: https://event-map-ai/api", compose)
        self.assertIn("NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_SCOPE: ai-chat.summarize", compose)
        self.assertIn("EVENT_AI_AUTH_AI_CHAT_SUMMARY_SCOPE: ai-chat.summarize", compose)
        self.assertIn("EVENT_AI_AUTH_EVI_DAILY_DIGEST_SCOPE: evi.daily-digest", compose)
        self.assertIn("NTY_EVI_DAILY_OAUTH_SCOPE: evi.daily-digest", compose)
        self.assertIn("NTY_EVI_DAILY_ENABLED: ${NTY_EVI_DAILY_ENABLED:-false}", compose)
        self.assertIn("NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_AUDIENCE: https://event-map-ai/api", compose)
        for removed in ("VISIBILITY_FILTER_ENABLED", "PROJECTION_ENABLED", "PROJECTION_UPSERT_ENABLED",
                        "PROJECTION_RECONCILIATION_ENABLED", "CANDIDATE_SOURCE_ENABLED"):
            self.assertNotIn(removed, compose)
        oauth_service = compose.split("  oauth-local:")[1].split("\n\n")[0]
        self.assertNotIn("ports:", oauth_service)


if __name__ == "__main__":
    unittest.main()
