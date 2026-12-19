"""Managed Nginx configs stay WebManager's own, whoever ran last.

A one-off script that built the app as root on a real server restarted every
app from that root process: their configs were removed and written again as
root (owner root, mode 644), the service (user webmanager) couldn't rewrite
them, and every later change failed with "Permission denied" while apps went
503. These tests cover the three layers of the fix: the writer replaces files
instead of rewriting them in place, root hands what it writes to the data
folder's owner, and only the server itself runs the background work.
"""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from webmanager import create_app, managed_files
from webmanager.mesh import MeshHub
from webmanager.services import RuntimeManager

from tests import test_services

ROOT = Path(__file__).resolve().parent.parent


class WriteManagedFileTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def test_writes_the_text_with_mode_640_and_leaves_no_temporary_file(self):
        target = self.root / "10-site.conf"
        managed_files.write_managed_file(target, "server {}\n")

        self.assertEqual(target.read_text(encoding="utf-8"), "server {}\n")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertEqual([path.name for path in self.root.iterdir()], ["10-site.conf"])

    def test_replaces_a_file_this_user_cannot_open_for_writing(self):
        # What a root-owned 644 file is to the webmanager user: readable, not writable.
        target = self.root / "35-cards.conf"
        target.write_text("old\n", encoding="utf-8")
        target.chmod(0o444)

        managed_files.write_managed_file(target, "new\n")

        self.assertEqual(target.read_text(encoding="utf-8"), "new\n")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertEqual(target.stat().st_uid, os.geteuid())

    def test_a_failed_write_keeps_the_old_file_and_cleans_up(self):
        target = self.root / "10-site.conf"
        target.write_text("old\n", encoding="utf-8")
        with patch("webmanager.managed_files.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                managed_files.write_managed_file(target, "new\n")

        self.assertEqual(target.read_text(encoding="utf-8"), "old\n")
        self.assertEqual([path.name for path in self.root.iterdir()], ["10-site.conf"])

    def test_as_root_the_file_goes_to_the_folders_owner(self):
        target = self.root / "46-qr.conf"
        handed = []
        with patch.object(managed_files, "running_as_root", return_value=True), \
                patch.object(managed_files, "data_owner", return_value=(1234, 1235)), \
                patch("webmanager.managed_files.os.fchown",
                      side_effect=lambda fd, uid, gid: handed.append((uid, gid))):
            managed_files.write_managed_file(target, "server {}\n")

        self.assertEqual(handed, [(1234, 1235)])
        self.assertEqual(target.read_text(encoding="utf-8"), "server {}\n")

    def test_not_root_nothing_is_handed_over(self):
        with patch.object(managed_files, "running_as_root", return_value=False), \
                patch("webmanager.managed_files.os.fchown") as fchown:
            managed_files.write_managed_file(self.root / "a.conf", "x")
        fchown.assert_not_called()

    def test_folders_created_as_root_go_to_the_owner_of_the_existing_parent(self):
        chowned = []
        with patch.object(managed_files, "running_as_root", return_value=True), \
                patch.object(managed_files, "data_owner", return_value=(1234, 1235)), \
                patch("webmanager.managed_files.os.chown",
                      side_effect=lambda path, uid, gid: chowned.append((Path(path), uid, gid))):
            managed_files.ensure_directory(self.root / "nginx" / "conf.d")

        self.assertTrue((self.root / "nginx" / "conf.d").is_dir())
        self.assertEqual(
            chowned,
            [(self.root / "nginx", 1234, 1235), (self.root / "nginx" / "conf.d", 1234, 1235)],
        )

    def test_only_old_leftover_temporary_files_are_removed(self):
        old = self.root / ".10-site.conf.abc.tmp"
        fresh = self.root / ".11-site.conf.def.tmp"
        old.write_text("", encoding="utf-8")
        fresh.write_text("", encoding="utf-8")
        os.utime(old, (0, 0))

        managed_files.remove_stale_temporary_files(self.root)

        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists(), "a write in progress elsewhere keeps its file")


class DropToDataOwnerTests(unittest.TestCase):
    def test_nothing_changes_when_not_root(self):
        with patch.object(managed_files, "running_as_root", return_value=False), \
                patch("webmanager.managed_files.os.setuid") as setuid:
            self.assertIsNone(managed_files.drop_to_data_owner("/"))
        setuid.assert_not_called()

    def test_nothing_changes_when_root_owns_the_data(self):
        with patch.object(managed_files, "running_as_root", return_value=True), \
                patch.object(managed_files, "data_owner", return_value=(0, 0)), \
                patch("webmanager.managed_files.os.setuid") as setuid:
            self.assertIsNone(managed_files.drop_to_data_owner("/"))
        setuid.assert_not_called()

    def test_root_becomes_the_data_owner_groups_first(self):
        import pwd

        calls = []
        entry = pwd.struct_passwd(("webmanager", "x", 1234, 1235, "", "/var/lib/webmanager", "/bin/false"))
        with patch.object(managed_files, "running_as_root", return_value=True), \
                patch.object(managed_files, "data_owner", return_value=(1234, 1235)), \
                patch("pwd.getpwuid", return_value=entry), \
                patch("webmanager.managed_files.os.initgroups",
                      side_effect=lambda name, gid: calls.append(("initgroups", name, gid))), \
                patch("webmanager.managed_files.os.setgid",
                      side_effect=lambda gid: calls.append(("setgid", gid))), \
                patch("webmanager.managed_files.os.setuid",
                      side_effect=lambda uid: calls.append(("setuid", uid))), \
                patch.dict(os.environ, {}, clear=False):
            name = managed_files.drop_to_data_owner("/var/lib/webmanager")
            home = os.environ.get("HOME")

        self.assertEqual(name, "webmanager")
        self.assertEqual(
            calls, [("initgroups", "webmanager", 1235), ("setgid", 1235), ("setuid", 1234)]
        )
        self.assertEqual(home, "/var/lib/webmanager")


class NginxWriterOwnershipTests(unittest.TestCase):
    """The real writer on a server where a root process left a config behind."""

    _borrowed = test_services.RestoreSitesTests
    setUp_base = _borrowed.setUp_base
    setUp = _borrowed.setUp
    tearDown = _borrowed.tearDown
    add_user = _borrowed.add_user
    add_repository = _borrowed.add_repository
    add_site = _borrowed.add_site
    make_sites = _borrowed.make_sites
    _extra_site = _borrowed._extra_site
    _rename = _borrowed._rename

    def test_writer_replaces_a_config_root_left_behind(self):
        ids = self.make_sites(2)
        runtime = self.app.extensions["runtime_manager"]
        with self.app.app_context():
            runtime.sync_nginx_configs()
        conf_d = self.nginx_root / "conf.d"
        stuck = next(conf_d.glob(f"{ids[0]}-*.conf"))
        expected = stuck.read_text(encoding="utf-8")
        stuck.write_text("# written by root\n", encoding="utf-8")
        stuck.chmod(0o444)  # what root:root 644 is to the webmanager user

        with self.app.app_context():
            runtime.sync_nginx_configs()

        self.assertEqual(stuck.read_text(encoding="utf-8"), expected)
        for path in [*conf_d.iterdir(), self.nginx_root / "nginx.conf"]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640, path.name)
        self.assertEqual(sorted(p.name for p in conf_d.iterdir() if p.name.startswith(".")), [])

    @property
    def nginx_root(self):
        return Path(self.app.config["NGINX_ROOT"])


class BackgroundWorkTests(unittest.TestCase):
    """Starting sites and the other background work belong to the server
    (run.py), never to a script or a command that merely builds the app."""

    def make_app(self, **settings):
        root = Path(self.folder.name)
        return create_app(
            {
                "SECRET_KEY": "test-secret",
                "INSTANCE_PATH": str(root / "data"),
                "DATABASE": str(root / "test.sqlite3"),
                "REPOSITORY_ROOT": str(root / "repositories"),
                "NGINX_ROOT": str(root / "nginx"),
                "LOG_ROOT": str(root / "logs"),
                "NGINX_BINARY": "definitely-not-installed-nginx",
                "GOOGLE_CLIENT_ID": "test-client.apps.googleusercontent.com",
                "GOOGLE_CLIENT_SECRET": "test-client-secret",
                "GOOGLE_REDIRECT_URI": "https://webmanager.example/auth/google/callback",
                "MESH_PEERS": "",
                "REPLICA_OF": "",
                "PROGRAM_UPDATE_STATUS_FILE": str(root / "update-status.json"),
                "PROGRAM_UPDATE_REQUEST_FILE": str(root / "requests" / "install.commit"),
                "PROGRAM_UPDATE_CHECK_REQUEST_FILE": str(root / "requests" / "check"),
                **settings,
            }
        )

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        # If the gate ever fails, nothing real starts.
        self.restore = patch.object(RuntimeManager, "restore_sites").start()
        patch.object(RuntimeManager, "restore_gateway").start()
        patch.object(MeshHub, "start").start()
        self.addCleanup(patch.stopall)

    def test_a_script_that_builds_the_app_starts_nothing(self):
        self.make_app()
        self.restore.assert_not_called()

    def test_as_root_with_data_owned_by_another_user_it_starts_nothing(self):
        with patch.object(managed_files, "owned_by_someone_else", return_value=True), \
                self.assertLogs("webmanager", level="WARNING") as logs:
            self.make_app(BACKGROUND_TASKS=True)
        self.restore.assert_not_called()
        self.assertTrue(any("runs as root" in line for line in logs.output), logs.output)

    def test_run_py_asks_for_the_background_work_and_drops_root_first(self):
        script = (ROOT / "run.py").read_text(encoding="utf-8")
        self.assertIn('create_app({"BACKGROUND_TASKS": True})', script)
        self.assertLess(script.index("drop_to_data_owner("), script.index('sys.argv[1] == "restore"'))

    def test_install_hands_root_owned_nginx_files_back(self):
        script = (ROOT / "deploy" / "debian" / "install.sh").read_text(encoding="utf-8")
        self.assertIn('find "$DATA_DIR/nginx" -xdev', script)
        self.assertIn("-exec chown -h webmanager:webmanager {} +", script)


if __name__ == "__main__":
    unittest.main()
