#!/usr/bin/env python3
"""Konfiguracja LOCAL z OCI Vault przy `make up` (bez wyświetlania wartości).

`ensure` dla event-ai, next-to-you i next-to-you-ui sprawdza bieżącą generację
OCI LOCAL (descriptor, wersje, komplet plików, suma `files_sha256`) i pobiera ją
ponownie tylko wtedy, gdy jest nieważna. Następnie kopiuje do lokalnego katalogu
sekretów (ADR 0004) wyłącznie wspólne z DEV nazwy z `config/oci-local-projection.json`.
Adresy, OAuth S2S oauth-local, baza i Qdrant pozostają w `compose.yaml`.

`env-check` blokuje znane nadpisania `.env`, które psują start stacku, i ostrzega (bez sieci i bez
blokady), gdy checkout z `*_PATH` jest za lokalnym `origin/<branch>`.
`provision-local` zakłada albo aktualizuje bundle LOCAL z wartości bundle DEV
i zapisuje descriptor LOCAL. To mutacja Vault: uruchamia ją operator.

Wyjście zawiera wyłącznie stałe kody, nazwy i ścieżki; nigdy wartości.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("oci_config", REPO / "bin/oci_config.py")
oci = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(oci)

ConfigError = oci.ConfigError
reject = oci.reject
PROJECTION = REPO / "config/oci-local-projection.json"
MANIFEST = REPO / "config/secrets-manifest.tsv"
SERVICES = ("event-ai", "next-to-you", "next-to-you-ui")
REGISTRY = ".oci-projection.json"
# Nazwy, których LOCAL nigdy nie bierze z OCI: należą do środowiska LOCAL (ADR 0025, compose.yaml).
FORBIDDEN = re.compile(r"^(NTY_.*_OAUTH_CLIENT_(ID|SECRET)|APP_AUTH_TOKEN_SECRET|DB_.*|POSTGRES_URL|QDRANT_.*"
                       r"|REDIS_URL|oci_config|oci_api_key\.pem|.*_(URL|URI|ISSUER|AUDIENCE|SCOPE))$")
DEFAULT_REGION = "eu-amsterdam-1"
# Compose przekazuje je tylko, gdy są ustawione; pusta wartość w `.env` przesłania plik z bundle.
BUNDLE_SETTINGS = {f"NTY_IMAGE_STORAGE_OCI_{part}" for part in ("NAMESPACE", "BUCKET", "REGION")}


def load_projection(catalog=None):
    """Allowlista wspólnych nazw; każda musi istnieć w katalogu OCI i (poza UI) w manifeście sekretów."""
    _, services = oci.load_catalog() if catalog is None else catalog
    doc = oci.load_json(PROJECTION)
    oci.exact_fields(doc, ["schema_version", "services"])
    if doc["schema_version"] != 1 or not isinstance(doc["services"], dict) or set(doc["services"]) != set(SERVICES):
        reject("PROJECTION_SCHEMA")
    manifest = set()
    for line in MANIFEST.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and not line.startswith("#"):
            manifest.add((parts[0], parts[1]))
    result = {}
    for service, entry in doc["services"].items():
        oci.exact_fields(entry, ["names", "required"])
        names, required = entry["names"], entry["required"]
        if (not isinstance(names, list) or not names or len(set(names)) != len(names)
                or not isinstance(required, list) or not set(required) <= set(names)):
            reject("PROJECTION_SCHEMA")
        for name in names:
            if (not isinstance(name, str) or name not in services.get(service, {}) or FORBIDDEN.match(name)
                    or (service != "next-to-you-ui" and (service, name) not in manifest)):
                reject("PROJECTION_BOUNDARY")
        result[service] = {"names": list(names), "required": list(required)}
    return result


def target_name(catalog, service, name):
    return catalog[1][service][name].get("target", name)


def write_atomic(path, raw):
    """Plik 0600 przez plik tymczasowy w tym samym katalogu (O_EXCL|O_NOFOLLOW), fsync i replace."""
    path = Path(path)
    temporary = path.parent / (".tmp-" + os.urandom(8).hex())
    try:
        oci.write_private(temporary, raw)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def load_registry(root):
    path = root / REGISTRY
    if not path.exists():
        return {"schema_version": 1, "services": {}}
    if path.is_symlink() or not oci.private_file(path):
        reject("REGISTRY_UNSAFE")
    registry = oci.load_json(path)
    if not isinstance(registry, dict) or registry.get("schema_version") != 1 or not isinstance(registry.get("services"), dict):
        reject("REGISTRY_SCHEMA")
    return registry


def project(secrets_root, releases, overwrite=False, catalog=None):
    """Kopiuje wspólne wartości z generacji do lokalnego katalogu sekretów.

    Najpierw planuje wszystkie zmiany; plik zmieniony ręcznie (inny niż ostatnia
    projekcja i niż nowa wartość) zatrzymuje całość, chyba że ``overwrite``.
    Zwraca (posortowaną) listę serwisów, których pliki się zmieniły.
    """
    catalog = oci.load_catalog() if catalog is None else catalog
    allow = load_projection(catalog)
    root = oci.private_directory(Path(secrets_root))
    registry = load_registry(root)
    plan, conflicts = [], []
    for service, release in releases.items():
        directory = oci.private_directory(root / service)
        recorded = registry["services"].get(service, {}).get("values", {})
        for name in allow[service]["names"]:
            target = target_name(catalog, service, name)
            source, destination = Path(release) / "files" / target, directory / target
            if destination.is_symlink() or (destination.exists() and not destination.is_file()):
                reject("PROJECTION_TARGET_UNSAFE")
            current = digest(destination.read_bytes()) if destination.exists() else None
            if source.is_file():
                raw = source.read_bytes()
                new = digest(raw)
                if current == new:
                    # Przejęty plik ręczny dostaje te same uprawnienia co kopia (AC-7).
                    if destination.lstat().st_uid != os.getuid():
                        reject("PROJECTION_TARGET_UNSAFE")
                    plan.append((service, name, "keep", destination, None, new))
                elif current is None or recorded.get(name) == current or overwrite:
                    plan.append((service, name, "write", destination, raw, new))
                else:
                    conflicts.append(f"{service}/{target}")
            elif current is not None and recorded.get(name) == current:
                # Nazwa zniknęła z bundle LOCAL: usuń tylko to, co wcześniej sami zapisaliśmy.
                plan.append((service, name, "remove", destination, None, None))
    if conflicts:
        raise ConfigError("PROJECTION_CONFLICT " + ",".join(sorted(conflicts)))
    changed = set()
    for service, name, action, destination, raw, new in plan:
        values = registry["services"].setdefault(service, {}).setdefault("values", {})
        if action == "keep" and stat.S_IMODE(destination.lstat().st_mode) != 0o600:
            os.chmod(destination, 0o600)
        if action == "write":
            write_atomic(destination, raw)
            changed.add(service)
        elif action == "remove":
            destination.unlink()
            values.pop(name, None)
            changed.add(service)
            continue
        values[name] = new
    for service, release in releases.items():
        registry["services"].setdefault(service, {"values": {}})["generation"] = Path(release).name
    write_atomic(root / REGISTRY, (json.dumps(registry, sort_keys=True) + "\n").encode("utf-8"))
    return sorted(changed)


def hint(code, profile, region):
    if code in {"OCI_UNAVAILABLE", "OCI_READ_FAILED"}:
        return (f"sesja lub dostęp OCI. Odnów: oci session authenticate --profile-name {profile} --region {region}"
                " i ponów make up")
    if code == "DESCRIPTOR_MISSING":
        return "brak descriptora LOCAL. Załóż bundle i descriptor: ./bin/secrets local provision-local (docs/oci-configuration.md)"
    if code == "CATALOG_VERSION":
        return ("katalog nazw w repo zmienił się. Odśwież descriptory bez zmiany Vault: ./bin/secrets local "
                "provision-local --target-secret-id <OCID bundle LOCAL> dla każdej klasy (docs/oci-configuration.md)")
    if code.startswith("PROJECTION_CONFLICT"):
        return "lokalny plik różni się od OCI. Nadpisz: make up CONFIG_OVERWRITE=1 albo usuń: make secrets-remove"
    if code == "OCI_WRITE_UNCONFIRMED":
        return "zapis mógł się udać. Sprawdź w OCI, czy sekret istnieje, i ponów z --target-secret-id"
    if code == "OCI_WRITE_FAILED":
        return "zapis odrzucony (uprawnienia, istniejąca nazwa albo równoległa zmiana). Dla istniejącego bundle użyj --target-secret-id"
    if code == "REQUIRED_MISSING":
        return "bundle nie zawiera wymaganej nazwy z listy projekcji; uzupełnij bundle DEV albo LOCAL"
    return "zob. docs/oci-configuration.md"


def ensure_service(service, descriptors, oci_root, profile, auth, fallback, catalog, runner):
    """Zwraca (ścieżka generacji, stan: fresh|synced|fallback). Bez flagi fallback błąd jest twardy."""
    current = Path(oci_root) / "local" / service / "current"
    path = Path(descriptors) / f"local-{service}.json"
    try:
        if not path.is_file():
            reject("DESCRIPTOR_MISSING")
        doc = oci.descriptor(path, "local", service, catalog)
        try:
            release = current.resolve(strict=True)
            oci.verify_release(release, "local", service, doc, catalog)
            return release, "fresh"
        except (ConfigError, OSError):
            # Brak, uszkodzenie, inna suma lub nowsza wersja w descriptorze: pobierz ponownie.
            pass
        return oci.sync(path, oci_root, "local", service, profile, auth, runner), "synced"
    except ConfigError:
        if fallback != "last-valid":
            raise
        try:
            release = current.resolve(strict=True)
        except OSError:
            reject("NO_VALID_GENERATION")
        # Tylko integralność ostatniej generacji: wersja może być starsza niż descriptor.
        oci.verify_release(release, "local", service, None, catalog)
        return release, "fallback"


def descriptor_region(path):
    try:
        region = oci.load_json(path).get("region")
    except (OSError, ConfigError, AttributeError):
        return DEFAULT_REGION
    return region if isinstance(region, str) and re.fullmatch(r"[a-z]{2}-[a-z0-9-]+-[1-9][0-9]*", region) else DEFAULT_REGION


def ensure(secrets_root, descriptors, oci_root, profile, auth, fallback="none", overwrite=False,
           runner=subprocess.run, out=sys.stdout):
    catalog = oci.load_catalog()
    load_projection(catalog)
    releases = {}
    for service in SERVICES:
        region = descriptor_region(Path(descriptors) / f"local-{service}.json")
        try:
            release, state = ensure_service(service, descriptors, oci_root, profile, auth, fallback, catalog, runner)
        except ConfigError as error:
            raise ConfigError(f"{error} (krok: oci sync local/{service}); {hint(str(error), profile, region)}") from None
        if state == "fallback":
            print(f"WARN local {service}: CONFIG_FALLBACK=last-valid, używam ostatniej ważnej generacji "
                  f"{release.name}; OCI niedostępne albo descriptor nowszy", file=sys.stderr)
        print(f"READY local {service} {state} generation={release.name}", file=out)
        releases[service] = release
    try:
        changed = project(secrets_root, releases, overwrite, catalog)
    except ConfigError as error:
        raise ConfigError(f"{error} (krok: projekcja do katalogu sekretów); {hint(str(error), profile, DEFAULT_REGION)}") from None
    print("CHANGED " + (" ".join(changed) or "-"), file=out)
    return changed


ENV_PROVIDERS = {"LLM_PROVIDER", "AI_EVENT_SEARCH_LLM_PROVIDER"}


def env_check(env_file, example_file, repo=REPO):
    """Zwraca (błędy, ostrzeżenia) jako listy nazw z krótkim powodem; wartości nie trafiają do wyniku."""
    errors, warnings = [], []
    env_file, example_file = Path(env_file), Path(example_file)
    if not env_file.is_file():
        return errors, warnings
    known = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)=", example_file.read_text(encoding="utf-8"), re.M))
    for line in env_file.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", line)
        if not match:
            continue
        name, value = match.group(1), match.group(2).split("#", 1)[0].strip().strip("'\"")
        if name.endswith("_PATH") and value and not (Path(repo) / Path(value).expanduser()).is_dir():
            errors.append(f"{name}: katalog nie istnieje")
        elif name in ENV_PROVIDERS and value and value != "anthropic":
            errors.append(f"{name}: jedynym dostawcą jest anthropic")
        elif name in BUNDLE_SETTINGS and not value:
            warnings.append(f"{name}: pusta linia przesłania wartość z bundle OCI; usuń ją")
        elif name not in known:
            warnings.append(f"{name}: nieznana w .env.example")
    return errors, warnings


def _git(directory, *args):
    """Lokalne wywołanie `git`; nigdy nie dotyka sieci. Zwraca stdout albo None przy błędzie."""
    try:
        result = subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True,
                                timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def stale_checkout_notes(env_file, repo=REPO):
    """Zwraca (ostrzeżenia, informacje) o checkoutach `*_PATH` z `.env` za lokalnym `origin/<branch>`.

    Porównuje tylko lokalne refy, bez `git fetch`, więc nie łączy się z siecią. Brak repo Git,
    odłączony HEAD albo brak `origin/<branch>` to informacja, nie błąd; wartości nie trafiają do wyniku.
    """
    warnings, notes = [], []
    env_file = Path(env_file)
    if not env_file.is_file():
        return warnings, notes
    for line in env_file.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*_PATH)\s*=(.*)$", line)
        value = match.group(2).split("#", 1)[0].strip().strip("'\"") if match else ""
        directory = (Path(repo) / Path(value).expanduser()) if value else None
        if directory is None or not directory.is_dir():
            continue
        name = match.group(1)
        toplevel = _git(directory, "rev-parse", "--show-toplevel")
        # Podkatalog cudzego repo nie jest checkoutem serwisu: jego branch nic nie mówi o aktualności.
        if toplevel is None or Path(toplevel).resolve() != directory.resolve():
            notes.append(f"{name}: katalog nie jest repozytorium Git, pominięto sprawdzenie aktualności")
            continue
        branch = _git(directory, "symbolic-ref", "--short", "-q", "HEAD")
        if not branch:
            notes.append(f"{name}: odłączony HEAD, pominięto sprawdzenie aktualności")
        elif _git(directory, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}") is None:
            notes.append(f"{name}: brak lokalnego origin/{branch}, pominięto sprawdzenie aktualności")
        else:
            behind = _git(directory, "rev-list", "--count", f"HEAD..refs/remotes/origin/{branch}")
            if behind and behind.isdigit() and int(behind) > 0:
                warnings.append(f"{name}: branch {branch} jest za origin/{branch} o {behind} commit(ów); "
                                f"zaktualizuj checkout albo użyj worktree z origin/{branch}")
    return warnings, notes


def provision_local(service, kind, source_secret_id, compartment_id, vault_id, key_id, region, profile, auth,
                    descriptors, target_secret_id=None, runner=subprocess.run):
    """Przygotowuje bundle LOCAL jednej klasy i zapisuje jego descriptor LOCAL.

    Z ``source_secret_id`` (bieżący bundle DEV) kopiuje wspólne nazwy z listy projekcji:
    do istniejącego bundle ``target_secret_id`` dopisuje je jako nową wersję (pozostałe
    wartości LOCAL zostają), a bez niego zakłada nowy bundle. Gdy wartości już są
    równe, nie tworzy wersji. Bez źródła tylko przypina bieżącą wersję ``target_secret_id``.
    Descriptor wymienia wszystkie nazwy bundle, bo pobranie odrzuca nazwy spoza niego.
    Zwraca (OCID, wersja, skopiowane nazwy).
    """
    catalog = oci.load_catalog()
    _, services = catalog
    allow = load_projection(catalog)[service]
    names = [name for name in allow["names"] if services[service][name]["class"] == kind]
    class_names = sorted(name for name, meta in services[service].items() if meta["class"] == kind)
    for value in [item for item in (source_secret_id, target_secret_id) if item is not None]:
        if not re.fullmatch(r"ocid1\.vaultsecret\.oc1\.[a-z0-9-]+\.[a-z0-9]+", value):
            reject("PINNED_REFERENCE")
    if source_secret_id is None and target_secret_id is None:
        reject("PINNED_REFERENCE")
    if not re.fullmatch(r"[a-z]{2}-[a-z0-9-]+-[1-9][0-9]*", region):
        reject("DESCRIPTOR_IDENTITY")
    shared = {}
    if source_secret_id is not None:
        if not names:
            reject("NOTHING_TO_PROVISION")
        _, values = read_bundle("dev", service, kind, source_secret_id, class_names, region, profile, auth, runner)
        shared = {name: values[name] for name in names if name in values}
        if not shared:
            reject("NOTHING_TO_PROVISION")
    class_required = {name for name in allow["required"] if services[service][name]["class"] == kind}
    if source_secret_id is not None and not class_required <= set(shared):
        reject("REQUIRED_MISSING")
    if target_secret_id is None:
        secret_id = create_bundle(service, kind, shared, compartment_id, vault_id, key_id, region, profile, auth, runner)
        version, present = current_version(secret_id, region, profile, auth, runner), sorted(shared)
    else:
        secret_id = target_secret_id
        read_version, current = read_bundle("local", service, kind, secret_id, class_names, region, profile, auth, runner)
        if shared and any(current.get(name) != value for name, value in shared.items()):
            def merge(values):
                values.update(shared)
                return sorted(values)
            version, present = oci.bundle_update("local", service, kind, secret_id, region, profile, auth, merge, runner)
        else:
            # Nazwy i numer z tego samego odczytu.
            version, present = read_version, sorted(current)
    if not class_required <= set(present):
        reject("REQUIRED_MISSING")
    write_descriptor(Path(descriptors), service, region, catalog,
                     {"class": kind, "secret_id": secret_id, "version_number": version,
                      "names": present, "required": sorted(set(allow["required"]) & set(present))})
    return secret_id, version, sorted(shared)


def read_bundle(environment, service, kind, secret_id, class_names, region, profile, auth, runner):
    """(wersja, wartości) bieżącej wersji bundle; wartości tylko w pamięci procesu."""
    version = current_version(secret_id, region, profile, auth, runner)
    bundle = {"class": kind, "secret_id": secret_id, "version_number": version, "names": class_names, "required": []}
    return version, oci.fetch_bundle({"environment": environment, "service": service, "region": region}, bundle,
                                     profile, auth, runner)


def oci_json(command, runner, timeout=25, write=False):
    try:
        response = runner(command, capture_output=True, timeout=timeout, env=oci.oci_environment(),
                          stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        reject("OCI_UNAVAILABLE")
    if write and response.returncode == 2:
        # Sekret mógł powstać, a nie doczekał stanu ACTIVE.
        reject("OCI_WRITE_UNCONFIRMED")
    if response.returncode:
        reject("OCI_WRITE_FAILED" if write else "OCI_READ_FAILED")
    data = oci.decode_json(response.stdout, oci.MAX_RESPONSE)
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        reject("OCI_RESPONSE")
    return data["data"]


def current_version(secret_id, region, profile, auth, runner):
    data = oci_json(oci.oci_base(profile, auth, region) + ["vault", "secret", "get", "--secret-id", secret_id], runner)
    version = data.get("current-version-number")
    if data.get("id") != secret_id or type(version) is not int or version < 1:
        reject("OCI_RESPONSE")
    return version


def create_bundle(service, kind, values, compartment_id, vault_id, key_id, region, profile, auth, runner):
    for value in (compartment_id, vault_id, key_id):
        if not re.fullmatch(r"ocid1\.[a-z]+\.oc1\.[a-z0-9.-]*[a-z0-9]", value or ""):
            reject("OCI_TARGET")
    payload = json.dumps({"environment": "local", "service": service, "class": kind, "values": values},
                         sort_keys=True).encode("utf-8")
    if len(payload) > oci.MAX_BUNDLE:
        reject("SIZE_LIMIT")
    request = {"compartmentId": compartment_id, "vaultId": vault_id, "keyId": key_id,
               "secretName": f"event-map-local-{service}-{kind}",
               "description": "Event Map LOCAL: shared values copied from DEV",
               "secretContentContent": base64.b64encode(payload).decode("ascii")}
    workdir = Path(tempfile.mkdtemp(prefix="oci-bundle-create-"))
    try:
        os.chmod(workdir, 0o700)
        request_file = workdir / "request.json"
        oci.write_private(request_file, json.dumps(request).encode("utf-8"))
        data = oci_json(oci.oci_base(profile, auth, region) + [
            "vault", "secret", "create-base64", "--from-json", "file://" + str(request_file),
            "--wait-for-state", "ACTIVE", "--max-wait-seconds", "120", "--wait-interval-seconds", "5"],
            runner, timeout=150, write=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    secret_id = data.get("id")
    if not isinstance(secret_id, str) or not re.fullmatch(r"ocid1\.vaultsecret\.oc1\.[a-z0-9-]+\.[a-z0-9]+", secret_id):
        reject("OCI_RESPONSE")
    return secret_id


def write_descriptor(directory, service, region, catalog, bundle):
    oci.private_directory(directory)
    path = directory / f"local-{service}.json"
    revision, _ = catalog
    doc = {"schema_version": 1, "environment": "local", "service": service, "region": region,
           "catalog_sha256": revision, "bundles": []}
    if path.exists():
        existing = oci.load_json(path)
        if isinstance(existing, dict) and isinstance(existing.get("bundles"), list):
            doc["bundles"] = [item for item in existing["bundles"]
                              if isinstance(item, dict) and item.get("class") != bundle["class"]]
    doc["bundles"] = sorted(doc["bundles"] + [bundle], key=lambda item: item["class"])
    write_atomic(path, (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    oci.descriptor(path, "local", service, catalog)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("ensure")
    run.add_argument("--secrets-root", required=True)
    run.add_argument("--descriptors", required=True)
    run.add_argument("--oci-root", required=True)
    run.add_argument("--profile", required=True)
    run.add_argument("--auth", choices=["security_token", "api_key", "instance_principal"], default="security_token")
    run.add_argument("--fallback", choices=["none", "last-valid"], default="none")
    run.add_argument("--overwrite", action="store_true")
    check = commands.add_parser("env-check")
    check.add_argument("--env-file", default=str(REPO / ".env"))
    check.add_argument("--example", default=str(REPO / ".env.example"))
    provision = commands.add_parser("provision-local")
    provision.add_argument("--service", choices=SERVICES, required=True)
    provision.add_argument("--class", dest="kind", choices=["secret", "parameter", "public"], required=True)
    provision.add_argument("--source-secret-id")
    provision.add_argument("--target-secret-id")
    provision.add_argument("--compartment-id")
    provision.add_argument("--vault-id")
    provision.add_argument("--key-id")
    provision.add_argument("--region", default=DEFAULT_REGION)
    provision.add_argument("--profile", required=True)
    provision.add_argument("--auth", choices=["security_token", "api_key", "instance_principal"], default="security_token")
    provision.add_argument("--descriptors", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "ensure":
            ensure(args.secrets_root, args.descriptors, args.oci_root, args.profile, args.auth,
                   args.fallback, args.overwrite)
        elif args.command == "env-check":
            errors, warnings = env_check(args.env_file, args.example)
            for item in warnings:
                print(f"WARN .env {item}", file=sys.stderr)
            stale, notes = stale_checkout_notes(args.env_file)
            for item in stale:
                print(f"WARN .env {item}", file=sys.stderr)
            for item in notes:
                print(f"INFO .env {item}", file=sys.stderr)
            for item in errors:
                print(f"BLOCKED: .env {item}; popraw lokalny .env (wzór: .env.example)", file=sys.stderr)
            return 1 if errors else 0
        else:
            secret_id, version, names = provision_local(
                args.service, args.kind, args.source_secret_id, args.compartment_id, args.vault_id, args.key_id,
                args.region, args.profile, args.auth, args.descriptors, args.target_secret_id)
            print(f"READY local {args.service} {args.kind} copied={','.join(names) or '-'} "
                  f"secret_id={secret_id} version_number={version}")
        return 0
    except ConfigError as error:
        code = str(error)
        if args.command == "provision-local" and " " not in code:
            code = f"{code}; {hint(code, args.profile, args.region)}"
        print("BLOCKED: " + code, file=sys.stderr)
        if code.startswith("PROJECTION_CONFLICT"):
            return 3
    except Exception:
        # Tekst wyjątków OS, parsera i providera może zawierać wartości.
        print("BLOCKED: CONFIG_OPERATION_FAILED", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
