#!/usr/bin/env python3
"""Non-regression tests of MAIR-617: what the role writes to the vault.

Unit tests of roles/k8s_instance_secrets/filter_plugins/vault.py, no network,
no cluster:

    python3 -m unittest tests/test_vault_filters.py
"""

import base64
import importlib.util
import pathlib
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "vault_filters", ROOT / "roles/k8s_instance_secrets/filter_plugins/vault.py"
)
vault = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vault)

ENTRIES = {"restic_password": "restic-password", "admin_password": "admin-password", "sealing_keys": "sealing-keys"}


def b64(text):
    return base64.b64encode(text.encode()).decode()


def slurped(path, content):
    return {"source": path, "content": b64(content)}


def key(name, crt="Y3J0", tls_key="a2V5"):
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": name,
            "namespace": "kube-system",
            "labels": {"sealedsecrets.bitnami.com/sealed-secrets-key": "active"},
            "uid": "cluster-assigned",
            "resourceVersion": "42",
            "creationTimestamp": "2026-10-01T00:00:00Z",
        },
        "type": "kubernetes.io/tls",
        "data": {"tls.crt": crt, "tls.key": tls_key},
    }


class VaultIds(unittest.TestCase):
    def test_keeps_only_the_instance_path_and_known_names(self):
        listed = [
            {"id": "1", "name": "restic-password", "path": "/mairie360/dev"},
            {"id": "2", "name": "restic-password", "path": "/mairie360/prod"},
            {"id": "3", "name": "other", "path": "/mairie360/dev"},
            {"id": "4", "name": "sealing-keys", "path": "/mairie360/dev"},
        ]
        ids = vault.vault_ids(listed, "/mairie360/dev", ENTRIES.values())
        self.assertEqual(ids, {"restic-password": "1", "sealing-keys": "4"})

    def test_missing_secrets_are_reported_sorted(self):
        self.assertEqual(
            vault.vault_missing({"sealing-keys": "4"}, ENTRIES.values()),
            ["admin-password", "restic-password"],
        )
        self.assertEqual(vault.vault_missing({}, []), [])


class LegacyFiles(unittest.TestCase):
    PREFIXES = {"restic_password": "restic", "admin_password": "admin"}

    def test_sorts_plain_and_suffixed_copies_of_the_instance_only(self):
        files = [
            slurped("/home/op/.mairie360/restic-mairie360-dev.txt", "r1\n"),
            slurped("/home/op/.mairie360/restic-mairie360-dev.txt.123.2026-10-20~", "r0\n"),
            slurped("/home/op/.mairie360/admin-mairie360-dev.txt.from-argocd", "a0\n"),
            slurped("/home/op/.mairie360/admin-mairie360-devx.txt", "other instance"),
            {"skipped": True},
        ]
        out = vault.vault_legacy_files(files, self.PREFIXES, "mairie360", "dev", "workstation")
        self.assertEqual(out["exact"], {"restic_password": "r1"})
        self.assertEqual(
            [(c["key"], c["content"]) for c in out["candidates"]],
            [("restic_password", "r1"), ("restic_password", "r0"), ("admin_password", "a0")],
        )
        self.assertTrue(out["candidates"][1]["source"].startswith("workstation:/home/op/"))


class GeneratedWrites(unittest.TestCase):
    def plan(self, current, finals, candidates=()):
        return vault.vault_generated_writes(current, finals, list(candidates), ENTRIES, "sealed on mairie360/dev")

    def test_nothing_written_when_the_vault_already_holds_the_values(self):
        writes = self.plan({"restic_password": "r", "admin_password": "a"}, {"restic_password": "r", "admin_password": "a"})
        self.assertEqual(writes, [])

    def test_new_value_written_when_the_vault_is_empty(self):
        writes = self.plan({"restic_password": "", "admin_password": ""}, {"restic_password": "r", "admin_password": "a"})
        self.assertEqual(
            [(w["entry"], w["content"]) for w in writes],
            [("admin-password", "a"), ("restic-password", "r")],
        )

    def test_admin_hash_on_the_instance_writes_nothing(self):
        # resolve_generated.yml leaves admin_password out of the writes then.
        writes = self.plan({"restic_password": "r", "admin_password": "a"}, {"restic_password": "r"})
        self.assertEqual(writes, [])

    def test_legacy_copies_are_archived_before_the_final_value(self):
        candidates = [
            {"key": "restic_password", "content": "old", "source": "workstation:restic.txt~"},
            {"key": "restic_password", "content": "r", "source": "workstation:restic.txt"},
            {"key": "restic_password", "content": "old", "source": "workstation:restic.txt.from-x"},
        ]
        writes = self.plan({"restic_password": "", "admin_password": ""}, {"restic_password": "r"}, candidates)
        self.assertEqual([w["content"] for w in writes], ["old", "r"])
        self.assertIn("archived workstation:restic.txt~", writes[0]["description"])
        self.assertEqual(writes[-1]["description"], "MAIR-617 sealed on mairie360/dev")

    def test_archives_are_flagged_and_the_current_value_not_rewritten(self):
        # The vault already holds the value kept; an older copy is archived
        # (disabled by vault_write.yml), the current value is not written
        # again: archives never count as current (vault_current_revisions).
        candidates = [{"key": "admin_password", "content": "leftover", "source": "argocd:admin.txt.2026"}]
        writes = self.plan({"restic_password": "r", "admin_password": "a"}, {"restic_password": "r"}, candidates)
        self.assertEqual([(w["entry"], w["content"], w["archive"]) for w in writes], [("admin-password", "leftover", True)])
        self.assertTrue(writes[0]["description"].startswith(vault.ARCHIVE_PREFIX))

    def test_final_value_is_last_and_not_an_archive(self):
        candidates = [{"key": "restic_password", "content": "r0", "source": "workstation:restic.txt~"}]
        writes = self.plan({"restic_password": "", "admin_password": ""}, {"restic_password": "r1"}, candidates)
        self.assertEqual([(w["content"], w["archive"]) for w in writes], [("r0", True), ("r1", False)])

    def test_admin_hash_keeps_the_plain_copy_current_not_an_older_one(self):
        # CodeRabbit on ansible#61: instance holds the admin hash, vault empty,
        # the plain-named copy and an older suffixed one. resolve_generated.yml
        # now passes the plain copy as the final value: it is written last,
        # the older copy only archived.
        candidates = [
            {"key": "admin_password", "content": "a1", "source": "workstation:admin.txt"},
            {"key": "admin_password", "content": "a0", "source": "workstation:admin.txt.20260101~"},
        ]
        writes = self.plan({"restic_password": "r", "admin_password": ""}, {"restic_password": "r", "admin_password": "a1"}, candidates)
        self.assertEqual([(w["content"], w["archive"]) for w in writes], [("a0", True), ("a1", False)])

    def test_instance_value_replaces_a_different_vault_value_and_keeps_it_as_history(self):
        # The instance wins: the vault's old value stays as the previous version.
        writes = self.plan({"restic_password": "vault", "admin_password": ""}, {"restic_password": "cluster"})
        self.assertEqual([(w["entry"], w["content"]) for w in writes], [("restic-password", "cluster")])


class CurrentRevisions(unittest.TestCase):
    def listed(self, key, versions):
        return {"item": key, "json": {"versions": versions}}

    def test_newest_enabled_non_archive_is_current(self):
        listed = [self.listed("restic_password", [
            {"revision": 1, "status": "enabled", "description": "MAIR-617 sealed on mairie360/dev"},
            {"revision": 2, "status": "disabled", "description": "MAIR-617 sealed on mairie360/dev"},
            # CodeRabbit on ansible#61: an archive left enabled by a run that
            # stopped before writing the current value must not be read.
            {"revision": 3, "status": "enabled", "description": vault.ARCHIVE_PREFIX + "workstation:restic.txt~"},
        ])]
        self.assertEqual(vault.vault_current_revisions(listed, ["restic_password", "admin_password"]),
                         {"restic_password": 1, "admin_password": None})

    def test_no_version_or_only_archives_is_none(self):
        listed = [
            self.listed("restic_password", []),
            self.listed("admin_password", [{"revision": 1, "status": "enabled", "description": vault.ARCHIVE_PREFIX + "x"}]),
        ]
        self.assertEqual(vault.vault_current_revisions(listed, ["restic_password", "admin_password"]),
                         {"restic_password": None, "admin_password": None})


class StaleArchives(unittest.TestCase):
    """CodeRabbit on ansible#61: archives left enabled by a stopped run are disabled on the next one."""

    def listed(self, key, versions):
        return {"item": key, "json": {"versions": versions}}

    def test_enabled_archives_are_stale_disabled_ones_and_values_are_not(self):
        archive = vault.ARCHIVE_PREFIX + "workstation:restic.txt~"
        listed = [
            self.listed("restic_password", [
                {"revision": 3, "status": "enabled", "description": archive},
                {"revision": 1, "status": "enabled", "description": archive},
                {"revision": 2, "status": "enabled", "description": "sealed on mairie360/dev"},
                {"revision": 4, "status": "disabled", "description": archive},
            ]),
            self.listed("admin_password", [{"revision": 1, "status": "enabled", "description": "seed"}]),
        ]
        current = {"restic_password": 2, "admin_password": 1}
        self.assertEqual(
            vault.vault_stale_archives(listed, ["restic_password", "admin_password"], current),
            [{"key": "restic_password", "revision": 1}, {"key": "restic_password", "revision": 3}],
        )

    def test_nothing_listed_nothing_stale(self):
        self.assertEqual(vault.vault_stale_archives([], ["restic_password"], {"restic_password": None}), [])


class TruncatedListings(unittest.TestCase):
    """CodeRabbit on ansible#61: a version outside the page read could be the current one."""

    def test_only_listings_shorter_than_their_total_are_reported(self):
        listed = [
            {"item": "restic_password", "json": {"total_count": 2, "versions": [{"revision": 1}, {"revision": 2}]}},
            {"item": "admin_password", "json": {"total_count": 101, "versions": [{"revision": n} for n in range(100)]}},
            {"item": "sealing-keys", "json": {"total_count": 0, "versions": []}},
        ]
        self.assertEqual(vault.vault_truncated_listings(listed), ["admin_password"])


class SealingKeyWrites(unittest.TestCase):
    def test_one_version_per_key_not_stored_yet(self):
        writes = vault.vault_sealing_key_writes(
            [key("sealed-secrets-keyb"), key("sealed-secrets-keya")], [], ["sealed-secrets-keya"], "sealing-keys"
        )
        self.assertEqual([w["description"] for w in writes], ["sealed-secrets-keyb"])
        self.assertEqual(writes[0]["entry"], "sealing-keys")

    def test_second_run_writes_nothing(self):
        keys = [key("sealed-secrets-keya"), key("sealed-secrets-keyb")]
        first = vault.vault_sealing_key_writes(keys, [], [], "sealing-keys")
        second = vault.vault_sealing_key_writes(keys, [], [w["description"] for w in first], "sealing-keys")
        self.assertEqual(len(first), 2)
        self.assertEqual(second, [])

    def test_keys_only_in_the_legacy_backup_are_uploaded_once(self):
        writes = vault.vault_sealing_key_writes(
            [key("sealed-secrets-keyb")], [key("sealed-secrets-keya"), key("sealed-secrets-keyb", crt="b2xk")], [], "sealing-keys"
        )
        self.assertEqual([w["description"] for w in writes], ["sealed-secrets-keyb", "sealed-secrets-keya"])
        # The instance's copy wins over the legacy one of the same name.
        self.assertIn("Y3J0", writes[0]["content"])

    def test_manifest_restores_the_key_without_cluster_fields(self):
        manifest = yaml.safe_load(vault.vault_sealing_key_writes([key("k")], [], [], "sealing-keys")[0]["content"])
        self.assertEqual(manifest["metadata"], {
            "name": "k",
            "namespace": "kube-system",
            "labels": {"sealedsecrets.bitnami.com/sealed-secrets-key": "active"},
        })
        self.assertEqual(manifest["data"], {"tls.crt": "Y3J0", "tls.key": "a2V5"})
        self.assertEqual(manifest["type"], "kubernetes.io/tls")


class ExternalSecrets(unittest.TestCase):
    """MAIR-803: a CI run types nothing; values passed once are kept in the vault."""

    NAMES = {"resend_api_key": "RESEND_API_KEY", "s3_access_key": "S3_ACCESS_KEY",
             "cockpit_token": "COCKPIT_TOKEN", "admin_email": "ADMIN_EMAIL"}
    VAULT_KEYS = ["resend_api_key", "cockpit_token"]

    def resolve(self, explicit=None, environment=None, vault_values=None, admin=""):
        return vault.resolve_external_secrets(self.NAMES, explicit or {}, environment or {},
                                              vault_values or {}, self.VAULT_KEYS, admin)

    def test_explicit_then_environment_then_vault(self):
        vault_values = {"resend_api_key": "re_vault", "cockpit_token": "ck_vault"}
        got = self.resolve(explicit={"resend_api_key": "re_explicit"},
                           environment={"resend_api_key": "re_env", "cockpit_token": "ck_env"},
                           vault_values=vault_values)
        self.assertEqual(got["resend_api_key"], "re_explicit")
        self.assertEqual(got["cockpit_token"], "ck_env")
        self.assertEqual(self.resolve(environment={"resend_api_key": ""}, vault_values=vault_values)["resend_api_key"],
                         "re_vault", "an empty variable does not hide the vault")

    def test_only_vault_keys_come_from_the_vault(self):
        got = self.resolve(vault_values={"s3_access_key": "leaked", "resend_api_key": "re"})
        self.assertEqual(got["s3_access_key"], "")
        self.assertEqual(got["resend_api_key"], "re")

    def test_admin_email_falls_back_on_the_sealed_one_only_last(self):
        self.assertEqual(self.resolve(admin="sealed@example.org")["admin_email"], "sealed@example.org")
        self.assertEqual(self.resolve(environment={"admin_email": "new@example.org"}, admin="sealed@example.org")["admin_email"],
                         "new@example.org")
        self.assertEqual(self.resolve()["admin_email"], "", "nothing anywhere stays empty: the play then fails")

    def test_every_name_is_resolved(self):
        self.assertEqual(set(self.resolve()), set(self.NAMES))

    def test_finals_hold_only_non_empty_vault_keys(self):
        resolved = {"resend_api_key": "re", "cockpit_token": "", "s3_access_key": "s3"}
        self.assertEqual(vault.vault_external_finals(resolved, self.VAULT_KEYS), {"resend_api_key": "re"})

    def test_a_value_read_from_the_vault_is_not_written_again(self):
        vault_values = {"resend_api_key": "re", "cockpit_token": "", "restic_password": "", "admin_password": ""}
        finals = vault.vault_external_finals(self.resolve(vault_values=vault_values), self.VAULT_KEYS)
        self.assertEqual(vault.vault_generated_writes(vault_values, finals, [], ENTRIES | {"resend_api_key": "resend-api-key", "cockpit_token": "cockpit-token"}, "l"), [])

    def test_a_new_value_becomes_the_current_version(self):
        vault_values = {"resend_api_key": "re_old", "cockpit_token": ""}
        finals = vault.vault_external_finals(self.resolve(environment={"resend_api_key": "re_new"}, vault_values=vault_values), self.VAULT_KEYS)
        writes = vault.vault_generated_writes(vault_values, finals, [], {"resend_api_key": "resend-api-key", "cockpit_token": "cockpit-token"}, "l")
        self.assertEqual([(w["entry"], w["content"], w["archive"]) for w in writes], [("resend-api-key", "re_new", False)])


class QuotaOverflows(unittest.TestCase):
    """Scaleway keeps 20 versions per secret: never start a write it would refuse."""

    def listed(self, **counts):
        return [{"item": entry.replace("_", "-"), "json": {"total_count": n}} for entry, n in counts.items()]

    def writes(self, entry, n):
        return [{"entry": entry, "content": "c", "description": f"d{i}"} for i in range(n)]

    def test_writes_up_to_the_limit_pass(self):
        writes = self.writes("restic-password", 2) + self.writes("sealing-keys", 1)
        self.assertEqual(vault.vault_quota_overflows(self.listed(restic_password=18, sealing_keys=0), writes, 20), [])

    def test_every_secret_past_the_limit_is_reported(self):
        writes = self.writes("admin-password", 2) + self.writes("sealing-keys", 1) + self.writes("restic-password", 1)
        listed = self.listed(admin_password=19, sealing_keys=20, restic_password=3)
        self.assertEqual(
            vault.vault_quota_overflows(listed, writes, 20),
            [
                "admin-password: 19 versions stored + 2 new > 20",
                "sealing-keys: 20 versions stored + 1 new > 20",
            ],
        )

    def test_nothing_planned_never_overflows(self):
        self.assertEqual(vault.vault_quota_overflows(self.listed(sealing_keys=25), [], 20), [])


class ReadbackMismatches(unittest.TestCase):
    def result(self, written, read):
        return {"item": {"item": {"entry": "restic-password", "content": written, "description": "d"}}, "json": {"data": b64(read)}}

    def test_reports_only_versions_read_back_differently(self):
        results = [self.result("same", "same"), self.result("sent", "other"), {"skipped": True}]
        self.assertEqual(vault.vault_readback_mismatches(results), ["restic-password: d"])


class BucketKeys(unittest.TestCase):
    """MAIR-619: the per-bucket S3 keys mairie360/Infra writes into the vault."""

    def test_each_bucket_key_fills_its_own_variables(self):
        got = vault.vault_bucket_keys({
            "backup_s3_key": '{"access_key": "SCWBACKUP", "secret_key": "bk"}',
            "elearning_s3_key": '{"access_key": "SCWLEARN", "secret_key": "el"}',
        })
        self.assertEqual(got, {
            "backup_access_key_id": "SCWBACKUP", "backup_secret_access_key": "bk",
            "s3_access_key": "SCWLEARN", "s3_secret_key": "el",
        })

    def test_the_templates_key_fills_the_variables_of_mairie360_api(self):
        got = vault.vault_bucket_keys({"templates_s3_key": '{"access_key": "SCWTPL", "secret_key": "tp"}'})
        self.assertEqual(got, {"templates_access_key": "SCWTPL", "templates_secret_key": "tp"})

    def test_missing_empty_or_malformed_versions_give_nothing(self):
        self.assertEqual(vault.vault_bucket_keys({}), {})
        self.assertEqual(vault.vault_bucket_keys({"backup_s3_key": "", "elearning_s3_key": "not json"}), {})
        self.assertEqual(vault.vault_bucket_keys({"backup_s3_key": '{"access_key": "SCWX"}'}), {},
                         "never half a key")
        self.assertEqual(vault.vault_bucket_keys({"backup_s3_key": '["SCWX", "s"]'}), {})

    def test_vault_keys_fill_the_s3_secrets_but_variables_still_win(self):
        names = ["s3_access_key", "s3_secret_key", "backup_access_key_id", "backup_secret_access_key"]
        from_vault = vault.vault_bucket_keys({"elearning_s3_key": '{"access_key": "SCWLEARN", "secret_key": "el"}'})
        got = vault.resolve_external_secrets(names, {}, {"s3_access_key": "SCWENV"}, from_vault, list(from_vault), "")
        self.assertEqual(got["s3_access_key"], "SCWENV", "an explicit value still wins")
        self.assertEqual(got["s3_secret_key"], "el")
        self.assertEqual(got["backup_access_key_id"], "", "no backup key in the vault: other sources apply")

    def test_bucket_keys_are_never_written_back(self):
        defaults = yaml.safe_load((ROOT / "roles/k8s_instance_secrets/defaults/main.yml").read_text())
        self.assertIn("backup_s3_key", defaults["vault_value_keys"])
        self.assertIn("elearning_s3_key", defaults["vault_value_keys"])
        self.assertNotIn("backup_s3_key", defaults["vault_external_keys"])
        self.assertNotIn("elearning_s3_key", defaults["vault_external_keys"])
        self.assertEqual(defaults["vault_entries"]["backup_s3_key"], "backup-s3-key", "name of mairie360/Infra modules/instance")
        # MAIR-1274: the read-only key of the templates bucket, never prompted nor written here.
        self.assertEqual(defaults["vault_entries"]["templates_s3_key"], "templates-s3-key", "name of mairie360/Infra modules/instance")
        self.assertIn("templates_s3_key", defaults["vault_value_keys"])
        self.assertNotIn("templates_s3_key", defaults["vault_external_keys"])
        self.assertEqual(defaults["instance_secret_env"]["templates_access_key"], "TEMPLATES_S3_ACCESS_KEY")
        self.assertEqual(defaults["vault_entries"]["elearning_s3_key"], "elearning-s3-key")


if __name__ == "__main__":
    unittest.main()
