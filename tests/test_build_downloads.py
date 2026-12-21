"""An app's Dockerfile may not make the container runtime download from this
server or a private network address while building (apps.check_build_downloads)."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from webmanager import apps

PUBLIC = [(2, 1, 6, "", ("93.184.216.34", 0))]
PRIVATE = [(2, 1, 6, "", ("192.168.1.20", 0))]


class BuildDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.context = Path(self.tmp.name) / "app"
        self.context.mkdir()

    def check(self, dockerfile, resolves_to=PUBLIC):
        (self.context / "Dockerfile").write_text(dockerfile, encoding="utf-8")
        with patch.object(apps.socket, "getaddrinfo", return_value=resolves_to):
            apps.check_build_downloads(self.context)

    def test_ordinary_dockerfiles_pass(self):
        self.check("FROM python:3.13-slim\nCOPY . /app\nADD requirements.txt /app/\nRUN pip install -r req.txt\n")
        self.check("FROM alpine\nADD https://example.com/tool.tar.gz /opt/\n")
        self.check("FROM alpine\n# ADD http://127.0.0.1:5000/ /x\nRUN echo ADD http://127.0.0.1/ /x\n")

    def test_downloads_from_this_server_or_the_lan_are_refused(self):
        for line in (
            "ADD http://127.0.0.1:5000/healthz /x",
            "ADD http://localhost:5000/ /x",
            "add http://192.168.1.1/admin /x",
            "ADD --chown=1:1 http://10.0.0.5/secret /x",
            "ADD http://169.254.169.254/latest/meta-data/ /x",
            "ADD http://[::1]:5000/ /x",
            'ADD ["http://172.17.0.1:5000/", "/x"]',
            "ADD files.txt \\\n    http://192.168.10.20:8080/replication/db-snapshot /x",
            "ADD git@192.168.1.9:me/private.git /src",
        ):
            with self.subTest(line=line), self.assertRaises(apps.AppError) as caught:
                self.check(f"FROM alpine\n{line}\n")
            self.assertIn("private network address", str(caught.exception))

    def test_a_name_that_points_at_the_lan_is_refused(self):
        with self.assertRaises(apps.AppError):
            self.check("FROM alpine\nADD https://files.example.com/x.tar /x\n", resolves_to=PRIVATE)

    def test_the_build_is_not_started(self):
        (self.context / "Dockerfile").write_text("FROM alpine\nADD http://127.0.0.1:5000/ /x\n", encoding="utf-8")
        runtime = apps.ContainerRuntime("docker", Path(self.tmp.name))
        with patch.object(runtime, "_run", return_value=Mock(returncode=0, stdout="", stderr="")) as run:
            with self.assertRaises(apps.AppError):
                runtime.build(7, self.context, "abc")
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
