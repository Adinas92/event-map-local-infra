"""Smoke S2S OAuth na stacku LOCAL (ADR 0025): R2 i R17 next-to-you -> event-ai, R10 event-ai -> MCP i R9 ingest event-ai -> next-to-you.

Uruchamiany przez `make smoke-oauth` jako jednorazowy kontener w sieci Compose.
Czyta poświadczenia klientów z plików zamontowanych tylko do odczytu i wypisuje
wyłącznie PASS/FAIL z kodem HTTP. Nie wypisuje tokenów ani sekretów.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path

ISSUER_URL = os.environ.get("SMOKE_ISSUER_URL", "http://oauth-local:9400")
EVENT_AI_URL = os.environ.get("SMOKE_EVENT_AI_URL", "http://event-ai:8000")
NTY_URL = os.environ.get("SMOKE_NTY_URL", "http://next-to-you:8100")
CREDENTIALS_DIR = Path(os.environ.get("SMOKE_CREDENTIALS_DIR", "/run/smoke"))
TIMEOUT = 15

CLIENTS = {
    # Relacja: (katalog, plik client_id, plik client_secret, audience, scope, format żądania jak w serwisie)
    "R2": ("next-to-you", "NTY_EVENTMAP_AI_OAUTH_CLIENT_ID", "NTY_EVENTMAP_AI_OAUTH_CLIENT_SECRET",
           "https://event-map-ai/api", "ai:event-search", "form"),
    "R15": ("next-to-you", "NTY_EVENTMAP_AI_OAUTH_CLIENT_ID", "NTY_EVENTMAP_AI_OAUTH_CLIENT_SECRET",
            "https://event-map-ai/api", "event-data.search-project", "form"),
    # R17: generowanie zdjęcia wydarzenia next-to-you -> event-ai (osobny klient, jedyny scope trasy).
    "R17": ("next-to-you", "NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_ID", "NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_SECRET",
            "https://event-map-ai/api", "event-image.generate", "form"),
    "R10": ("event-ai", "NTY_MCP_OAUTH_CLIENT_ID", "NTY_MCP_OAUTH_CLIENT_SECRET",
            "https://next-to-you/api", "events:search", "json"),
    # R9: ingest event-ai -> next-to-you; adapter ingestu wysyła żądanie tokenu jako JSON.
    "R9": ("event-ai", "NTY_INGESTION_OAUTH_CLIENT_ID", "NTY_INGESTION_OAUTH_CLIENT_SECRET",
           "https://next-to-you/api", "events:ingest", "json"),
}


def request(method: str, url: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> int:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
            response.read()
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def fetch_token(relation: str) -> str | None:
    directory, id_name, secret_name, audience, scope, encoding = CLIENTS[relation]
    try:
        client_id = (CREDENTIALS_DIR / directory / id_name).read_text().strip()
        client_secret = (CREDENTIALS_DIR / directory / secret_name).read_text().strip()
    except OSError:
        print(f"FAIL {relation} token: brak pliku {directory}/{id_name} lub {directory}/{secret_name}")
        return None
    fields = {"grant_type": "client_credentials", "client_id": client_id,
              "client_secret": client_secret, "audience": audience, "scope": scope}
    if encoding == "json":
        body, content_type = json.dumps(fields).encode(), "application/json"
    else:
        body, content_type = urllib.parse.urlencode(fields).encode(), "application/x-www-form-urlencoded"
    req = urllib.request.Request(f"{ISSUER_URL}/oauth/token", data=body, method="POST",
                                 headers={"Content-Type": content_type})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
            token = json.loads(response.read())["access_token"]
    except urllib.error.HTTPError as error:
        print(f"FAIL {relation} token: HTTP {error.code} (szczegóły w logu oauth-local, bez wartości)")
        return None
    print(f"PASS {relation} token ({encoding}): HTTP 200")
    return token


def ingest_payload() -> bytes:
    """Syntetyczne wydarzenie; stałe source i normalizedUrl, więc kolejne przebiegi robią upsert tego samego rekordu."""
    start = (datetime.now().replace(minute=0, second=0, microsecond=0) + timedelta(days=30)).isoformat()
    return json.dumps({
        "url": "https://smoke.invalid/oauth-local/event", "normalizedUrl": "smoke.invalid/oauth-local/event",
        "contentFingerprint": "oauth-local-smoke-fingerprint", "source": "oauth-local-smoke",
        "name": "Smoke OAuth LOCAL", "nameEn": "Smoke OAuth LOCAL",
        "descriptionPl": "Syntetyczne wydarzenie smoke ingestu przez wystawcę LOCAL.",
        "descriptionEn": "Synthetic ingest smoke event issued through the LOCAL issuer.",
        "eventImageUrl": "https://eventmap.local/images/event-placeholder.jpg",
        "eventImageFileName": "event-placeholder.jpg",
        "citySlug": "warszawa", "city": "Warszawa", "countryCode": "PL",
        "cityTranslations": [{"languageCode": "pl", "name": "Warszawa"}, {"languageCode": "en", "name": "Warsaw"}],
        "startDate": start, "scheduleTimezone": "Europe/Warsaw", "schedulePrecision": "EXACT",
        "latitude": 52.2297, "longitude": 21.0122, "venue": "Smoke", "address": "Smoke 1",
    }).encode()


def forged(token: str) -> str:
    """Ten sam nagłówek i claims z podpisem niezgodnym z kluczem wystawcy (odwrócone bajty)."""
    head, payload, signature = token.split(".")
    raw = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
    return f"{head}.{payload}." + base64.urlsafe_b64encode(raw[::-1]).rstrip(b"=").decode()


def expect(results: list[bool], label: str, status: int, expected: int) -> None:
    ok = status == expected
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {label}: HTTP {status} (oczekiwano {expected})")


def main() -> int:
    results: list[bool] = []
    expect(results, "oauth-local /health", request("GET", f"{ISSUER_URL}/health"), 200)

    # R2: to samo wywołanie co next-to-you przy wyszukiwaniu (kandydaci wektorowi).
    r2_url = f"{EVENT_AI_URL}/api/events/vector-search"
    r2_body = json.dumps({"query": "koncert", "limit": 3}).encode()
    r2_headers = {"Content-Type": "application/json"}
    token = fetch_token("R2")
    results.append(token is not None)
    if token:
        expect(results, "R2 event-ai z tokenem LOCAL",
               request("POST", r2_url, r2_body, {**r2_headers, "Authorization": f"Bearer {token}"}), 200)
        expect(results, "R2 event-ai z obcym podpisem",
               request("POST", r2_url, r2_body, {**r2_headers, "Authorization": f"Bearer {forged(token)}"}), 401)
    expect(results, "R2 event-ai bez tokenu", request("POST", r2_url, r2_body, r2_headers), 401)

    mcp_url = f"{NTY_URL}/api/mcp"
    initialize = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "oauth-local-smoke", "version": "1"}},
    }).encode()
    mcp_headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    token = fetch_token("R10")
    results.append(token is not None)
    if token:
        expect(results, "R10 MCP z tokenem LOCAL",
               request("POST", mcp_url, initialize, {**mcp_headers, "Authorization": f"Bearer {token}"}), 200)
        expect(results, "R10 MCP z obcym podpisem",
               request("POST", mcp_url, initialize, {**mcp_headers, "Authorization": f"Bearer {forged(token)}"}), 401)

    # R9: ten sam POST co w NextToYouIngestionAdapter; 200 oznacza token przyjęty i wydarzenie zapisane (upsert).
    ingest_url = f"{NTY_URL}/api/v1/events/ingest"
    ingest_headers = {"Content-Type": "application/json"}
    token = fetch_token("R9")
    results.append(token is not None)
    if token:
        expect(results, "R9 ingest z tokenem LOCAL",
               request("POST", ingest_url, ingest_payload(), {**ingest_headers, "Authorization": f"Bearer {token}"}), 200)
        expect(results, "R9 ingest z obcym podpisem",
               request("POST", ingest_url, ingest_payload(), {**ingest_headers, "Authorization": f"Bearer {forged(token)}"}), 401)
    expect(results, "R9 ingest bez tokenu", request("POST", ingest_url, ingest_payload(), ingest_headers), 401)
    # Znane ograniczenie kontraktu (ADR 0025): weryfikator next-to-you przyjmuje dowolny scope z NTY_S2S_SCOPE,
    # więc token R10 (events:search) też przechodzi ingest. Tylko informacja, nie wpływa na wynik.
    mcp_token = fetch_token("R10")
    if mcp_token:
        status = request("POST", ingest_url, ingest_payload(), {**ingest_headers, "Authorization": f"Bearer {mcp_token}"})
        print(f"INFO R9 ingest z tokenem R10 (scope events:search): HTTP {status}; 200 = scope ingestu nie jest egzekwowany (znane ograniczenie)")
    # Token R2 ma audience event-map-ai, więc next-to-you odrzuca go na ingeście mimo ważnego podpisu.
    r2_token = fetch_token("R2")
    if r2_token:
        expect(results, "R9 ingest z tokenem R2 (obce audience)",
               request("POST", ingest_url, ingest_payload(), {**ingest_headers, "Authorization": f"Bearer {r2_token}"}), 401)

    # R15: SearchProjectionCommand (ADR 0008). Komenda z celowo błędnym digestem: przejście auth daje 422
    # DIGEST_MISMATCH bez skutku w Qdrant; token R2 bez scope projekcji daje 403.
    command_id = str(uuid.uuid4())
    r15_url = f"{EVENT_AI_URL}/api/internal/event-data/search-projection-commands/{command_id}"
    r15_body = json.dumps({
        "schemaVersion": 1, "commandId": command_id, "eventId": str(uuid.uuid4()), "projectionRevision": 1,
        "operation": "DELETE", "deletionReason": "EVENT_DELETED",
        "decisionVersions": {"eventRecord": {"id": command_id, "version": 1}},
        "decisionIssuedAt": "2026-01-01T00:00:00.000Z", "payloadDigest": "0" * 64,
    }).encode()
    r15_headers = {"Content-Type": "application/json", "Idempotency-Key": command_id}
    token = fetch_token("R15")
    results.append(token is not None)
    if token:
        expect(results, "R15 event-ai z tokenem LOCAL (auth OK, digest odrzucony)",
               request("PUT", r15_url, r15_body, {**r15_headers, "Authorization": f"Bearer {token}"}), 422)
    r2_token = fetch_token("R2")
    if r2_token:
        expect(results, "R15 event-ai z tokenem R2 (brak scope)",
               request("PUT", r15_url, r15_body, {**r15_headers, "Authorization": f"Bearer {r2_token}"}), 403)
    expect(results, "R15 event-ai bez tokenu", request("PUT", r15_url, r15_body, r15_headers), 401)

    # R17: żądanie z pustym ciałem nie dociera do dostawcy obrazów. Przejście auth daje 400 IMAGE_REQUEST_INVALID; token R2 bez scope generowania daje 403, a brak tokenu 401.
    r17_url = f"{EVENT_AI_URL}/api/internal/event-images/generations"
    r17_headers = {"Content-Type": "application/json", "Idempotency-Key": str(uuid.uuid4())}
    token = fetch_token("R17")
    results.append(token is not None)
    if token:
        status = request("POST", r17_url, b"{}", {**r17_headers, "Authorization": f"Bearer {token}"})
        expect(results, "R17 event-ai z tokenem LOCAL (auth OK, puste ciało odrzucone)", status, 400)
    r2_token = fetch_token("R2")
    if r2_token:
        expect(results, "R17 event-ai z tokenem R2 (brak scope)",
               request("POST", r17_url, b"{}", {**r17_headers, "Authorization": f"Bearer {r2_token}"}), 403)
    expect(results, "R17 event-ai bez tokenu", request("POST", r17_url, b"{}", r17_headers), 401)

    passed = all(results)
    print("SMOKE OAUTH LOCAL: " + ("PASS" if passed else "FAIL"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
