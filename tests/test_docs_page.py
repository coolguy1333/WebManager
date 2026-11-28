"""The Docs page: task-first topics, and every link into it lands on one."""

import re
import unittest
from pathlib import Path

from tests import test_app as base

ROOT = Path(__file__).resolve().parent.parent


class DocsPageTests(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user

    def setUp(self):
        self.setUp_base()
        self.app.config["APPS_ENABLED"] = True
        self.login_user(self.add_user("alice", "alice@example.com"))
        self.page = self.client.get("/docs").get_data(as_text=True)

    def test_it_starts_with_how_to_put_something_online(self):
        first = re.search(r'data-doc-topic[^>]*>', self.page).group(0)
        self.assertIn("open", first)
        self.assertLess(self.page.index('id="deploy"'), self.page.index('id="apps"'))
        self.assertIn("Quick start: put a website or app online", self.page)
        self.assertIn('href="/new"', self.page)
        self.assertIn("data-doc-search", self.page)

    def test_members_get_no_setup_or_admin_topics(self):
        for text in ("sudo ", "webmanager.env", "Running the server", "People &amp; access", "System →"):
            self.assertNotIn(text, self.page)

    def test_super_admins_also_get_running_the_server(self):
        self.login_user(self.add_user("root", "root@example.com", is_admin=True))
        page = self.client.get("/docs").get_data(as_text=True)
        self.assertIn("Running the server", page)
        self.assertIn("People, plans and sign-in", page)
        self.assertNotIn("sudo ", page)

    def test_every_link_into_the_docs_lands_on_a_topic(self):
        ids = set(re.findall(r'id="([a-z-]+)"', self.page))
        self.login_user(self.add_user("root", "root@example.com", is_admin=True))
        admin_ids = set(re.findall(r'id="([a-z-]+)"', self.client.get("/docs").get_data(as_text=True)))
        sources = [*ROOT.joinpath("webmanager", "templates").rglob("*.html"), *ROOT.joinpath("webmanager").glob("*.py")]
        anchors = set()
        for path in sources:
            text = path.read_text(encoding="utf-8")
            anchors.update(re.findall(r"deployments\.docs'\) \}\}#([a-z-]+)", text))
            anchors.update(re.findall(r'deployments\.docs"\) \+ "#([a-z-]+)', text))
        own = set(re.findall(r'href="#([a-z-]+)"', ROOT.joinpath("webmanager", "templates", "docs.html").read_text()))
        self.assertTrue({"deploy", "apps"} <= anchors)
        # Other pages link to topics everyone sees; the contents may also
        # link to the super admins' topics, which only they get.
        for anchor in anchors:
            with self.subTest(anchor=anchor):
                self.assertIn(anchor, ids)
        for anchor in own:
            with self.subTest(anchor=anchor):
                self.assertIn(anchor, admin_ids)
        self.assertNotIn('href="#people"', self.page)


class GuideTests(unittest.TestCase):
    """The guide covers what was asked, from the code, with working examples."""

    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user

    def setUp(self):
        self.setUp_base()
        self.app.config["APPS_ENABLED"] = True
        self.login_user(self.add_user("alice", "alice@example.com"))
        self.page = self.client.get("/docs").get_data(as_text=True)

    def test_contents_and_topics(self):
        self.assertIn('aria-label="Contents"', self.page)
        for anchor in ("deploy", "static-folders", "static-serving", "apps", "manifest", "app-env", "app-data",
                       "app-running", "app-logs", "app-limits", "updates", "deploy-hooks", "sites", "own-domains",
                       "limits", "troubleshooting", "example-static", "example-node", "example-python"):
            with self.subTest(anchor=anchor):
                self.assertIn(f'id="{anchor}"', self.page)
                self.assertIn(f'href="#{anchor}"', self.page)

    def test_facts_match_the_code(self):
        from webmanager import apps, deployments, git_service

        for name in sorted(apps.RESERVED_VARIABLES):
            self.assertIn(f"<code>{name}</code>", self.page)
        for folder in sorted(deployments.BUILD_FOLDERS):
            self.assertIn(f"<code>{folder}</code>", self.page)
        for folder in sorted(git_service.IGNORED_FOLDERS):
            self.assertIn(f"<code>{folder}</code>", self.page)
        self.assertIn(f"from {apps.MIN_MEMORY_MB} to {apps.MAX_MEMORY_MB}", self.page)
        self.assertIn(f"<code>{apps.CONTAINER_PORT}</code>", self.page)
        self.assertIn(f"<td>{apps.DEFAULT_PIDS_LIMIT}</td>", self.page)
        self.assertIn(f"for up to {self.app.config['APP_START_TIMEOUT']} seconds", self.page)

    def test_examples_are_shown_exactly_and_pass_the_checks(self):
        from markupsafe import escape

        from webmanager import apps, git_service
        from webmanager.deployments import EXAMPLES_ROOT, EXAMPLE_ORDER

        for project, files in EXAMPLE_ORDER.items():
            for relative in files:
                with self.subTest(file=f"{project}/{relative}"):
                    text = (EXAMPLES_ROOT / project / relative).read_text(encoding="utf-8")
                    self.assertIn(str(escape(text)), self.page)
        for project in ("node", "python"):
            manifest = apps.load_manifest(EXAMPLES_ROOT / project)
            self.assertEqual(manifest["health"], "/health")
            dockerfile = (EXAMPLES_ROOT / project / "Dockerfile").read_text(encoding="utf-8")
            self.assertIn("chown", dockerfile)
            self.assertIn("USER ", dockerfile)
        self.assertEqual([found["folder"] for found in apps.find_app_folders(EXAMPLES_ROOT)], ["node", "python"])
        self.assertEqual([found["folder"] for found in git_service.find_index_folders(EXAMPLES_ROOT / "static")],
                         [".", "about"])

    def test_example_apps_answer_their_health_check(self):
        import os
        import shutil
        import socket
        import subprocess
        import tempfile
        import time
        import urllib.request

        from webmanager.deployments import EXAMPLES_ROOT

        commands = {"python": ["python3", "app.py"]}
        if shutil.which("node"):
            commands["node"] = ["node", "server.js"]
        for project, command in commands.items():
            with self.subTest(project=project), tempfile.TemporaryDirectory() as data:
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", 0))
                    port = probe.getsockname()[1]
                process = subprocess.Popen(command, cwd=EXAMPLES_ROOT / project, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL,
                                           env={**os.environ, "PORT": str(port), "DATA_DIR": data})
                try:
                    for _ in range(50):
                        try:
                            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as answer:
                                self.assertEqual(answer.status, 200)
                                break
                        except OSError:
                            time.sleep(0.1)
                    else:
                        self.fail(f"{project} never answered /health")
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as answer:
                        self.assertEqual(answer.status, 200)
                    self.assertTrue(os.listdir(data) or project == "python")
                finally:
                    process.terminate()
                    process.wait(timeout=5)

    def test_admin_sections_only_for_super_admins(self):
        for text in ("Running the server", "Shared and own domains", "The System page and replicas"):
            self.assertNotIn(text, self.page)
        self.login_user(self.add_user("root", "root@example.com", is_admin=True))
        page = self.client.get("/docs").get_data(as_text=True)
        for text in ("Running the server", "Shared and own domains", "The System page and replicas"):
            self.assertIn(text, page)


if __name__ == "__main__":
    unittest.main()


class DocsFollowThePlanTests(unittest.TestCase):
    """The docs show each reader the limits they really have."""

    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user

    def setUp(self):
        self.setUp_base()
        self.app.config["APPS_ENABLED"] = True

    def limits_for(self, name, plan=None, admin=False, **overrides):
        from webmanager.db import get_db

        user_id = self.add_user(name, f"{name}@example.com", is_admin=admin)
        with self.app.app_context():
            database = get_db()
            if plan:
                database.execute("UPDATE users SET plan_id = (SELECT id FROM plans WHERE name = ?) WHERE id = ?",
                                 (plan, user_id))
            for column, value in overrides.items():
                database.execute(f"UPDATE users SET {column} = ? WHERE id = ?", (value, user_id))
            database.commit()
        self.login_user(user_id)
        page = self.client.get("/docs").get_data(as_text=True)
        table = page[page.index('id="limits"'):page.index('id="static-folders"')]
        rows = {name: re.sub("<[^>]+>", "", value) for name, value in re.findall(r"<tr><td>([^<]+)</td><td>(.*?)</td>", table)}
        return page, table, rows

    def test_starter(self):
        _page, table, rows = self.limits_for("starter", "Starter")
        self.assertIn("Your Starter plan sets these", table)
        self.assertEqual(rows["Sites (websites and apps together)"], "1")
        self.assertEqual(rows["Apps"], "not included")
        self.assertEqual(rows["Git sources"], "1")
        self.assertEqual(rows["Your own domains"], "not included")
        self.assertNotIn("Memory per app", rows)

    def test_advanced(self):
        from webmanager import app_limits

        _page, table, rows = self.limits_for("advanced", "Advanced")
        caps = app_limits.caps(self.app.config, False, {"memory_mb": self.app.config["APP_MAX_MEMORY_MB"],
                                                        "cpus": self.app.config["APP_MAX_CPUS"]})
        self.assertEqual((rows["Sites (websites and apps together)"], rows["Apps"], rows["Git sources"]),
                         ("20", "5", "10"))
        self.assertEqual(rows["Memory per app"], f"up to {caps['memory_mb']} MB")
        self.assertEqual(rows["Your own domains"], "3")

    def test_custom_limits_win_and_say_so(self):
        from webmanager.db import get_db

        with self.app.app_context():
            get_db().execute("UPDATE plans SET can_host_apps = 1 WHERE name = 'Basic'")
            get_db().commit()
        page, table, rows = self.limits_for("custom", max_sites=7, max_apps=2, app_max_memory_mb=128,
                                            app_max_cpus=0.25, can_add_domains=1, max_domains=2)
        self.assertIn("An administrator set some of these for you", table)
        self.assertEqual((rows["Sites (websites and apps together)"], rows["Apps"]), ("7", "2"))
        self.assertEqual((rows["Memory per app"], rows["CPUs per app"]), ("up to 128 MB", "up to 0.25"))
        self.assertEqual(rows["Your own domains"], "2")
        # The default an app gets can't be above its cap.
        self.assertIn("else 128 MB", page)
        self.assertIn("<td>0.25 CPU;", page)
        self.assertIn("Default 128.", page)

    def test_super_admin(self):
        _page, table, rows = self.limits_for("root", admin=True)
        self.assertIn("none of these limits apply to you", table)
        self.assertIn("<th>Yours</th>", table)
        self.assertEqual(rows["Sites (websites and apps together)"], "unlimited")
