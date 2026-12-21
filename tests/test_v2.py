"""Proxmox-free regression tests. No host mounts, guest changes or network access."""

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from core import access, host, manage, recovery, settings
from core.__main__ import main


def row(path, root="/", dev="8:33", opts="rw", mid=11, parent=1):
    return f"{mid} {parent} {dev} {root} {path} rw shared:33 - ext4 /dev/example {opts}"


class Inventory(unittest.TestCase):
    def test_active_only(self):
        cfg = host.parse_config(
            "mp0: /srv/data,mp=/data\nmp1: local-lvm:vm,mp=/other\nlxc.mount.entry: /srv/backup backup none bind,ro 0 0\n[before]\nmp2: /old,mp=/old"
        )
        self.assertEqual(cfg["binds"], {"/data": "/srv/data", "/backup": "/srv/backup"})
        self.assertEqual(cfg["readonly"], ["/backup"])

    def test_stacked(self):
        m = host.parse_mounts(
            [row("/storage", opts="rw,shutdown"), row("/storage", parent=11, mid=33)]
        )
        self.assertEqual(m["/storage"].mid, "33")
        self.assertEqual(host.mount_status(m["/storage"], "8:33", "/", "ext4"), "ok")

    def test_nearest_bind(self):
        roots = {
            "/srv/d": {"uuid": "a", "root": "/"},
            "/srv/d/docs": {"uuid": "b", "root": "/Books"},
        }
        cfg = {
            "binds": {
                "/x": "/srv/d/docs/one",
                "/y": "/srv/d/documents",
                "/z": "/srv/disk",
            }
        }
        d = host.dependencies(cfg, roots)
        self.assertEqual(d["/x"]["root"], "/Books/one")
        self.assertEqual(d["/y"]["uuid"], "a")
        self.assertNotIn("/z", d)

    def test_wrong_disk(self):
        for raw, reason in [
            (row("/x", opts="rw,shutdown"), "shutdown"),
            (row("/x", dev="8:17"), "wrong source"),
            (row("/x", root="/other"), "wrong source"),
            (row("/x", opts="ro"), "read-only"),
        ]:
            self.assertEqual(
                host.mount_status(host.parse_mounts([raw])["/x"], "8:33", "/", "ext4"),
                reason,
            )

    def test_unsafe_child(self):
        for path in ["/x/../etc", "/x/lost+found", "/other"]:
            with self.assertRaises(ValueError):
                host.select_directory(path, {"/x": {}}, "1")


class Accounts(unittest.TestCase):
    def test_multi_service(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(host, "PROC", Path(d)),
            patch.object(
                host,
                "run",
                return_value="996 api 996\n999 writer 999\n0 root 0 999\ninactive",
            ),
        ):
            (Path(d) / "12").mkdir()
            (Path(d) / "12/uid_map").write_text("0 100000 997\n997 500000 1000\n")
            rules = [
                {"unit": "api"},
                {"unit": "writer", "write": ["/docs"]},
                {"unit": "server", "write": ["/docs"]},
                {"unit": "stopped"},
            ]
            accounts = access.identities("123", "12", rules)
            self.assertEqual(accounts[0]["host_uid"], 100996)
            self.assertEqual(accounts[1]["host_uid"], 500002)
            self.assertEqual(accounts[2]["state"], "select worker")
            self.assertEqual(accounts[3]["state"], "inactive")
            self.assertEqual(accounts[2]["workers"], [999])

    def test_no_user_fallback(self):
        with self.assertRaises(ValueError):
            access.mapped(1000, "0 5000 1000")

    def test_path_scope_and_duplicate_identity(self):
        users = [
            {"unit": "api", "host_uid": 101, "state": "ok", "write": ["/a"]},
            {"unit": "jobs", "host_uid": 202, "state": "ok", "write": ["/b"]},
        ]
        binds = {
            p: {"source": "/srv" + p, "state": "ok", "readonly": False}
            for p in ("/a", "/b", "/other")
        }
        with patch.object(access, "read", return_value=(0, {})):
            rows = access.permissions(users + [users[0]], binds)
            self.assertEqual(
                access.changes(rows, binds), [("/srv/a", 101), ("/srv/b", 202)]
            )
            users[0]["state"] = "select worker"
            binds["/b"]["readonly"] = True
            self.assertFalse(access.changes(access.permissions(users, binds), binds))

    def test_masks_and_owner(self):
        acl = {
            "user:": "r-x",
            "user:20": "rwx",
            "mask:": "r-x",
            "default:user:20": "rwx",
        }
        self.assertEqual(access.mode(acl, 10, 20), "r-x")
        self.assertEqual(access.mode(acl, 20, 20), "r-x")
        self.assertEqual(access.mode(acl, 10, 20, True), "rwx")
        with (
            patch.object(access, "read", return_value=(10, acl)),
            self.assertRaises(ValueError),
        ):
            access.grant("/tmp", 20)

    def test_directory_only(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(host, "run") as run,
            patch.object(
                access,
                "read",
                side_effect=[
                    (10, {}),
                    (10, {"user:20": "rwx", "default:user:20": "rwx"}),
                ],
            ),
        ):
            access.grant(d, 20)
            run.assert_called_once_with(
                "setfacl", "-P", "-m", "u:20:rwx,d:u:20:rwx", "--", d
            )


class Recovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(patch.object(recovery, "STATE", Path(self.tmp.name)))
        self.enterContext(patch.object(recovery.time, "sleep"))
        self.vols = {
            "/srv/test": {
                "uuid": "abc",
                "device": "8:33",
                "fs": "ext4",
                "root": "/",
                "state": "ok",
                "mount_id": "25",
            }
        }
        self.cfg = host.parse_config("mp0: /srv/test,mp=/storage")
        self.s = {
            "storage": self.vols,
            "recovery": {"uuids": ["abc"], "cooldown": 1800},
            "services": {},
        }
        self.enterContext(patch.object(host, "ids", return_value=["200"]))
        self.enterContext(patch.object(host, "config", return_value=self.cfg))
        self.enterContext(patch.object(host, "storage", return_value=self.vols))
        self.runtime = self.enterContext(
            patch.object(host, "runtime", return_value=("running", "500"))
        )
        self.guest = self.enterContext(patch.object(host, "namespace", return_value={}))
        self.enterContext(patch.object(os.path, "isdir", return_value=True))
        self.run = self.enterContext(patch.object(host, "run"))

    def test_preview(self):
        self.assertIn("Would reboot CT 200", recovery.execute(self.s))
        self.run.assert_not_called()

    def test_hotplug(self):
        bad = host.parse_mounts([row("/storage", opts="rw,shutdown")])
        self.guest.side_effect = [bad, bad, host.parse_mounts([row("/storage")])]
        self.runtime.side_effect = [("running", "500")] * 2 + [("running", "501")] * 2
        self.assertIn("Verified CT 200 mounts", recovery.execute(self.s, True))
        self.run.assert_called_once_with(
            "pct", "reboot", "200", "--timeout", "90", timeout=180
        )

    def test_no_restart_healthy_or_stopped(self):
        self.guest.return_value = host.parse_mounts([row("/storage")])
        recovery.execute(self.s, True)
        self.runtime.return_value = ("stopped", None)
        self.guest.return_value = {}
        recovery.execute(self.s, True)
        self.run.assert_not_called()

    def test_state_changes(self):
        self.guest.side_effect = [{}, host.parse_mounts([row("/storage")])]
        recovery.execute(self.s, True)
        self.run.assert_not_called()

    def test_other_drive_offline(self):
        self.vols["/srv/second"] = {
            **self.vols["/srv/test"],
            "uuid": "bcd",
            "state": "offline",
        }
        self.cfg["binds"]["/other"] = "/srv/second"
        recovery.execute(self.s, True)
        self.run.assert_not_called()

    def test_locks(self):
        self.cfg["lock"] = "backup"
        recovery.execute(self.s, True)
        self.cfg.pop("lock")
        self.cfg["pending"] = True
        recovery.execute(self.s, True)
        self.run.assert_not_called()

    def test_non_managed(self):
        self.s["recovery"]["uuids"] = ["def"]
        self.assertEqual(recovery.execute(self.s, True), [])
        self.run.assert_not_called()

    def test_cooldown(self):
        self.run.side_effect = RuntimeError("simulated reboot failure")
        recovery.execute(self.s, True)
        out = recovery.execute(self.s, True)
        self.assertIn("cooldown", str(out))
        self.run.assert_called_once()

    def test_mount_source_guard(self):
        self.vols["/srv/test"]["state"] = "missing"
        self.run.side_effect = ["srv-test.mount", "/dev/not-expected"]
        self.assertIn("Failed source validation", str(recovery.execute(self.s, True)))
        self.assertEqual(self.run.call_count, 2)

    def test_start_missing_unit(self):
        self.vols["/srv/test"]["state"] = "missing"
        self.run.side_effect = ["srv-test.mount", "/dev/disk/by-uuid/abc", ""]
        recovery.execute(self.s, True)
        self.run.assert_called_with("systemctl", "start", "srv-test.mount", timeout=120)

    def test_two_bad_mounts_one_reboot(self):
        self.cfg["binds"]["/second"] = "/srv/test"
        self.guest.side_effect = [
            {},
            {},
            host.parse_mounts([row("/storage"), row("/second")]),
        ]
        self.runtime.side_effect = [("running", "500")] * 2 + [("running", "502")] * 2
        recovery.execute(self.s, True)
        self.run.assert_called_once()


class CLI(unittest.TestCase):
    def test_no_double_timer(self):
        with (
            patch.object(manage, "enabled", return_value=True),
            self.assertRaises(ValueError),
        ):
            manage.toggle({"recovery": {"uuids": ["abc"]}}, True, True)

    def test_dry_precedence(self):
        for args in [
            ["--dry-run", "--json", "recovery", "disable", "--yes"],
            ["recovery", "disable", "--yes", "--dry-run", "--json"],
        ]:
            with (
                patch("sys.argv", ["homelab", *args]),
                patch.object(manage, "system") as change,
                redirect_stdout(io.StringIO()) as out,
            ):
                main()
                self.assertTrue(out.getvalue().startswith("["))
                change.assert_not_called()

    def test_legacy_config(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "settings"
            f.write_text('ACL_UNITS="200:server,worker"\n')
            self.assertEqual(settings.legacy(f)["ACL_UNITS"]["200"], "server,worker")

    def test_config_validation_and_atomic_edit(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(settings, "BASE", Path(tmp)),
        ):
            original = Path(tmp) / "source"
            original.write_text('DATA_ROOT="/srv/data"')
            cfg = {
                "storage": {},
                "services": {},
                "recovery": {"uuids": [], "interval": 300, "cooldown": 1800},
            }
            settings.initialize(original, cfg)

            def editor(cmd, check):
                Path(cmd[-1]).write_text('{"uuids":[],"interval":600,"cooldown":3600}')

            with patch.object(subprocess, "run", side_effect=editor):
                settings.edit("recovery", True, True)
                self.assertEqual(settings.load(), cfg)
                settings.edit("recovery", False, True)
                self.assertEqual(settings.load()["recovery"]["interval"], 600)
            self.assertEqual(
                (Path(tmp) / "recovery.conf").stat().st_mode & 0o777, 0o600
            )

    def test_invalid_policy(self):
        cfg = {
            "storage": {},
            "services": {},
            "recovery": {"uuids": ["bad"], "interval": 300, "cooldown": 1800},
        }
        with self.assertRaises(ValueError):
            settings.validate(cfg)

    def test_storage_repair_text_preview(self):
        with (
            patch("sys.argv", ["homelab", "storage", "repair", "--dry-run"]),
            patch.object(settings, "load", return_value={}),
            patch.object(Path, "exists", return_value=True),
            patch.object(
                recovery, "execute", return_value=["Would reboot CT 200"]
            ) as execute,
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(main(), 0)
            execute.assert_called_once_with({}, False)
            self.assertEqual(out.getvalue().strip(), "Would reboot CT 200")

    def test_json_help(self):
        for cmd in [
            "doctor",
            "fix",
            "recovery",
            "storage",
            "acl",
            "service",
            "container",
            "mount",
        ]:
            subprocess.run(
                [str(settings.ROOT / "bin/homelab"), cmd, "--help"],
                capture_output=True,
                check=True,
            )


if __name__ == "__main__":
    unittest.main()
