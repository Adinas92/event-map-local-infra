"""Konfiguracja LOCAL z OCI przy make up: ponowne pobranie, projekcja, tryb awaryjny, seed (tylko dane syntetyczne)."""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("local_config", REPO / "bin/local_config.py")
lc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lc)
oci = lc.oci
MARKER = "synthetic-sensitive-marker-5c1e8"
SOURCES = {
    "event-ai": ("secret", ["LLM_API_KEY", "IMAGE_API_KEY"], ["LLM_API_KEY"]),
    "next-to-you": ("secret", ["oauth_google_client_secret"], []),
    "next-to-you-ui": ("public", ["CARTO_BASEMAPS_API_KEY"], []),
}


def secret_id(service, kind):
    return f"ocid1.vaultsecret.oc1.eu-amsterdam-1.{service.replace('-', '')}{kind}"


class FakeVault:
    """Odpowiada jak `oci secrets secret-bundle get`; zapisuje wywołania bez wartości."""

    def __init__(self, environment="local"):
        self.environment = environment
        self.calls = []
        self.fail = False
        self.values = {}

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        if self.fail:
            return subprocess.CompletedProcess(command, 1, b"", b"session expired")
        sid = command[command.index("--secret-id") + 1]
        version = int(command[command.index("--version-number") + 1])
        service, kind = next((s, k) for s, (k, _, _) in SOURCES.items() if secret_id(s, k) == sid)
        values = self.values.get(service, {name: f"{MARKER}-{name}-{version}" for name in SOURCES[service][1]})
        payload = {"environment": self.environment, "service": service, "class": kind, "values": values}
        data = {"secret-id": sid, "version-number": version,
                "secret-bundle-content": {"content-type": "BASE64",
                                          "content": base64.b64encode(json.dumps(payload).encode()).decode()}}
        return subprocess.CompletedProcess(command, 0, json.dumps({"data": data}).encode(), b"")


class LocalConfigTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.secrets = self.base / "secrets"
        self.descriptors = self.base / "descriptors"
        self.oci_root = self.base / "oci-config"
        self.descriptors.mkdir(mode=0o700)
        self.vault = FakeVault()
        for service in SOURCES:
            self.write_descriptor(service, 1)

    def write_descriptor(self, service, version):
        kind, names, required = SOURCES[service]
        doc = {"schema_version": 1, "environment": "local", "service": service, "region": "eu-amsterdam-1",
               "catalog_sha256": hashlib.sha256(oci.CATALOG.read_bytes()).hexdigest(),
               "bundles": [{"class": kind, "secret_id": secret_id(service, kind), "version_number": version,
                            "names": names, "required": required}]}
        (self.descriptors / f"local-{service}.json").write_text(json.dumps(doc))

    def ensure(self, **kwargs):
        out = io.StringIO()
        changed = lc.ensure(self.secrets, self.descriptors, self.oci_root, "synthetic-profile", "security_token",
                            runner=self.vault, out=out, **kwargs)
        return changed, out.getvalue()

    def release(self, service):
        return (self.oci_root / "local" / service / "current").resolve()

    # AC-1, AC-3: pobranie i projekcja wspólnych nazw

    def test_first_run_syncs_all_services_and_projects_only_shared_names(self):
        changed, output = self.ensure()
        self.assertEqual(changed, ["event-ai", "next-to-you", "next-to-you-ui"])
        self.assertEqual(len(self.vault.calls), 3)
        self.assertEqual((self.secrets / "event-ai/LLM_API_KEY").read_text(), f"{MARKER}-LLM_API_KEY-1")
        self.assertTrue((self.secrets / "next-to-you-ui/CARTO_BASEMAPS_API_KEY").is_file())
        for path in [self.secrets / "event-ai/LLM_API_KEY", self.secrets / lc.REGISTRY]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for path in [self.secrets, self.secrets / "event-ai", self.secrets / "next-to-you-ui"]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertNotIn(MARKER, output)
        self.assertNotIn(MARKER, (self.secrets / lc.REGISTRY).read_text())
        self.assertIn("READY local event-ai synced", output)
        self.assertTrue(output.rstrip().endswith("CHANGED event-ai next-to-you next-to-you-ui"))

    def test_projection_allowlist_excludes_environment_owned_names(self):
        allow = lc.load_projection()
        names = {name for entry in allow.values() for name in entry["names"]}
        self.assertEqual(names, {"LLM_API_KEY", "IMAGE_API_KEY", "VOYAGE_API_KEY", "oauth_google_client_id",
                                 "oauth_google_client_secret", "NTY_IMAGE_STORAGE_OCI_NAMESPACE",
                                 "NTY_IMAGE_STORAGE_OCI_BUCKET", "NTY_IMAGE_STORAGE_OCI_REGION",
                                 "CARTO_BASEMAPS_API_KEY"})
        for forbidden in ["NTY_MCP_OAUTH_CLIENT_SECRET", "NTY_EVENTMAP_AI_OAUTH_CLIENT_ID", "DB_PASSWORD",
                          "POSTGRES_URL", "QDRANT_URL", "oci_config", "oci_api_key.pem", "NTY_S2S_ISSUER",
                          "APP_AUTH_TOKEN_SECRET", "REDIS_URL"]:
            self.assertRegex(forbidden, lc.FORBIDDEN)

    def test_forbidden_name_in_allowlist_is_rejected(self):
        original = lc.PROJECTION
        path = self.base / "projection.json"
        doc = json.loads(original.read_text())
        doc["services"]["event-ai"]["names"].append("NTY_MCP_OAUTH_CLIENT_SECRET")
        path.write_text(json.dumps(doc))
        lc.PROJECTION = path
        self.addCleanup(setattr, lc, "PROJECTION", original)
        with self.assertRaisesRegex(lc.ConfigError, "PROJECTION_BOUNDARY"):
            lc.load_projection()

    def test_dev_descriptor_catalog_revision_is_unchanged(self):
        # Allowlista jest osobnym plikiem: istniejące descriptory DEV zachowują sumę katalogu.
        dev = self.base / "dev.json"
        kind, names, required = SOURCES["event-ai"]
        dev.write_text(json.dumps({"schema_version": 1, "environment": "dev", "service": "event-ai",
                                   "region": "eu-amsterdam-1",
                                   "catalog_sha256": hashlib.sha256(oci.CATALOG.read_bytes()).hexdigest(),
                                   "bundles": [{"class": kind, "secret_id": secret_id("event-ai", kind),
                                                "version_number": 8, "names": names, "required": required}]}))
        oci.descriptor(dev, "dev", "event-ai")

    # AC-2: decyzja o ponownym pobraniu

    def test_valid_generation_is_not_downloaded_again(self):
        self.ensure()
        changed, output = self.ensure()
        self.assertEqual(len(self.vault.calls), 3)
        self.assertEqual(changed, [])
        self.assertIn("READY local next-to-you fresh", output)

    def test_missing_corrupted_or_outdated_generation_is_downloaded_again(self):
        self.ensure()
        (self.release("event-ai") / "files/IMAGE_API_KEY").unlink()
        corrupted = self.release("next-to-you") / "files/oauth_google_client_secret"
        corrupted.write_text("synthetic-tampered")
        self.write_descriptor("next-to-you-ui", 2)
        self.ensure()
        refetched = sorted(c[c.index("--secret-id") + 1] for c in self.vault.calls[3:])
        self.assertEqual(refetched, sorted(secret_id(s, SOURCES[s][0]) for s in SOURCES))
        self.assertEqual((self.secrets / "next-to-you-ui/CARTO_BASEMAPS_API_KEY").read_text(),
                         f"{MARKER}-CARTO_BASEMAPS_API_KEY-2")

    def test_generation_without_checksum_is_downloaded_again(self):
        self.ensure()
        record_path = self.release("event-ai") / "release.json"
        record = json.loads(record_path.read_text())
        record.pop("files_sha256")
        record_path.chmod(0o600)
        record_path.write_text(json.dumps(record))
        with self.assertRaisesRegex(lc.ConfigError, "GENERATION_CHECKSUM"):
            oci.verify_release(self.release("event-ai"), "local", "event-ai")
        self.ensure()
        self.assertEqual(len(self.vault.calls), 4)

    def test_failed_sync_is_retried_on_next_run(self):
        self.vault.fail = True
        with self.assertRaises(lc.ConfigError):
            self.ensure()
        self.vault.fail = False
        changed, _ = self.ensure()
        self.assertEqual(changed, ["event-ai", "next-to-you", "next-to-you-ui"])

    # AC-5: błąd OCI i tryb awaryjny

    def test_oci_failure_names_step_and_repair_command_and_stops(self):
        self.vault.fail = True
        with self.assertRaises(lc.ConfigError) as caught:
            self.ensure()
        message = str(caught.exception)
        self.assertIn("OCI_READ_FAILED (krok: oci sync local/event-ai)", message)
        self.assertIn("oci session authenticate --profile-name synthetic-profile --region eu-amsterdam-1", message)
        self.assertFalse((self.secrets / "event-ai/LLM_API_KEY").exists())

    def test_missing_descriptor_points_to_provisioning(self):
        (self.descriptors / "local-next-to-you.json").unlink()
        with self.assertRaisesRegex(lc.ConfigError, "DESCRIPTOR_MISSING .*provision-local"):
            self.ensure()

    def test_explicit_fallback_uses_last_valid_generation(self):
        self.ensure()
        for service in SOURCES:
            self.write_descriptor(service, 2)
        self.vault.fail = True
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            changed, output = self.ensure(fallback="last-valid")
        self.assertEqual(changed, [])
        self.assertIn("READY local event-ai fallback", output)
        self.assertIn("CONFIG_FALLBACK=last-valid", stderr.getvalue())
        self.assertNotIn(MARKER, stderr.getvalue() + output)

    def test_fallback_refuses_corrupted_or_missing_generation(self):
        self.vault.fail = True
        with self.assertRaisesRegex(lc.ConfigError, "NO_VALID_GENERATION"):
            self.ensure(fallback="last-valid")
        self.vault.fail = False
        self.ensure()
        (self.release("event-ai") / "files/LLM_API_KEY").write_text("synthetic-tampered")
        self.vault.fail = True
        with self.assertRaisesRegex(lc.ConfigError, "GENERATION_CHECKSUM"):
            self.ensure(fallback="last-valid")

    # Projekcja: wartości ustawione ręcznie

    def test_manual_value_blocks_projection_unless_overwrite(self):
        directory = self.secrets / "event-ai"
        directory.mkdir(parents=True, mode=0o700)
        self.secrets.chmod(0o700)
        (directory / "LLM_API_KEY").write_text("synthetic-manual")
        with self.assertRaisesRegex(lc.ConfigError, "PROJECTION_CONFLICT event-ai/LLM_API_KEY"):
            self.ensure()
        self.assertEqual((directory / "LLM_API_KEY").read_text(), "synthetic-manual")
        self.assertFalse((self.secrets / "next-to-you/oauth_google_client_secret").exists())
        self.ensure(overwrite=True)
        self.assertEqual((directory / "LLM_API_KEY").read_text(), f"{MARKER}-LLM_API_KEY-1")

    def test_identical_manual_value_is_adopted_without_change(self):
        directory = self.secrets / "next-to-you"
        directory.mkdir(parents=True, mode=0o700)
        self.secrets.chmod(0o700)
        (directory / "oauth_google_client_secret").write_text(f"{MARKER}-oauth_google_client_secret-1")
        (directory / "oauth_google_client_secret").chmod(0o644)
        changed, _ = self.ensure()
        self.assertNotIn("next-to-you", changed)
        self.assertEqual(stat.S_IMODE((directory / "oauth_google_client_secret").stat().st_mode), 0o600)

    def test_symlinked_target_or_registry_is_refused(self):
        self.ensure()
        target = self.secrets / "event-ai/LLM_API_KEY"
        target.unlink()
        target.symlink_to(self.base / "elsewhere")
        with self.assertRaisesRegex(lc.ConfigError, "PROJECTION_TARGET_UNSAFE"):
            self.ensure()
        target.unlink()
        registry = self.secrets / lc.REGISTRY
        registry.chmod(0o644)
        with self.assertRaisesRegex(lc.ConfigError, "REGISTRY_UNSAFE"):
            self.ensure()

    def test_catalog_change_points_to_descriptor_refresh(self):
        path = self.descriptors / "local-event-ai.json"
        doc = json.loads(path.read_text())
        doc["catalog_sha256"] = "0" * 64
        path.write_text(json.dumps(doc))
        with self.assertRaisesRegex(lc.ConfigError, "CATALOG_VERSION .*provision-local --target-secret-id"):
            self.ensure()

    def test_repair_command_uses_descriptor_region(self):
        path = self.descriptors / "local-event-ai.json"
        doc = json.loads(path.read_text())
        doc["region"] = "eu-frankfurt-1"
        path.write_text(json.dumps(doc))
        self.vault.fail = True
        with self.assertRaisesRegex(lc.ConfigError, "--region eu-frankfurt-1"):
            self.ensure()

    def test_name_removed_from_bundle_removes_only_projected_file(self):
        self.ensure()
        self.vault.values["event-ai"] = {"LLM_API_KEY": f"{MARKER}-only"}
        self.write_descriptor("event-ai", 2)
        changed, _ = self.ensure()
        self.assertIn("event-ai", changed)
        self.assertFalse((self.secrets / "event-ai/IMAGE_API_KEY").exists())

    def test_cli_failure_prints_only_codes(self):
        self.vault.fail = True
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = lc.main(["ensure", "--secrets-root", str(self.secrets), "--descriptors", str(self.descriptors),
                            "--oci-root", str(self.oci_root), "--profile", "synthetic-profile"])
        self.assertEqual(code, 1)
        self.assertTrue(stderr.getvalue().startswith("BLOCKED: OCI_"))
        self.assertNotIn(MARKER, stdout.getvalue() + stderr.getvalue())

    # Porządek .env

    def test_env_check_blocks_stale_overrides(self):
        env = self.base / ".env"
        env.write_text("COMPOSE_PROJECT_NAME=event-map-local\nLLM_PROVIDER=ollama\n"  # pragma: allowlist secret -- synthetic .env names, no value
                       "EVENT_AI_PATH=../removed-worktree\nNEXT_TO_YOU_PATH=" + str(self.base) + "\nLEGACY_FLAG=1\n")
        errors, warnings = lc.env_check(env, REPO / ".env.example", repo=self.base)
        self.assertEqual(errors, ["LLM_PROVIDER: jedynym dostawcą jest anthropic",
                                  "EVENT_AI_PATH: katalog nie istnieje"])
        self.assertEqual(warnings, ["LEGACY_FLAG: nieznana w .env.example"])

    def test_env_check_warns_about_blank_line_that_hides_the_bundle(self):
        env = self.base / ".env"
        env.write_text("NTY_IMAGE_STORAGE_OCI_BUCKET=\nNTY_IMAGE_STORAGE_OCI_REGION=eu-amsterdam-1\n")  # pragma: allowlist secret -- synthetic .env names, no value
        errors, warnings = lc.env_check(env, REPO / ".env.example", repo=self.base)
        self.assertEqual((errors, warnings), ([], [
            "NTY_IMAGE_STORAGE_OCI_BUCKET: pusta linia przesłania wartość z bundle OCI; usuń ją"]))

    def test_env_check_expands_home_in_paths(self):
        env = self.base / ".env"
        env.write_text("EVENT_AI_PATH=~\n")
        errors, _ = lc.env_check(env, REPO / ".env.example", repo=self.base)
        self.assertEqual(errors, [])

    # Aktualność checkoutów z *_PATH

    def git(self, directory, *args):
        subprocess.run(["git", "-C", str(directory), "-c", "user.email=t@example.test", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
                       check=True, capture_output=True)

    def make_checkout(self, name, behind=0):
        """Checkout z lokalnym origin (inny katalog, bez sieci); `behind` commitów jest tylko w origin."""
        origin, work = self.base / f"{name}-origin", self.base / name
        origin.mkdir()
        self.git(origin, "init", "-q", "-b", "main")
        self.git(origin, "commit", "-q", "--allow-empty", "-m", "first")
        subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
        for index in range(behind):
            self.git(origin, "commit", "-q", "--allow-empty", "-m", f"next {index}")
        if behind:
            self.git(work, "fetch", "-q", "origin")
        return work

    def notes_for(self, **paths):
        env = self.base / ".env"
        env.write_text("".join(f"{name}={path}\n" for name, path in paths.items()))
        return lc.stale_checkout_notes(env, repo=self.base)

    def test_stale_checkout_warns_when_behind_local_origin(self):
        work = self.make_checkout("event-ai", behind=2)
        warnings, notes = self.notes_for(EVENT_AI_PATH=work)
        self.assertEqual(warnings, ["EVENT_AI_PATH: branch main jest za origin/main o 2 commit(ów); "
                                    "zaktualizuj checkout albo użyj worktree z origin/main"])
        self.assertEqual(notes, [])

    def test_current_checkout_has_no_warning(self):
        warnings, notes = self.notes_for(EVENT_AI_PATH=self.make_checkout("event-ai"))
        self.assertEqual((warnings, notes), ([], []))

    def test_stale_check_does_not_use_network(self):
        # Origin zniknął po sklonowaniu: gdyby sprawdzenie robiło fetch, ten katalog byłby błędem.
        work = self.make_checkout("event-ai", behind=1)
        shutil.rmtree(self.base / "event-ai-origin")
        warnings, _ = self.notes_for(EVENT_AI_PATH=work)
        self.assertEqual(len(warnings), 1)

    def test_missing_origin_branch_and_detached_head_are_information(self):
        local = self.make_checkout("event-ai")
        self.git(local, "checkout", "-q", "-b", "feature")
        detached = self.make_checkout("next-to-you")
        self.git(detached, "checkout", "-q", "--detach")
        warnings, notes = self.notes_for(EVENT_AI_PATH=local, NEXT_TO_YOU_PATH=detached)
        self.assertEqual(warnings, [])
        self.assertEqual(notes, ["EVENT_AI_PATH: brak lokalnego origin/feature, pominięto sprawdzenie aktualności",
                                 "NEXT_TO_YOU_PATH: odłączony HEAD, pominięto sprawdzenie aktualności"])

    def test_directory_outside_git_is_information_and_other_names_are_skipped(self):
        plain = self.base / "plain"
        plain.mkdir()
        inner = self.make_checkout("outer") / "inner"
        inner.mkdir()
        env = self.base / ".env"
        env.write_text(f"NEXT_TO_YOU_UI_PATH={plain}\nNEXT_TO_YOU_PATH={inner}\nEVENT_AI_PATH=missing\nSOME_DIR={plain}\n")
        warnings, notes = lc.stale_checkout_notes(env, repo=self.base)
        self.assertEqual(warnings, [])
        self.assertEqual(notes, ["NEXT_TO_YOU_UI_PATH: katalog nie jest repozytorium Git, pominięto sprawdzenie aktualności",
                                 "NEXT_TO_YOU_PATH: katalog nie jest repozytorium Git, pominięto sprawdzenie aktualności"])

    def test_env_check_cli_prints_stale_warning_without_failing(self):
        work = self.make_checkout("event-ai", behind=1)
        env = self.base / ".env"
        env.write_text(f"EVENT_AI_PATH={work}\n")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = lc.main(["env-check", "--env-file", str(env), "--example", str(REPO / ".env.example")])
        self.assertEqual(code, 0)
        self.assertIn("WARN .env EVENT_AI_PATH: branch main jest za origin/main o 1 commit(ów)", stderr.getvalue())

    def test_env_example_has_no_active_compose_default_overrides(self):
        active = [line.split("=")[0] for line in (REPO / ".env.example").read_text().splitlines()
                  if line and not line.startswith("#")]
        for name in ["LLM_PROVIDER", "AI_EVENT_SEARCH_LLM_PROVIDER", "LLM_MODEL", "AI_SEARCH_ENABLED"]:
            self.assertNotIn(name, active)

    # Provisioning LOCAL z DEV

    def test_provision_copies_only_shared_values_and_writes_valid_descriptor(self):
        requests = []

        def runner(command, **kwargs):
            if "get" in command and "secret" in command and "--version-number" not in command:
                sid = command[command.index("--secret-id") + 1]
                return subprocess.CompletedProcess(command, 0, json.dumps(
                    {"data": {"id": sid, "current-version-number": 3}}).encode(), b"")
            if "create-base64" in command:
                request = json.loads(Path(command[command.index("--from-json") + 1][7:]).read_text())
                requests.append(request)
                return subprocess.CompletedProcess(command, 0, json.dumps(
                    {"data": {"id": "ocid1.vaultsecret.oc1.eu-amsterdam-1.localnew"}}).encode(), b"")
            sid = command[command.index("--secret-id") + 1]
            values = {"LLM_API_KEY": MARKER, "LLM_BASE_URL": "https://synthetic.invalid",
                      "NTY_MCP_OAUTH_CLIENT_SECRET": MARKER}
            payload = {"environment": "dev", "service": "event-ai", "class": "secret",
                       "values": {k: v for k, v in values.items() if oci.load_catalog()[1]["event-ai"][k]["class"] == "secret"}}
            data = {"secret-id": sid, "version-number": 3, "secret-bundle-content": {
                "content-type": "BASE64", "content": base64.b64encode(json.dumps(payload).encode()).decode()}}
            return subprocess.CompletedProcess(command, 0, json.dumps({"data": data}).encode(), b"")

        secret, version, names = lc.provision_local(
            "event-ai", "secret", "ocid1.vaultsecret.oc1.eu-amsterdam-1.devsource",
            "ocid1.compartment.oc1..synthetic", "ocid1.vault.oc1.eu-amsterdam-1.synthetic.vault",
            "ocid1.key.oc1.eu-amsterdam-1.synthetic.key", "eu-amsterdam-1", "synthetic-profile",
            "security_token", self.base / "out", runner=runner)
        self.assertEqual(names, ["LLM_API_KEY"])
        self.assertEqual(requests[0]["secretName"], "event-map-local-event-ai-secret")
        payload = json.loads(base64.b64decode(requests[0]["secretContentContent"]))
        self.assertEqual(payload, {"environment": "local", "service": "event-ai", "class": "secret",
                                   "values": {"LLM_API_KEY": MARKER}})
        descriptor = self.base / "out/local-event-ai.json"
        self.assertEqual(stat.S_IMODE(descriptor.stat().st_mode), 0o600)
        doc = oci.descriptor(descriptor, "local", "event-ai")
        self.assertEqual(doc["bundles"][0]["required"], ["LLM_API_KEY"])
        self.assertNotIn(MARKER, descriptor.read_text())


class ProvisionMergeTest(unittest.TestCase):
    """Istniejący bundle LOCAL: dopisanie wspólnych nazw z DEV bez utraty wartości LOCAL."""

    DEV = "ocid1.vaultsecret.oc1.eu-amsterdam-1.devsource"
    LOCAL = "ocid1.vaultsecret.oc1.eu-amsterdam-1.localtarget"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.bundles = {self.DEV: ("dev", 8, {"LLM_API_KEY": MARKER, "IMAGE_API_KEY": MARKER + "-image",
                                              "POSTGRES_URL": "postgresql://synthetic.invalid/dev"}),
                        self.LOCAL: ("local", 2, {"POSTGRES_URL": "postgresql://synthetic.invalid/local",
                                                  "QDRANT_URL": "http://synthetic.invalid:6333"})}
        self.updates = []

    def runner(self, command, **kwargs):
        sid = command[command.index("--secret-id") + 1] if "--secret-id" in command else None
        if "update-base64" in command:
            request = json.loads(Path(command[command.index("--from-json") + 1][7:]).read_text())
            payload = json.loads(base64.b64decode(request["secretContentContent"]))
            self.updates.append(payload)
            environment, version, _ = self.bundles[self.LOCAL]
            self.bundles[self.LOCAL] = (environment, version + 1, payload["values"])
            return subprocess.CompletedProcess(command, 0, json.dumps(
                {"data": {"id": self.LOCAL, "current-version-number": version + 1}}).encode(), b"")
        environment, version, values = self.bundles[sid]
        if "secret-bundle" not in command:
            return subprocess.CompletedProcess(command, 0, json.dumps(
                {"etag": "synthetic-etag", "data": {"id": sid, "current-version-number": version}}).encode(), b"")
        payload = {"environment": environment, "service": "event-ai", "class": "secret", "values": values}
        data = {"secret-id": sid, "version-number": version, "secret-bundle-content": {
            "content-type": "BASE64", "content": base64.b64encode(json.dumps(payload).encode()).decode()}}
        return subprocess.CompletedProcess(command, 0, json.dumps({"data": data}).encode(), b"")

    def provision(self, source):
        return lc.provision_local("event-ai", "secret", source, None, None, None, "eu-amsterdam-1",
                                  "synthetic-profile", "security_token", self.base / "out",
                                  target_secret_id=self.LOCAL, runner=self.runner)

    def test_merge_keeps_local_values_and_pins_new_version(self):
        secret, version, copied = self.provision(self.DEV)
        self.assertEqual((secret, version, copied), (self.LOCAL, 3, ["IMAGE_API_KEY", "LLM_API_KEY"]))
        values = self.updates[0]["values"]
        self.assertEqual(values["POSTGRES_URL"], "postgresql://synthetic.invalid/local")
        self.assertEqual(values["LLM_API_KEY"], MARKER)
        doc = oci.descriptor(self.base / "out/local-event-ai.json", "local", "event-ai")
        self.assertEqual(doc["bundles"][0]["names"], ["IMAGE_API_KEY", "LLM_API_KEY", "POSTGRES_URL", "QDRANT_URL"])
        self.assertEqual(doc["bundles"][0]["version_number"], 3)
        self.assertNotIn(MARKER, (self.base / "out/local-event-ai.json").read_text())

    def test_equal_values_create_no_new_version(self):
        self.provision(self.DEV)
        self.provision(self.DEV)
        self.assertEqual(len(self.updates), 1)

    def test_source_without_required_name_is_refused_before_write(self):
        environment, version, values = self.bundles[self.DEV]
        self.bundles[self.DEV] = (environment, version, {"IMAGE_API_KEY": MARKER})
        with self.assertRaisesRegex(lc.ConfigError, "REQUIRED_MISSING"):
            self.provision(self.DEV)
        self.assertEqual(self.updates, [])

    def test_failed_create_reports_write_codes(self):
        for code, expected in [(2, "OCI_WRITE_UNCONFIRMED"), (1, "OCI_WRITE_FAILED")]:
            failing = lambda command, **kwargs: subprocess.CompletedProcess(command, code, b"", b"")
            with self.assertRaisesRegex(lc.ConfigError, expected):
                lc.create_bundle("event-ai", "secret", {"LLM_API_KEY": MARKER}, "ocid1.compartment.oc1..synthetic",
                                 "ocid1.vault.oc1.eu-amsterdam-1.synthetic", "ocid1.key.oc1.eu-amsterdam-1.synthetic",
                                 "eu-amsterdam-1", "synthetic-profile", "security_token", failing)

    def test_pin_only_without_source_does_not_write(self):
        with self.assertRaisesRegex(lc.ConfigError, "REQUIRED_MISSING"):
            self.provision(None)
        self.provision(self.DEV)
        secret, version, copied = self.provision(None)
        self.assertEqual((version, copied, len(self.updates)), (3, [], 1))
        doc = oci.descriptor(self.base / "out/local-event-ai.json", "local", "event-ai")
        self.assertEqual(doc["bundles"][0]["required"], ["LLM_API_KEY"])


class LocalUpTest(unittest.TestCase):
    """bin/local-up z atrapami compose, local_config i seeda: kolejność i przełączniki."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        (self.repo / "bin").mkdir()
        shutil.copy(REPO / "bin/local-up", self.repo / "bin/local-up")
        shutil.copy(REPO / "bin/ai-mode.sh", self.repo / "bin/ai-mode.sh")
        self.log = self.repo / "calls.log"
        self.stub("compose", 'echo "compose $*" >> "$LOG"')
        self.stub("seed-synthetic-events", 'echo "seed $*" >> "$LOG"; exit ${STUB_SEED_RC:-0}')
        self.stub("secrets", 'echo "secrets $*" >> "$LOG"; exit ${STUB_CHECK_RC:-0}')
        (self.repo / "bin/local_config.py").write_text(
            "import os, sys\n"
            "open(os.environ['LOG'], 'a').write('config ' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[1] == 'ensure':\n"
            "    if os.environ.get('STUB_FAIL'):\n"
            "        print('BLOCKED: OCI_READ_FAILED', file=sys.stderr); sys.exit(int(os.environ['STUB_FAIL']))\n"
            "    print('READY local event-ai synced generation=x')\n"
            "    print('CHANGED ' + os.environ.get('STUB_CHANGED', '-'))\n")
        (self.repo / ".env").write_text("COMPOSE_PROJECT_NAME=event-map-synthetic\n")  # pragma: allowlist secret -- synthetic project name, no value

    def copy_stack_lock(self):
        for name in ("stack_lock.py", "stack_gate.py"):
            shutil.copy(REPO / "bin" / name, self.repo / "bin" / name)

    def stub(self, name, body):
        path = self.repo / "bin" / name
        path.write_text("#!/usr/bin/env bash\n" + body + "\n")
        path.chmod(0o755)

    def run_up(self, *args, **env):
        environment = {k: v for k, v in os.environ.items()
                       if not k.startswith(("CONFIG_", "SEED", "PROJECT", "COMPOSE_PROJECT_NAME", "EVENT_MAP_STACK_LOCK",
                                            "EVENT_MAP_AI_MODE", "LLM_"))}
        # The host engine is not measured in these tests: both resource checks are off unless a test turns them on.
        environment.update({"LOG": str(self.log), "EVENT_MAP_SECRETS_DIR": str(self.repo / "secrets"),
                            "EVENT_MAP_STACK_MIN_FREE_MEMORY_GIB": "0", "EVENT_MAP_STACK_MAX_FULL": "0", **env})
        result = subprocess.run([str(self.repo / "bin/local-up"), *args], cwd=self.repo, env=environment,
                                capture_output=True, text=True, timeout=30)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return result, calls

    def test_default_syncs_starts_recreates_changed_waits_and_seeds(self):
        result, calls = self.run_up(STUB_CHANGED="event-ai next-to-you")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(calls[0].startswith("config env-check"))
        self.assertTrue(calls[1].startswith("config ensure --secrets-root"))
        self.assertIn("--fallback none", calls[1])
        self.assertEqual(calls[2:], [
            "secrets check full-ai",
            "compose up -d --build",
            "compose up -d --no-deps --force-recreate event-ai next-to-you",
            "compose up -d --wait --wait-timeout 900",
            "seed --engine docker --project event-map-synthetic"])

    def test_seed_can_be_disabled_and_unchanged_config_skips_recreate(self):
        result, calls = self.run_up(SEED="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("seed") for c in calls))
        self.assertFalse(any("force-recreate" in c for c in calls))
        self.assertIn("SEED=0", result.stdout)

    def test_off_mode_starts_stack_and_skips_synthetic_seed_with_notice(self):
        for seed in ({}, {"SEED": "1"}):
            with self.subTest(seed=seed):
                self.log.unlink(missing_ok=True)
                result, calls = self.run_up(EVENT_MAP_AI_MODE="off", **seed)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(any(c.startswith("compose") and "up -d" in c for c in calls))
                self.assertFalse(any(c.startswith("seed") for c in calls))
                self.assertIn("EVENT_MAP_AI_MODE=off", result.stdout)
                self.assertIn("reference-seed", result.stdout)

    def test_off_mode_never_recreates_event_ai_or_qdrant_after_config_change(self):
        result, calls = self.run_up(EVENT_MAP_AI_MODE="off", STUB_CHANGED="event-ai qdrant next-to-you")
        self.assertEqual(result.returncode, 0, result.stderr)
        recreate = [c for c in calls if "force-recreate" in c]
        self.assertEqual(len(recreate), 1, calls)
        self.assertIn("next-to-you", recreate[0])
        self.assertNotIn("event-ai", recreate[0])
        self.assertNotIn("qdrant", recreate[0])

    def test_off_mode_skips_recreate_when_only_ai_services_changed(self):
        result, calls = self.run_up(EVENT_MAP_AI_MODE="off", STUB_CHANGED="event-ai")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any("force-recreate" in c for c in calls), calls)

    def test_default_mode_still_recreates_event_ai_after_config_change(self):
        result, calls = self.run_up(STUB_CHANGED="event-ai next-to-you")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any("force-recreate" in c and "event-ai" in c for c in calls), calls)

    def test_deterministic_without_script_stops_before_config_and_compose(self):
        result, calls = self.run_up(EVENT_MAP_AI_MODE="deterministic", LLM_SCRIPTS_DIR=str(self.repo / "scripts"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("LLM_SCRIPT_FILE", result.stderr)
        self.assertFalse(any(c.startswith(("compose", "seed", "secrets")) or "ensure" in c for c in calls))

    def test_oci_failure_stops_before_compose_with_explicit_fallback_hint(self):
        result, calls = self.run_up(STUB_FAIL="1")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(any(c.startswith("compose") for c in calls))
        self.assertIn("CONFIG_FALLBACK=last-valid", result.stderr)
        self.assertIn("CONFIG_SOURCE=local", result.stderr)

    def test_projection_conflict_does_not_suggest_oci_fallback(self):
        result, calls = self.run_up(STUB_FAIL="3")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("CONFIG_FALLBACK", result.stderr)
        self.assertFalse(any(c.startswith("compose") for c in calls))

    def test_missing_required_secrets_stop_before_compose(self):
        result, calls = self.run_up(STUB_CHECK_RC="1", CONFIG_SOURCE="local")
        self.assertEqual(result.returncode, 1)
        self.assertIn("brak wymaganych sekretów", result.stderr)
        self.assertFalse(any(c.startswith("compose") for c in calls))

    def test_seed_failure_fails_make_up(self):
        result, calls = self.run_up(STUB_SEED_RC="2")
        self.assertEqual(result.returncode, 2)
        self.assertTrue(calls[-1].startswith("seed"))

    def test_seed_uses_process_compose_project_before_env_file(self):
        _, calls = self.run_up(COMPOSE_PROJECT_NAME="event-map-process")
        self.assertEqual(calls[-1], "seed --engine docker --project event-map-process")
        _, calls = self.run_up(COMPOSE_PROJECT_NAME="event-map-process", PROJECT="event-map-explicit")
        self.assertEqual(calls[-1], "seed --engine docker --project event-map-explicit")

    def test_busy_stack_lock_blocks_run(self):
        import fcntl
        self.copy_stack_lock()
        lock_dir = self.repo / "lock"
        lock_dir.mkdir(mode=0o700)
        fd = os.open(lock_dir / "stack.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        result, calls = self.run_up(EVENT_MAP_STACK_LOCK_DIR=str(lock_dir))
        self.assertEqual(result.returncode, 2)
        self.assertIn("busy", result.stderr)
        # Only the cheap environment check runs before the queue; OCI, build and seed wait for the lock.
        self.assertEqual(calls, ["config env-check"])

    def test_fallback_and_overwrite_flags_are_passed(self):
        _, calls = self.run_up(CONFIG_FALLBACK="last-valid", CONFIG_OVERWRITE="1", SEED="0")
        self.assertIn("--fallback last-valid --overwrite", calls[1])

    def test_local_source_skips_oci(self):
        result, calls = self.run_up(CONFIG_SOURCE="local", SEED="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("config ensure") for c in calls))
        self.assertIn("CONFIG_SOURCE=local", result.stderr)

    def test_config_only_does_not_start_stack(self):
        result, calls = self.run_up("--config-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith(("compose", "seed")) for c in calls))

    def test_whole_run_holds_one_stack_lock(self):
        self.copy_stack_lock()
        self.stub("compose", 'echo "compose lock=${EVENT_MAP_STACK_LOCK_TOKEN:-none}" >> "$LOG"')
        lock_dir = self.repo / "lock"
        lock_dir.mkdir(mode=0o700)
        result, calls = self.run_up(SEED="0", EVENT_MAP_STACK_LOCK_DIR=str(lock_dir))
        self.assertEqual(result.returncode, 0, result.stderr)
        compose_calls = [c for c in calls if c.startswith("compose")]
        self.assertTrue(compose_calls)
        self.assertNotIn("lock=none", " ".join(compose_calls))

    def test_seed_runs_after_the_stack_lock_is_released(self):
        # AC-5: the lock covers configuration, build and `up --wait`; the synthetic seed does not hold it.
        self.copy_stack_lock()
        probe = (
            'python3 -c "import fcntl, os, sys\n'
            'fd = os.open(sys.argv[1], os.O_RDWR)\n'
            'try:\n'
            '    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
            '    print(\'free\')\n'
            'except BlockingIOError:\n'
            '    print(\'held\')\n'
            '" "$EVENT_MAP_STACK_LOCK_DIR/stack.lock"'
        )
        self.stub("seed-synthetic-events", f'echo "seed lock=$({probe})" >> "$LOG"')
        self.stub("compose", f'echo "compose lock=$({probe})" >> "$LOG"')
        lock_dir = self.repo / "lock"
        lock_dir.mkdir(mode=0o700)
        result, calls = self.run_up(EVENT_MAP_STACK_LOCK_DIR=str(lock_dir))
        self.assertEqual(result.returncode, 0, result.stderr)
        compose_calls = [c for c in calls if c.startswith("compose")]
        self.assertTrue(compose_calls)
        self.assertEqual({c for c in compose_calls}, {"compose lock=held"})
        self.assertEqual(calls[-1], "seed lock=free")

    def test_another_start_can_take_the_lock_while_the_seed_runs(self):
        self.copy_stack_lock()
        marker = self.repo / "second-start.log"
        # The seed waits until a second `stack_lock.py` operation has run: it can only have run if the lock was free.
        self.stub("seed-synthetic-events",
                  f'python3 "{REPO}/bin/stack_lock.py" sh -c \'echo entered > "{marker}"\'; echo "seed after second start" >> "$LOG"')
        lock_dir = self.repo / "lock"
        lock_dir.mkdir(mode=0o700)
        result, calls = self.run_up(EVENT_MAP_STACK_LOCK_DIR=str(lock_dir))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(marker.read_text().strip(), "entered")
        self.assertEqual(calls[-1], "seed after second start")

    def test_start_is_blocked_by_the_resource_gate_before_configuration_and_build(self):
        # AC-3 for `make up`: low engine memory ends with BLOCKED before OCI, build and seed.
        self.copy_stack_lock()
        engine = self.repo / "engine"
        engine.mkdir()
        docker = engine / "docker"
        docker.write_text('#!/bin/sh\ncase "$1" in info) echo 2147483648 ;; *) ;; esac\n')
        docker.chmod(0o755)
        lock_dir = self.repo / "lock"
        lock_dir.mkdir(mode=0o700)
        result, calls = self.run_up(EVENT_MAP_STACK_LOCK_DIR=str(lock_dir), EVENT_MAP_STACK_MIN_FREE_MEMORY_GIB="3",
                                    PATH=f"{engine}:{os.environ['PATH']}")
        self.assertEqual(result.returncode, 2)
        self.assertIn("BLOCKED: not enough free engine memory", result.stderr)
        self.assertFalse(any(c.startswith(("config ensure", "compose", "seed", "secrets")) for c in calls), calls)

    def test_config_only_is_serialized_without_the_resource_gate(self):
        self.copy_stack_lock()
        lock_dir = self.repo / "lock"
        lock_dir.mkdir(mode=0o700)
        result, calls = self.run_up("--config-only", EVENT_MAP_STACK_LOCK_DIR=str(lock_dir),
                                    EVENT_MAP_STACK_MIN_FREE_MEMORY_GIB="3", EVENT_MAP_STACK_MAX_FULL="2",
                                    PATH=f"{self.repo}/missing-engine:{os.environ['PATH']}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c.startswith("config ensure") for c in calls))

    def test_unknown_switch_values_are_rejected(self):
        for env in [{"CONFIG_SOURCE": "vault"}, {"CONFIG_FALLBACK": "any"}]:
            result, _ = self.run_up(**env)
            self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
