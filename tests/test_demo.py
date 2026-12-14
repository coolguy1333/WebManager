"""The development demo (scripts/demo.py): it refuses to run on a real
server, never reaches outside this machine, and every page it lists opens."""

import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

spec = importlib.util.spec_from_file_location("webmanager_demo", ROOT / "scripts" / "demo.py")
demo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo)

# The demo refuses to start on a real WebManager by design. The server runs this
# suite before installing an update, so the tests that start it skip there.
REAL_SERVER = demo.production_signs({key: value for key, value in os.environ.items()
                                     if not key.startswith("WEBMANAGER_")})
SKIP_ON_REAL_SERVER = unittest.skipIf(
    REAL_SERVER, "the demo refuses to run on a real WebManager: " + "; ".join(REAL_SERVER))

# Run in its own process: the demo turns off outside connections and starting
# programs for the whole process, which must not leak into the other tests.
INSIDE = r"""
import json, socket, subprocess, sys, urllib.request
sys.path.insert(0, "scripts")
import demo

app, port, temporary = demo.start(0)
found = {"outside": [], "pages": []}
for what, attempt in (
    ("connect", lambda: socket.create_connection(("198.51.100.7", 80), timeout=2)),
    ("lookup", lambda: socket.getaddrinfo("example.com", 443)),
    ("urlopen", lambda: urllib.request.urlopen("http://198.51.100.7/", timeout=2)),
    ("proxy", lambda: urllib.request.urlopen("http://hooks.demo.invalid/", timeout=2)),
    ("docker", lambda: subprocess.run(["docker", "ps"], capture_output=True)),
    ("nginx", lambda: subprocess.run(["nginx", "-v"], capture_output=True)),
    ("git clone", lambda: subprocess.run(["git", "clone", "https://github.com/x/y.git"], capture_output=True)),
    ("shell", lambda: subprocess.run("echo hi", shell=True, capture_output=True)),
):
    try:
        attempt()
    except OSError:
        continue
    found["outside"].append(what)
client = app.test_client()
for person, pages in client.get("/demo/pages.json").get_json().items():
    client.get("/demo/sign-out")
    if person != "signed-out":
        client.get(f"/demo/sign-in/{person}")
    for name, path in pages.items():
        status = client.get(path.split("#")[0], follow_redirects=True).status_code
        client.get("/demo/failover/off")
        found["pages"].append([person, name, status])
found["proxies"] = urllib.request.getproxies()
found["sign_in_unknown"] = client.get("/demo/sign-in/nobody").status_code
found["google"] = client.get("/auth/google").status_code
found["outbox"] = len(client.get("/demo/outbox.json").get_json()["emails"])
temporary.cleanup()
print("RESULT " + json.dumps(found))
"""


class RefusesProductionTests(unittest.TestCase):
    def signs(self, env=None, existing=()):
        return demo.production_signs(env or {}, exists=lambda path: path in existing)

    def test_a_clean_machine_is_fine(self):
        self.assertEqual(self.signs({"PATH": "/usr/bin", "WEBMANAGER_DEBUG": "1"}), [])

    def test_each_sign_of_a_real_server_is_refused(self):
        for env, existing in (
            ({}, {"/etc/webmanager"}),
            ({}, {"/etc/webmanager/webmanager.env"}),
            ({}, {"/var/lib/webmanager"}),
            ({"WEBMANAGER_SETTINGS_FILE": "/srv/wm.env"}, {"/srv/wm.env"}),
            ({"WEBMANAGER_SESSION_COOKIE_SECURE": "1"}, ()),
            ({"WEBMANAGER_GOOGLE_CLIENT_ID": "real.apps.googleusercontent.com"}, ()),
            ({"WEBMANAGER_GOOGLE_CLIENT_SECRET": "real"}, ()),
            ({"CLOUDFLARE_API_TOKEN": "real"}, ()),
            ({"CF_API_KEY": "real"}, ()),
            ({"WEBMANAGER_GOOGLE_REDIRECT_URI": "https://webmgr.example/auth/google/callback"}, ()),
            ({"WEBMANAGER_SITE_PUBLIC_SCHEME": "https"}, ()),
            ({"WEBMANAGER_DATA_DIR": "/var/lib/webmanager"}, ()),
            ({"WEBMANAGER_REPLICA_OF": "http://198.51.100.20:8080"}, ()),
            ({"WEBMANAGER_PEER_TOKEN": "x" * 48}, ()),
        ):
            with self.subTest(env=env, existing=existing):
                self.assertTrue(self.signs(env, existing))

    def test_start_stops_before_doing_anything(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "demo.py"), "--port", "0"], capture_output=True, text=True,
            timeout=60, env={"PATH": "/usr/bin:/bin", "WEBMANAGER_SESSION_COOKIE_SECURE": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refuses to run here", result.stderr)
        self.assertNotIn("http://127.0.0.1", result.stdout)


@SKIP_ON_REAL_SERVER
class DemoRunsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import json
        import os
        import socket

        # A proxy on this machine must not become a way out: the demo is started with one set.
        cls.proxy = socket.socket()
        cls.proxy.bind(("127.0.0.1", 0))
        cls.proxy.listen(5)
        cls.addClassCleanup(cls.proxy.close)
        address = "http://127.0.0.1:%d" % cls.proxy.getsockname()[1]
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("WEBMANAGER_") and key.lower() != "no_proxy"}
        env.update({"HTTP_PROXY": address, "http_proxy": address, "HTTPS_PROXY": address, "https_proxy": address,
                    "ALL_PROXY": address})
        result = subprocess.run([sys.executable, "-c", INSIDE], capture_output=True, text=True, timeout=240,
                                cwd=ROOT, env=env)
        line = next((line for line in result.stdout.splitlines() if line.startswith("RESULT ")), None)
        if line is None:
            raise AssertionError(f"The demo didn't run:\n{result.stdout[-2000:]}\n{result.stderr[-4000:]}")
        cls.found = json.loads(line[len("RESULT "):])

    def test_nothing_reaches_outside_or_starts_a_program(self):
        self.assertEqual(self.found["outside"], [])

    def test_a_local_proxy_is_not_a_way_out(self):
        self.assertEqual(self.found["proxies"], {"no": "*"})
        self.proxy.settimeout(0.2)
        with self.assertRaises(TimeoutError):
            self.proxy.accept()

    def test_every_listed_page_opens(self):
        expected = {"error-404": 404, "error-403": 403, "error-500": 500, "error-401-signed-out": 401}
        self.assertGreater(len(self.found["pages"]), 60)
        for person, name, status in self.found["pages"]:
            with self.subTest(person=person, page=name):
                self.assertEqual(status, expected.get(name, 200))
        people = {person for person, _name, _status in self.found["pages"]}
        self.assertEqual(people, {"signed-out", "riley", "nora", "tariq", "avery"})

    def test_sign_in_links_are_only_for_the_made_up_people(self):
        self.assertEqual(self.found["sign_in_unknown"], 404)

    def test_google_sign_in_is_off_and_email_is_collected_not_sent(self):
        self.assertEqual(self.found["google"], 404)
        self.assertGreater(self.found["outbox"], 0)


@SKIP_ON_REAL_SERVER
class StoppedFromOutsideTests(unittest.TestCase):
    def test_a_stopped_demo_removes_its_data_and_the_new_person_starts_empty(self):
        import os
        import re
        import time
        import urllib.request

        env = {key: value for key, value in os.environ.items() if not key.startswith("WEBMANAGER_")}
        process = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "demo.py"), "--port", "0"],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env, cwd=ROOT)
        try:
            line = process.stdout.readline()
            url = re.search(r"(http://127\.0\.0\.1:\d+)/demo/", line).group(1)
            folder = Path(re.search(r"made-up data in (\S+);", line).group(1))
            self.assertTrue(folder.is_dir())
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                 urllib.request.HTTPCookieProcessor())
            for attempt in range(50):  # the address is printed just before it starts listening
                try:
                    opener.open(f"{url}/demo/sign-in/nora", timeout=20).read()
                    break
                except OSError:
                    if attempt == 49:
                        raise
                    time.sleep(0.2)
            page = opener.open(f"{url}/?view=sites", timeout=20).read().decode()
            self.assertIn("No sites yet", page)
        finally:
            process.terminate()  # what tests/ui_shots.py does
            process.wait(timeout=20)
            process.stdout.close()
        self.assertFalse(folder.exists(), "the demo left its data behind")


class NotInTheRealAppTests(unittest.TestCase):
    def test_the_app_itself_has_no_demo_routes(self):
        import tempfile

        from webmanager import create_app

        with tempfile.TemporaryDirectory() as folder:
            app = create_app({"TESTING": True, "SECRET_KEY": "test", "INSTANCE_PATH": folder,
                              "NGINX_BINARY": "definitely-not-installed-nginx",
                              "PROGRAM_UPDATE_STATUS_FILE": f"{folder}/status.json"})
            self.assertEqual([rule.rule for rule in app.url_map.iter_rules() if "demo" in rule.rule], [])
            self.assertEqual(app.test_client().get("/demo/sign-in/avery").status_code, 404)


if __name__ == "__main__":
    unittest.main()
