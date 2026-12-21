"""Exercise reliability features without touching host mounts, services or the network."""

import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from core import __main__ as cli
from core import audit, disks, host, incidents, maintenance, notify, recovery


class Reliability(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        for module, key, name in [
            (incidents, "DB", "events.sqlite3"),
            (maintenance, "FILE", "hold.json"),
            (notify, "FILE", "notify.conf"),
            (recovery, "STATE", "run"),
        ]:
            self.mock(module, key, new=self.temp / name)
        self.vols = {
            "/srv/store": {
                "uuid": "a",
                "root": "/",
                "state": "ok",
                "mount_id": "1",
                "device": "8:1",
            },
            "/srv/backups": {
                "uuid": "a",
                "root": "/backups",
                "state": "ok",
                "mount_id": "2",
                "device": "8:1",
            },
        }
        self.settings = {
            "storage": self.vols,
            "recovery": {"uuids": ["a"]},
            "services": {},
        }
        self.cfg = host.parse_config("hostname: demo\nmp0: /srv/store,mp=/data")
        self.tree = [
            {
                "type": "disk",
                "path": "/dev/sda",
                "maj:min": "8:0",
                "children": [
                    {"maj:min": "8:1", "uuid": "a", "label": "STORE"},
                    {"maj:min": "8:2"},
                ],
            }
        ]

    def mock(self, obj, key, **opts):
        p = patch.object(obj, key, **opts)
        self.addCleanup(p.stop)
        return p.start()

    def test_history_dispatch(self):
        self.mock(
            sys,
            "argv",
            new=["homelab", "disk", "history", "STORE", "--days", "2", "--json"],
        )
        self.mock(cli.settings, "load", return_value=self.settings)
        self.mock(Path, "exists", return_value=True)
        history = self.mock(disks, "history", return_value=[{"kind": "I/O error"}])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(), 0)
        self.assertEqual(json.loads(out.getvalue())[0]["kind"], "I/O error")
        history.assert_called_once_with(self.settings, "STORE", 2)

    def test_topology_and_label(self):
        self.mock(disks, "inventory", return_value=self.tree)
        self.assertEqual(disks.topology(self.tree)["8:1"], {"/dev/sda"})
        self.assertEqual(disks.resolve("STORE", self.settings), "a")
        with self.assertRaises(ValueError):
            disks.resolve("/dev/sda", self.settings)

    def test_smart(self):
        data = {"smart_status": {"passed": True}, "smartctl": {"exit_status": 64}}
        result = disks.smart_values(data)
        self.assertEqual(result["smart"], "pass")
        self.assertEqual(result["warnings"], ["historical device errors"])
        data["smart_status"]["passed"] = False
        data["nvme_smart_health_information_log"] = {"percentage_used": 97}
        result = disks.smart_values(data)
        self.assertIn("critical SMART status", result["warnings"])
        self.assertEqual(result["wear_pct"], 97)
        self.mock(host, "run", side_effect=FileNotFoundError)
        self.assertEqual(disks.smart("/dev/example")["smart"], "unknown")

    def test_kernel_identity(self):
        messages = [
            "usb 1-2: USB disconnect, device number 5",
            "I/O error, dev sdb1, sector 1",
            "EXT4-fs error (device sda2): test",
        ]
        self.mock(
            host,
            "run",
            return_value="\n".join(
                json.dumps(
                    {
                        "MESSAGE": m,
                        "__CURSOR": str(i),
                        "__REALTIME_TIMESTAMP": "1000000",
                    }
                )
                for i, m in enumerate(messages)
            ),
        )
        self.mock(
            disks, "health", return_value=[{"disk": "/dev/sda", "usb_port": "1-2"}]
        )
        rows = disks.history(self.settings, "a", 2)
        self.assertEqual([r["source"] for r in rows], ["1-2", "sda2"])
        self.assertNotIn("cursor", rows[0])

    def test_archive_types(self):
        for vol in [
            "s:backup/vzdump-qemu-200-1.vma",
            "s:backup/vzdump-lxc-200-2.tar.tmp",
            "s:backup/vm/200/x",
        ]:
            self.assertIsNone(audit.archive({"volid": vol, "ctime": 7}))
        self.assertEqual(
            audit.archive({"volid": "pbs:backup/ct/200/2025-01-01", "ctime": 7}),
            ("200", 7),
        )
        self.assertIsNone(
            audit.archive({"volid": "s:vzdump-lxc-200-1.tar", "ctime": 7, "size": 0})
        )

    def test_job_targeting(self):
        self.assertTrue(audit.targets({"vmid": "100,200"}, "200", "node"))
        self.assertFalse(audit.targets({"all": 1, "exclude": "100,200"}, "200", "node"))
        self.assertFalse(audit.targets({"node": "other", "all": 1}, "200", "node"))
        self.assertIsNone(audit.targets({"pool": "shared"}, "200", "node"))

    def audit_data(self, rows):
        self.mock(host, "run", return_value="inactive")
        self.mock(host, "ids", return_value=["200"])
        self.mock(host, "config", return_value=self.cfg)
        self.mock(host, "storage", return_value=self.vols)
        self.mock(
            host,
            "namespace",
            return_value={
                "/srv/backup2": host.Mount("8:2", "/", "ext4", set(), set(), "3", "0")
            },
        )
        self.mock(disks, "inventory", return_value=self.tree)
        self.mock(
            audit,
            "api",
            side_effect=[
                [{"id": "disabled", "all": 1, "enabled": 0}],
                [{"storage": "vault", "path": "/srv/backup2"}],
                [{"storage": "vault", "content": "backup", "active": 1}],
                rows,
            ],
        )
        return audit.audit(self.settings)

    def test_archive_age_same_device(self):
        report = self.audit_data(
            [
                {
                    "volid": "vault:backup/vzdump-lxc-200-2.tar.zst",
                    "ctime": int(time.time()) - 9 * 86400,
                }
            ]
        )
        entry = report["containers"][0]
        self.assertEqual(entry["archive"], "stale")
        self.assertEqual(entry["jobs"], [])
        self.assertEqual(entry["binds"][0]["same_disk_stores"], ["vault"])
        self.assertIn("/srv/backups", report["same_filesystem"])
        self.assertEqual(report["restore_test"], "unverified")

    def test_inaccessible_store_is_unknown(self):
        result = self.audit_data(RuntimeError("offline"))
        self.assertEqual(result["containers"][0]["archive"], "unknown")
        self.assertIsNone(result["stores"][0]["lxc_archives"])
        self.assertTrue(result["errors"])

    def test_transition_history(self):
        self.assertEqual(incidents.query(), [])
        self.assertFalse(incidents.DB.exists())
        changes = []
        with incidents.connect(True) as db:
            incidents.record(
                db,
                ["CT 200 stale /data"] * 2
                + ["Reboot CT 200", "Verified CT 200 mounts"],
                101,
                changes,
            )
            incidents.record(db, ["CT 200 healthy (1 mount)"], 102, changes)
        self.assertEqual(len(changes), 2)
        row = incidents.query("INC-0001")[0]
        self.assertEqual(row["state"], "resolved")
        self.assertEqual(len(row["timeline"]), 3)
        with incidents.connect(True) as db:
            incidents.record(db, ["CT 200 stale /data"], 103, changes)
        self.assertEqual(len(incidents.query()), 2)

    def test_mount_success_does_not_resolve_service_failure(self):
        with incidents.connect(True) as db:
            incidents.record(
                db,
                [
                    "Failed CT 200 service check after reboot",
                    "CT 200 healthy (1 mount)",
                ],
                101,
                [],
            )
        self.assertEqual(incidents.query()[0]["state"], "open")

    def test_sampling(self):
        now = int(time.time())
        row = {
            "state": "ok",
            "uuid": "a",
            "path": "/srv/store",
            "used_pct": 50,
            "free_bytes": 8 * 2**30,
        }
        with incidents.connect(True) as db:
            for i in range(3):
                incidents.samples(
                    db,
                    [dict(row, free_bytes=(10 - i) * 2**30)],
                    [],
                    now - 86400 + i * 43200,
                    [],
                )
        result = incidents.trends([row])[0]
        self.assertEqual(result["days_to_full"], 4)
        self.assertEqual(result["growth_gib_day"], 2)

    def test_alert_opt_in(self):
        send = self.mock(notify, "send")
        notify.deliver([("critical", "offline")])
        cfg = {
            "channel": "ntfy",
            "url": "https://example.invalid/private",
            "enabled": True,
            "quiet": "22-06",
        }
        self.assertFalse(notify.allowed(cfg, "warning", 23))
        self.assertFalse(notify.allowed(cfg, "warning", 4))
        self.assertTrue(notify.allowed(cfg, "critical", 2))
        self.assertTrue(notify.allowed(cfg, "warning", 6))
        self.assertNotIn("private", str(notify.save(cfg, False)))
        notify.test(cfg, False)
        send.assert_not_called()
        self.assertFalse(notify.FILE.exists())
        with self.assertRaises(ValueError):
            notify.validate(dict(cfg, enabled="no"))

    def test_alert_redaction(self):
        self.mock(
            notify.urllib.request,
            "build_opener",
            side_effect=ValueError("sensitive-token"),
        )
        with self.assertRaises(RuntimeError) as ex:
            notify.send(
                {"channel": "telegram", "token": "sensitive-token", "chat_id": "1"},
                "test",
            )
        self.assertNotIn("sensitive", str(ex.exception))

    def test_timed_pause_and_scoping(self):
        self.mock(host, "ids", return_value=["200", "201"])
        recover = self.mock(recovery, "recover_one")
        self.mock(recovery, "remount", return_value={})
        clock = self.mock(maintenance.time, "time", return_value=100)
        maintenance.manage(self.settings, "start", "200", False, "1m")
        self.assertFalse(maintenance.FILE.exists())
        maintenance.manage(self.settings, "start", "200", True, "1m")
        recovery.execute(self.settings, True)
        self.assertEqual([c.args[0] for c in recover.call_args_list], ["201"])
        clock.return_value = 160
        self.assertFalse(maintenance.active())

    def test_volume_hold_prevents_remount(self):
        self.mock(host, "ids", return_value=["200"])
        self.mock(host, "config", return_value=self.cfg)
        mount = self.mock(recovery, "remount", return_value={})
        recover = self.mock(recovery, "recover_one")
        maintenance.manage(self.settings, "start", "a", True)
        recovery.execute(self.settings, True)
        self.assertEqual(mount.call_args.args[-1], set())
        recover.assert_not_called()

    def detach_setup(self, busy):
        self.mock(host, "ids", return_value=["200", "201"])
        self.mock(host, "config", return_value=self.cfg)
        self.mock(host, "storage", return_value=self.vols)
        self.mock(host, "namespace", return_value={})
        self.mock(host, "inspect_mounts", return_value={"/data": {"state": "ok"}})
        self.mock(maintenance, "check_sources", return_value=self.vols)
        self.mock(maintenance, "verify_targets", return_value=("/srv/store", self.vols))
        self.mock(maintenance, "busy", return_value=busy)
        self.mock(recovery, "remount")
        running = {"200"}
        self.mock(
            host,
            "runtime",
            side_effect=lambda ct: (
                ("running", "77") if ct in running else ("stopped", None)
            ),
        )

        def run(*args, **kw):
            if args[:2] == ("pct", "shutdown"):
                running.remove(args[2])
            if args[:2] == ("pct", "start"):
                running.add(args[2])

        return self.mock(host, "run", side_effect=run)

    def test_detach_resume(self):
        calls = self.detach_setup(False)
        maintenance.manage(self.settings, "start", "a", True, detach=True)
        self.assertEqual(maintenance.active()["stopped"], ["200"])
        self.assertEqual(
            [c.args[2] for c in calls.call_args_list if c.args[0] == "umount"],
            ["/srv/backups", "/srv/store"],
        )
        maintenance.manage(self.settings, "end", "a", True)
        self.assertFalse(maintenance.active())
        self.assertEqual(
            [c.args[1:3] for c in calls.call_args_list if c.args[0] == "pct"],
            [("shutdown", "200"), ("start", "200")],
        )

    def test_busy_keeps_hold(self):
        calls = self.detach_setup(True)
        with self.assertRaisesRegex(RuntimeError, "busy"):
            maintenance.manage(self.settings, "start", "a", True, detach=True)
        self.assertEqual(maintenance.active()["stopped"], ["200"])
        self.assertFalse(any(c.args[0] == "umount" for c in calls.call_args_list))
        maintenance.manage(self.settings, "end", "a", True)
        self.assertFalse(maintenance.active())
