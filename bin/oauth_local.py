#!/usr/bin/env python3
"""Klucz i rejestr klientów lokalnego wystawcy tokenów S2S (ADR 0025).

`sync` tworzy brakujący klucz RSA, generuje brakujące poświadczenia klientów
w katalogach sekretów serwisów i buduje rejestr `oauth-local/clients.json`
ze skrótami SHA-256 sekretów. Istniejących wartości nie nadpisuje: na LOCAL
mogą być te same poświadczenia co w DEV. `check` zgłasza braki i rejestr
niezgodny z plikami serwisów. Wypisuje tylko nazwy, nigdy wartości.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

# Jedno źródło klientów LOCAL; audience i scope muszą zgadzać się z compose.yaml.
CLIENTS = (
    {
        "service": "next-to-you",
        "client_id_name": "NTY_EVENTMAP_AI_OAUTH_CLIENT_ID",
        "secret_name": "NTY_EVENTMAP_AI_OAUTH_CLIENT_SECRET",  # pragma: allowlist secret -- name of a secret file, not a value
        "audience": "https://event-map-ai/api",
        # R2 (wyszukiwanie), R15 (SearchProjectionCommand, ADR 0008) i odczyt stanu projekcji przez rekonsyliację;
        # każdy token niesie jeden jawny scope.
        "scopes": ["ai:event-search", "event-data.search-project", "event-data.search-projection-read"],
    },
    {
        # R17 (generowanie zdjęcia wydarzenia): osobny klient next-to-you -> event-ai z jedynym scope trasy generowania,
        # żeby token obrazu nie niósł scope wyszukiwania ani projekcji (i odwrotnie).
        "service": "next-to-you",
        "client_id_name": "NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_ID",
        "secret_name": "NTY_EVENT_IMAGE_GENERATION_OAUTH_CLIENT_SECRET",  # pragma: allowlist secret -- name of a secret file, not a value
        "audience": "https://event-map-ai/api",
        "scopes": ["event-image.generate"],
    },
    {
        # R19 (streszczanie historii czatu): osobny klient next-to-you -> event-ai z jedynym scope trasy streszczeń,
        # żeby token streszczenia nie niósł scope wyszukiwania, projekcji ani generowania obrazu (i odwrotnie).
        # R20 (codzienny przegląd Evi, EM-555) używa tego samego klienta i drugiego scope, evi.daily-digest.
        "service": "next-to-you",
        "client_id_name": "NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_ID",
        "secret_name": "NTY_AI_CHAT_HISTORY_SUMMARY_OAUTH_CLIENT_SECRET",  # pragma: allowlist secret -- name of a secret file, not a value
        "audience": "https://event-map-ai/api",
        "scopes": ["ai-chat.summarize", "evi.daily-digest"],
    },
    {
        "service": "event-ai",
        "client_id_name": "NTY_MCP_OAUTH_CLIENT_ID",
        "secret_name": "NTY_MCP_OAUTH_CLIENT_SECRET",  # pragma: allowlist secret -- name of a secret file, not a value
        "audience": "https://next-to-you/api",
        "scopes": ["events:search"],
    },
    {
        # R9: ingest event-ai -> next-to-you (POST /api/v1/events/ingest); ten sam serwis co R10, osobny klient.
        "service": "event-ai",
        "client_id_name": "NTY_INGESTION_OAUTH_CLIENT_ID",
        "secret_name": "NTY_INGESTION_OAUTH_CLIENT_SECRET",  # pragma: allowlist secret -- name of a secret file, not a value
        "audience": "https://next-to-you/api",
        "scopes": ["events:ingest"],
    },
)
KEY_NAME = "oauth-local/signing_key.pem"
REGISTRY_NAME = "oauth-local/clients.json"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def _write_private(path: Path, value: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(value)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def registry_document(root: Path) -> tuple[dict, list[str]]:
    """Rejestr z bieżących plików serwisów i lista nazw brakujących wartości."""
    entries, missing = [], []
    for client in CLIENTS:
        client_id = _read(root / client["service"] / client["client_id_name"])
        secret = _read(root / client["service"] / client["secret_name"])
        if not client_id:
            missing.append(f"{client['service']}/{client['client_id_name']}")
        if not secret:
            missing.append(f"{client['service']}/{client['secret_name']}")
        entries.append({
            "client_id": client_id,
            "client_id_name": f"{client['service']}/{client['client_id_name']}",
            "secret_sha256": hashlib.sha256(secret.encode()).hexdigest() if secret else "",
            "secret_name": f"{client['service']}/{client['secret_name']}",
            "audience": client["audience"],
            "scopes": client["scopes"],
        })
    return {"schema_version": 1, "clients": entries}, missing


def sync(root: Path) -> int:
    key = root / KEY_NAME
    if not key.is_file() or key.stat().st_size == 0:
        key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key)],
            check=True, capture_output=True,
        )
        os.chmod(key, 0o600)
        print(f"Wygenerowano {KEY_NAME} (wartość ukryta).")
    os.chmod(key.parent, 0o700)
    for client in CLIENTS:
        service_dir = root / client["service"]
        id_path = service_dir / client["client_id_name"]
        secret_path = service_dir / client["secret_name"]
        if not _read(id_path):
            _write_private(id_path, f"local-{client['service']}-{secrets.token_hex(6)}")
            print(f"Wygenerowano lokalny {client['service']}/{client['client_id_name']}.")
        if not _read(secret_path):
            _write_private(secret_path, secrets.token_urlsafe(48))
            print(f"Wygenerowano lokalny {client['service']}/{client['secret_name']} (wartość ukryta).")
    document, _ = registry_document(root)
    registry = root / REGISTRY_NAME
    rendered = json.dumps(document, indent=2) + "\n"
    if _read(registry) != rendered.strip():
        _write_private(registry, rendered)
        print(f"Zaktualizowano {REGISTRY_NAME}.")
    return 0


def check(root: Path) -> int:
    problems = []
    key = root / KEY_NAME
    if not key.is_file() or key.stat().st_size == 0:
        problems.append(f"MISSING {KEY_NAME} — uruchom make secrets-init")
    document, missing = registry_document(root)
    problems += [f"MISSING {name} — uruchom make secrets-init albo make secrets-set" for name in missing]
    registry = root / REGISTRY_NAME
    if not registry.is_file():
        problems.append(f"MISSING {REGISTRY_NAME} — uruchom make secrets-init")
    else:
        try:
            current = json.loads(registry.read_text(encoding="utf-8"))
        except ValueError:
            current = None
        if current != document:
            stale = [entry["secret_name"] for entry, expected in
                     zip((current or {}).get("clients", []), document["clients"]) if entry != expected]
            names = ", ".join(stale) if stale else REGISTRY_NAME
            problems.append(f"MISMATCH {REGISTRY_NAME} nie odpowiada plikom ({names}) — uruchom make secrets-init")
    for problem in problems:
        print(problem)
    return 1 if problems else 0


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in {"sync", "check"}:
        print("Użycie: oauth_local.py sync|check <katalog sekretów>", file=sys.stderr)
        return 2
    root = Path(argv[2])
    return sync(root) if argv[1] == "sync" else check(root)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
