"""Security and activation contract for pinned OCI configuration (synthetic only)."""
import base64
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("oci_config", REPO / "bin/oci_config.py")
oci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oci)
MARKER = "synthetic-sensitive-marker-7db32"


class OciConfigTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "private"
        self.doc_path = self.base / "deployment.json"
        self.doc = self.make_doc()
        self.save()
        self.calls = []

    def make_doc(self, service="event-ai", environment="local", version=1):
        name = {"event-ai": "IMAGE_API_KEY", "next-to-you": "APP_AUTH_TOKEN_SECRET",
                "next-to-you-ui": "CARTO_BASEMAPS_API_KEY"}[service]
        return {"schema_version": 1, "environment": environment, "service": service,
                "catalog_sha256": hashlib.sha256(oci.CATALOG.read_bytes()).hexdigest(),
                "region": "eu-amsterdam-1", "bundles": [{"class": "public" if service.endswith("-ui") else "secret",
                "secret_id": "ocid1.vaultsecret.oc1.eu-amsterdam-1.synthetic", "version_number": version,
                "names": [name], "required": [name]}]}

    def save(self):
        self.doc_path.write_text(json.dumps(self.doc))

    def response(self, command, **kwargs):
        self.calls.append((command, kwargs))
        bundle = self.doc["bundles"][len(self.calls) % len(self.doc["bundles"]) - 1]
        payload = {"environment": self.doc["environment"], "service": self.doc["service"],
                   "class": bundle["class"], "values": {x: MARKER for x in bundle["names"]}}
        data = {"secret-id": bundle["secret_id"], "version-number": bundle["version_number"],
                "secret-bundle-content": {"content-type": "BASE64", "content": base64.b64encode(json.dumps(payload).encode()).decode()}}
        return subprocess.CompletedProcess(command, 0, json.dumps({"data": data}).encode(), b"")

    def sync(self, runner=None):
        return oci.sync(self.doc_path, self.root, self.doc["environment"], self.doc["service"],
                        "synthetic-profile", "security_token", runner or self.response)

    def modified_response(self, change):
        def run(command, **kwargs):
            response = self.response(command, **kwargs)
            data = json.loads(response.stdout)
            change(data)
            response.stdout = json.dumps(data).encode()
            return response
        return run

    def change_payload(self, change):
        def update(data):
            content = data["data"]["secret-bundle-content"]
            payload = json.loads(base64.b64decode(content["content"]))
            change(payload)
            content["content"] = base64.b64encode(json.dumps(payload).encode()).decode()
        return self.modified_response(update)

    def test_pinned_fetch_and_private_atomic_release(self):
        release = self.sync()
        self.assertEqual((release / "files/IMAGE_API_KEY").read_text(), MARKER)
        self.assertEqual((self.root / "local/event-ai/current").resolve(), release)
        self.assertEqual(stat.S_IMODE(release.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((release / "files/IMAGE_API_KEY").stat().st_mode), 0o600)
        command, kwargs = self.calls[0]
        self.assertIn("--version-number", command)
        self.assertNotIn("--stage", command)
        self.assertNotIn(MARKER, " ".join(command))
        self.assertEqual(kwargs["env"]["OCI_CLI_RC_FILE"], os.devnull)
        self.assertNotIn(MARKER, (release / "release.json").read_text())
        self.assertEqual(list(release.parent.glob(".pending-*")), [])

    def test_rotation_and_explicit_rollback_keep_immutable_generations(self):
        old = self.sync()
        self.doc["bundles"][0]["version_number"] = 2
        self.save()
        new = self.sync()
        self.assertNotEqual(old, new)
        self.assertEqual(json.loads((old / "release.json").read_text())["descriptor"]["bundles"][0]["version_number"], 1)
        self.doc["bundles"][0]["version_number"] = 1
        self.save()
        rollback = self.sync()
        self.assertEqual((self.root / "local/event-ai/current").resolve(), rollback)
        self.assertTrue(old.is_dir() and new.is_dir())

    def test_managed_network_proxy_survives_without_oci_overrides(self):
        transport = {"HTTPS_PROXY": "http://synthetic-proxy.invalid:8080",
                     "https_proxy": "http://synthetic-proxy.invalid:8080",
                     "NO_PROXY": "localhost"}
        with patch.dict(os.environ, {**transport, "OCI_CLI_ENDPOINT": "https://untrusted.invalid",
                                     "OCI_CLI_DEBUG": "true", "IMAGE_API_KEY": MARKER}):
            self.sync()
        child = self.calls[0][1]["env"]
        for name, value in transport.items():
            self.assertEqual(child[name], value)
        for name in ["OCI_CLI_ENDPOINT", "OCI_CLI_DEBUG", "IMAGE_API_KEY"]:
            self.assertNotIn(name, child)

    def test_bad_payloads_never_activate_over_existing_generation(self):
        old = self.sync()
        mutations = [lambda p: p.update(environment="dev"), lambda p: p.update(service="next-to-you"),
                     lambda p: p.update(**{"class": "parameter"}), lambda p: p.update(values={}),
                     lambda p: p["values"].update(UNDECLARED=MARKER),
                     lambda p: p["values"].update(IMAGE_API_KEY=""),
                     lambda p: p["values"].update(IMAGE_API_KEY=123),
                     lambda p: p["values"].update(IMAGE_API_KEY="x\x00y")]
        for change in mutations:
            with self.subTest(change=change), self.assertRaises(oci.ConfigError):
                self.sync(self.change_payload(change))
            self.assertEqual((self.root / "local/event-ai/current").resolve(), old)
            self.assertEqual(len(list(old.parent.iterdir())), 1)

    def test_provider_failure_version_mismatch_and_malformed_json_fail_closed(self):
        for runner in [lambda *a, **k: subprocess.CompletedProcess(a, 1, MARKER.encode(), MARKER.encode()),
                       lambda *a, **k: subprocess.CompletedProcess(a, 0, MARKER.encode(), b""),
                       self.modified_response(lambda d: d["data"].update({"version-number": 99})),
                       self.modified_response(lambda d: d["data"].update({"secret-id": "other"}))]:
            with self.assertRaises(oci.ConfigError):
                self.sync(runner)
        self.assertFalse(self.root.exists())

    def test_catalog_uses_pydantic_aliases_and_pins_catalog_revision(self):
        bundle = self.doc["bundles"][0]
        bundle.update({"class": "parameter", "names": ["LLM_PROVIDER"], "required": ["LLM_PROVIDER"]})
        self.save()
        release = self.sync(self.change_payload(lambda p: p.update(values={"LLM_PROVIDER": "ollama"})))
        self.assertEqual((release / "files/LLM_PROVIDER").read_text(), "ollama")
        for wrong in ["AI_SEARCH_ENABLED", "ENABLED", "PROVIDER"]:
            bundle.update(names=[wrong], required=[wrong])
            self.save()
            with self.assertRaisesRegex(oci.ConfigError, "CATALOG_BOUNDARY"):
                self.sync()
        self.doc["catalog_sha256"] = "outdated"
        self.save()
        with self.assertRaisesRegex(oci.ConfigError, "CATALOG_VERSION"):
            self.sync()

    def test_catalog_keeps_explicit_configtree_filenames(self):
        self.doc = self.make_doc("next-to-you")
        names = ["SPRING_MAIL_PROPERTIES_MAIL_SMTP_AUTH", "SPRING_MAIL_PROPERTIES_MAIL_SMTP_STARTTLS_ENABLE"]
        self.doc["bundles"][0].update({"class": "parameter", "names": names, "required": names})
        self.save()
        release = self.sync()
        self.assertEqual(sorted(p.name for p in (release / "files").iterdir()),
                         ["spring.mail.properties.mail.smtp.auth",
                          "spring.mail.properties.mail.smtp.starttls.enable"])

    def test_completed_example_descriptors_match_catalog_classification(self):
        for example in sorted((REPO / "config/oci").glob("*/*.example.json")):
            with self.subTest(example=example.name, environment=example.parent.name):
                doc = json.loads(example.read_text())
                doc["catalog_sha256"] = hashlib.sha256(oci.CATALOG.read_bytes()).hexdigest()
                self.doc_path.write_text(json.dumps(doc))
                oci.descriptor(self.doc_path, doc["environment"], doc["service"])

    def test_legacy_ide_aliases_cannot_be_silently_activated(self):
        self.doc = self.make_doc("next-to-you")
        for name in ["APP_AUTH_TOKENSECRET", "NTY_SECURITY_DEV_MODE_ENABLED", "NTY_TO_EVENT_AI_CLIENT_ID"]:
            with self.subTest(name=name):
                self.doc["bundles"][0].update({"class": "secret" if "SECRET" in name else "parameter",
                                              "names": [name], "required": [name]})
                self.save()
                with self.assertRaisesRegex(oci.ConfigError, "CATALOG_BOUNDARY"):
                    self.sync()
        self.assertFalse(self.root.exists())

    def test_output_inside_another_git_checkout_is_rejected(self):
        foreign = self.base / "other-repo"
        foreign.mkdir()
        (foreign / ".git").mkdir()
        self.root = foreign / "private-config"
        with self.assertRaisesRegex(oci.ConfigError, "OUTPUT_IN_REPOSITORY"):
            self.sync()
        self.assertFalse(self.root.exists())

    def test_duplicate_fields_rejected(self):
        with self.assertRaisesRegex(oci.ConfigError, "DUPLICATE_FIELD"):
            oci.decode_json(b'{"values":{},"values":{}}', 100)

    def test_size_limit_and_illegal_names(self):
        with self.assertRaisesRegex(oci.ConfigError, "SIZE_LIMIT"):
            self.sync(self.change_payload(lambda p: p["values"].update(IMAGE_API_KEY="a" * 25_001)))
        for name in ["../../outside", "oci_config/child", "UNDECLARED"]:
            self.doc["bundles"][0]["names"] = [name]
            self.doc["bundles"][0]["required"] = [name]
            self.save()
            with self.assertRaisesRegex(oci.ConfigError, "CATALOG_BOUNDARY"):
                self.sync()
        self.assertFalse(self.root.exists())

    def test_ui_exports_only_allowlisted_public_javascript(self):
        self.doc = self.make_doc("next-to-you-ui")
        self.save()
        release = self.sync()
        text = (release / "runtime-config.js").read_text()
        self.assertIn("cartoBasemapsApiKey", text)
        self.assertEqual(stat.S_IMODE((release / "runtime-config.js").stat().st_mode), 0o644)
        self.doc["bundles"][0].update(names=["IMAGE_API_KEY"], required=["IMAGE_API_KEY"])
        self.save()
        with self.assertRaisesRegex(oci.ConfigError, "CATALOG_BOUNDARY"):
            self.sync()
        self.doc["bundles"][0]["class"] = "secret"
        self.save()
        with self.assertRaisesRegex(oci.ConfigError, "PUBLIC_BOUNDARY"):
            self.sync()

    def test_json_string_in_ui_is_serialized_without_executable_interpolation(self):
        self.doc = self.make_doc("next-to-you-ui")
        self.save()
        value = "');throw new Error('synthetic'); //\n\""
        release = self.sync(self.change_payload(lambda p: p["values"].update(CARTO_BASEMAPS_API_KEY=value)))
        js = (release / "runtime-config.js").read_text()
        self.assertEqual(json.loads(js.removeprefix("window.eventMapConfig = ").removesuffix(";\n")),
                         {"cartoBasemapsApiKey": value})

    def test_filesystem_failure_cleans_staging_and_preserves_active_generation(self):
        old = self.sync()
        with patch.object(oci, "write_private", side_effect=OSError(MARKER)):
            with self.assertRaises(OSError):
                self.sync()
        self.assertEqual((self.root / "local/event-ai/current").resolve(), old)
        self.assertEqual(list(old.parent.glob(".pending-*")), [])

    def test_symlink_and_insecure_output_roots_are_rejected(self):
        self.root.mkdir(mode=0o755)
        self.root.chmod(0o755)
        with self.assertRaisesRegex(oci.ConfigError, "PRIVATE_DIRECTORY_REQUIRED"):
            self.sync()
        self.root.rmdir()
        self.root.symlink_to(self.base, target_is_directory=True)
        with self.assertRaisesRegex(oci.ConfigError, "UNSAFE_PATH"):
            self.sync()

    def test_concurrent_publication_does_not_override_lock(self):
        old = self.sync()
        with oci.release_lock(old.parent.parent):
            with self.assertRaisesRegex(oci.ConfigError, "SYNC_BUSY"):
                self.sync()
        self.assertEqual((self.root / "local/event-ai/current").resolve(), old)

    def test_real_cli_boundary_never_prints_sensitive_provider_error(self):
        fake = self.base / "oci"
        fake.write_text("#!/bin/sh\nprintf '%s' '" + MARKER + "' >&2\nexit 1\n")
        fake.chmod(0o700)
        result = subprocess.run([str(REPO / "bin/secrets"), "oci", "sync", "--deployment", str(self.doc_path),
                                 "--root", str(self.root), "--environment", "local", "--service", "event-ai",
                                 "--profile", "synthetic"], capture_output=True,
                                env={**os.environ, "PATH": str(self.base) + os.pathsep + os.environ["PATH"]})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, b"BLOCKED: OCI_READ_FAILED\n")
        self.assertNotIn(MARKER.encode(), result.stdout + result.stderr)
        self.assertFalse(self.root.exists())

    def test_compose_requires_resolved_matching_generations(self):
        releases = []
        for service in sorted(oci.SERVICES):
            self.doc = self.make_doc(service)
            self.save()
            releases.append(self.sync())
        calls = []
        def runner(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        oci.compose(releases, "local", ["config", "--quiet"], runner)
        self.assertEqual(len(calls), 1)
        self.assertNotIn(MARKER, str(calls))
        with self.assertRaises(oci.ConfigError):
            oci.compose(releases, "dev", ["up"], runner)
        with self.assertRaisesRegex(oci.ConfigError, "PIN_GENERATION_PATH"):
            oci.compose([releases[0].parent.parent / "current"] + releases[1:], "local", ["up"], runner)
        (releases[0] / "files" / self.make_doc(sorted(oci.SERVICES)[0])["bundles"][0]["names"][0]).unlink()
        with self.assertRaisesRegex(oci.ConfigError, "INCOMPLETE_RELEASE"):
            oci.compose(releases, "local", ["up"], runner)

    @unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI unavailable")
    def test_actual_compose_merge_removes_base_environment_and_secret_values(self):
        env = {**os.environ, "OCI_AI_RELEASE": str(self.base / "ai"), "OCI_BE_RELEASE": str(self.base / "be"),
               "OCI_UI_RELEASE": str(self.base / "ui"), "EVENT_MAP_SECRETS_DIR": str(self.base / "legacy"),
               "COMPOSE_DISABLE_ENV_FILE": "1"}
        result = subprocess.run(["docker", "compose", "-f", str(REPO / "compose.yaml"), "-f", str(REPO / "compose.oci.yaml"),
                                 "config", "--format", "json"], env=env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(config["services"]["event-ai"]["environment"],
                         {"EVENT_MAP_SECRETS_DIR": "/run/secrets", "CRAWL4_AI_BASE_DIRECTORY": "/tmp"})
        backend = config["services"]["next-to-you"]["environment"]
        self.assertNotIn("DB_PASSWORD", backend)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", backend)
        self.assertEqual(backend["SPRING_CONFIG_IMPORT"], "configtree:/run/secrets/")
        self.assertFalse(config["services"]["next-to-you-ui"].get("environment"))
        self.assertNotIn(MARKER.encode(), result.stdout + result.stderr)
        for service in ["event-ai", "next-to-you"]:
            mount = next(v for v in config["services"][service]["volumes"] if v["target"] == "/run/secrets")
            self.assertTrue(mount["read_only"])
            self.assertFalse(mount["bind"]["create_host_path"])


class OciSetValueTest(unittest.TestCase):
    SECRET_ID = "ocid1.vaultsecret.oc1.eu-amsterdam-1.synthetic"
    NEW_VALUE = "synthetic-new-value-91c4e"

    def setUp(self):
        self.calls = []
        self.uploaded = None
        self.request_path = None

    def runner(self, existing, write_code=0, new_version=5, write_id=None, write_error=None):
        def run(command, **kwargs):
            self.calls.append(command)
            if command[-4:-1] == ["secret", "get", "--secret-id"]:
                body = {"etag": "synthetic-etag", "data": {"id": self.SECRET_ID, "current-version-number": 4}}
                return subprocess.CompletedProcess(command, 0, json.dumps(body).encode(), b"")
            if "secret-bundle" in command:
                self.assertEqual(command[command.index("--version-number") + 1], "4")
                payload = {"environment": "dev", "service": "event-ai", "class": "secret", "values": existing}
                data = {"secret-id": self.SECRET_ID, "version-number": 4,
                        "secret-bundle-content": {"content-type": "BASE64",
                                                  "content": base64.b64encode(json.dumps(payload).encode()).decode()}}
                return subprocess.CompletedProcess(command, 0, json.dumps({"data": data}).encode(), b"")
            self.request_path = command[command.index("--from-json") + 1].removeprefix("file://")
            self.assertEqual(stat.S_IMODE(os.stat(self.request_path).st_mode), 0o600)
            self.uploaded = json.loads(Path(self.request_path).read_text())
            if write_error is not None:
                raise write_error
            data = {"id": write_id or self.SECRET_ID, "current-version-number": new_version}
            return subprocess.CompletedProcess(command, write_code, json.dumps({"data": data}).encode(),
                                               MARKER.encode())
        return run

    def set_value(self, existing, name="LLM_API_KEY", values=None, runner=None, **overrides):
        args = {"environment": "dev", "service": "event-ai", "kind": "secret",
                "secret_id": self.SECRET_ID, "name": name, "region": "eu-amsterdam-1",
                "profile": "synthetic-profile", "auth": "security_token"}
        args.update(overrides)
        answers = iter(values or [self.NEW_VALUE, self.NEW_VALUE])
        return oci.set_value(**args, runner=runner or self.runner(existing),
                             read_value=lambda label: next(answers))

    def test_adds_value_to_pinned_bundle_with_if_match_without_exposing_it(self):
        version, replaced = self.set_value({"IMAGE_API_KEY": MARKER})

        self.assertEqual((version, replaced), (5, False))
        self.assertEqual(len(self.calls), 3)
        self.assertIn("update-base64", self.calls[2])
        for command in self.calls:
            self.assertFalse(any(MARKER in part or self.NEW_VALUE in part for part in command))
        payload = json.loads(base64.b64decode(self.uploaded["secretContentContent"]))
        self.assertEqual(payload, {"environment": "dev", "service": "event-ai", "class": "secret",
                                   "values": {"IMAGE_API_KEY": MARKER, "LLM_API_KEY": self.NEW_VALUE}})
        self.assertEqual(self.uploaded["secretId"], self.SECRET_ID)
        self.assertEqual(self.uploaded["ifMatch"], "synthetic-etag")
        self.assertFalse(Path(self.request_path).parent.exists())

    def test_replaces_existing_value(self):
        _, replaced = self.set_value({"LLM_API_KEY": MARKER})
        self.assertTrue(replaced)

    def test_rejects_name_outside_catalog_class(self):
        for name, kind in [("NOT_IN_CATALOG", "secret"), ("LLM_MODEL", "secret"),
                           ("LLM_API_KEY", "parameter")]:
            with self.subTest(name=name, kind=kind), self.assertRaisesRegex(oci.ConfigError, "CATALOG_BOUNDARY"):
                self.set_value({}, name=name, kind=kind)
        self.assertEqual(self.calls, [])

    def test_rejects_invalid_or_unconfirmed_value_before_write(self):
        cases = [(["", ""], "VALUE_TYPE"), ([" padded ", " padded "], "VALUE_TYPE"),
                 (["a\x00b", "a\x00b"], "VALUE_TYPE"), ([self.NEW_VALUE, "other"], "VALUE_MISMATCH")]
        for values, code in cases:
            with self.subTest(code=code), self.assertRaisesRegex(oci.ConfigError, code):
                self.set_value({}, values=values)
        self.assertTrue(all("update-base64" not in command for command in self.calls))

    def test_unknown_existing_name_blocks_instead_of_silent_drop(self):
        with self.assertRaisesRegex(oci.ConfigError, "VALUE_SET"):
            self.set_value({"NOT_IN_CATALOG": MARKER})
        self.assertTrue(all("update-base64" not in command for command in self.calls))

    def test_oversized_bundle_is_rejected_before_write(self):
        with self.assertRaisesRegex(oci.ConfigError, "SIZE_LIMIT"):
            self.set_value({}, values=["x" * 25_000, "x" * 25_000])

    def test_write_outcomes_use_static_codes_and_clean_up(self):
        cases = [({"write_code": 1}, "OCI_WRITE_FAILED"), ({"write_code": 2}, "OCI_WRITE_UNCONFIRMED"),
                 ({"new_version": 6}, "OCI_RESPONSE"), ({"write_id": "ocid1.vaultsecret.oc1.eu-amsterdam-1.other"}, "OCI_RESPONSE"),
                 ({"write_error": OSError("boom")}, "OCI_UNAVAILABLE"),
                 ({"write_error": subprocess.TimeoutExpired("oci", 1)}, "OCI_UNAVAILABLE")]
        for options, code in cases:
            with self.subTest(code=code, options=sorted(options)):
                self.calls = []
                with self.assertRaisesRegex(oci.ConfigError, code):
                    self.set_value({}, runner=self.runner({}, **options))
                self.assertFalse(Path(self.request_path).parent.exists())

    def test_main_reports_only_names_and_version(self):
        runner = self.runner({"IMAGE_API_KEY": MARKER})
        original = oci.set_value
        injected = lambda *args, **kwargs: original(*args, **kwargs, runner=runner,
                                                    read_value=lambda label: self.NEW_VALUE)
        with patch.object(oci, "set_value", injected), \
                patch("sys.stdout") as stdout, patch("sys.stderr") as stderr:
            code = oci.main(["set-value", "--environment", "dev", "--service", "event-ai", "--class", "secret",
                             "--secret-id", self.SECRET_ID, "--name", "LLM_API_KEY",
                             "--region", "eu-amsterdam-1", "--profile", "p"])
        written = "".join(str(c.args[0]) for c in stdout.write.call_args_list + stderr.write.call_args_list)
        self.assertEqual(code, 0)
        self.assertIn("READY dev event-ai secret LLM_API_KEY added version_number=5", written)
        self.assertNotIn(MARKER, written)
        self.assertNotIn(self.NEW_VALUE, written)


    def migrate(self, existing, renames, drops=(), **overrides):
        args = {"environment": "dev", "service": "event-ai", "kind": "secret", "secret_id": self.SECRET_ID,
                "region": "eu-amsterdam-1", "profile": "p", "auth": "security_token"}
        args.update(overrides)
        runner = args.pop("runner", None) or self.runner(existing)
        return oci.migrate_names(**args, renames=renames, drops=list(drops), runner=runner)

    def test_renames_values_without_exposing_them(self):
        version, (moved, dropped) = self.migrate(
            {"ANTHROPIC_API_KEY": MARKER, "OPENAI_API_KEY": MARKER + "2", "POSTGRES_URL": MARKER + "3"},
            {"ANTHROPIC_API_KEY": "LLM_API_KEY", "OPENAI_API_KEY": "IMAGE_API_KEY"})  # pragma: allowlist secret -- synthetic name mapping, no value

        self.assertEqual(version, 5)
        self.assertEqual(sorted(moved), ["IMAGE_API_KEY", "LLM_API_KEY"])
        payload = json.loads(base64.b64decode(self.uploaded["secretContentContent"]))
        self.assertEqual(payload["values"], {"LLM_API_KEY": MARKER, "IMAGE_API_KEY": MARKER + "2",
                                             "POSTGRES_URL": MARKER + "3"})
        self.assertEqual(self.uploaded["ifMatch"], "synthetic-etag")
        for command in self.calls:
            self.assertFalse(any(MARKER in part for part in command))

    def test_drops_obsolete_names(self):
        _, (moved, dropped) = self.migrate({"OPENAI_MODEL": MARKER, "POSTGRES_URL": MARKER}, {}, drops=["OPENAI_MODEL"])
        self.assertEqual((moved, dropped), ([], ["OPENAI_MODEL"]))
        payload = json.loads(base64.b64decode(self.uploaded["secretContentContent"]))
        self.assertEqual(list(payload["values"]), ["POSTGRES_URL"])

    def test_rejects_unknown_target_existing_target_and_leftover_legacy_names(self):
        cases = [({"A": "NOT_IN_CATALOG"}, {"A": MARKER}, "CATALOG_BOUNDARY"),
                 ({"ANTHROPIC_API_KEY": "LLM_API_KEY"}, {"ANTHROPIC_API_KEY": MARKER, "LLM_API_KEY": MARKER}, "TARGET_EXISTS"),  # pragma: allowlist secret -- synthetic
                 ({"ANTHROPIC_API_KEY": "LLM_API_KEY"}, {"ANTHROPIC_API_KEY": MARKER, "OPENAI_MODEL": MARKER}, "VALUE_SET")]  # pragma: allowlist secret -- synthetic
        for renames, existing, code in cases:
            with self.subTest(code=code), self.assertRaisesRegex(oci.ConfigError, code):
                self.migrate(existing, renames)
        self.assertTrue(all("update-base64" not in command for command in self.calls))

    def test_nothing_to_migrate_is_rejected(self):
        with self.assertRaisesRegex(oci.ConfigError, "NOTHING_TO_MIGRATE"):
            self.migrate({}, {})

    def test_nothing_found_under_old_names_does_not_write(self):
        with self.assertRaisesRegex(oci.ConfigError, "NOTHING_TO_MIGRATE"):
            self.migrate({"POSTGRES_URL": MARKER}, {"ANTHROPIC_API_KEY": "LLM_API_KEY"})  # pragma: allowlist secret -- synthetic
        self.assertTrue(all("update-base64" not in command for command in self.calls))

    def test_rejects_overlapping_and_duplicate_targets(self):
        for renames, drops in [({"ANTHROPIC_API_KEY": "LLM_API_KEY"}, ["ANTHROPIC_API_KEY"]),  # pragma: allowlist secret -- synthetic
                               ({"ANTHROPIC_API_KEY": "LLM_API_KEY", "OPENAI_API_KEY": "LLM_API_KEY"}, [])]:  # pragma: allowlist secret -- synthetic
            with self.subTest(renames=renames), self.assertRaisesRegex(oci.ConfigError, "NAME_SET"):
                self.migrate({}, renames, drops)

    def test_main_migrate_names_prints_names_and_version_only(self):
        runner = self.runner({"ANTHROPIC_API_KEY": MARKER, "POSTGRES_URL": MARKER + "3"})  # pragma: allowlist secret -- synthetic
        original = oci.migrate_names
        injected = lambda *args, **kwargs: original(*args, **kwargs, runner=runner)
        with patch.object(oci, "migrate_names", injected), patch("sys.stdout") as stdout, patch("sys.stderr") as stderr:
            code = oci.main(["migrate-names", "--environment", "dev", "--service", "event-ai", "--class", "secret",
                             "--secret-id", self.SECRET_ID, "--region", "eu-amsterdam-1", "--profile", "p",
                             "--rename", "ANTHROPIC_API_KEY=LLM_API_KEY"])  # pragma: allowlist secret -- synthetic
        written = "".join(str(c.args[0]) for c in stdout.write.call_args_list + stderr.write.call_args_list)
        self.assertEqual(code, 0)
        self.assertIn("READY dev event-ai secret moved=LLM_API_KEY dropped=- version_number=5", written)
        self.assertNotIn(MARKER, written)

    def test_main_rejects_malformed_rename(self):
        with patch("sys.stderr") as stderr:
            code = oci.main(["migrate-names", "--environment", "dev", "--service", "event-ai", "--class", "secret",
                             "--secret-id", self.SECRET_ID, "--region", "eu-amsterdam-1", "--profile", "p",
                             "--rename", "NOEQUALS"])
        self.assertEqual(code, 1)
        self.assertIn("RENAME_FORMAT", "".join(str(c.args[0]) for c in stderr.write.call_args_list))
