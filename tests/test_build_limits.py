"""App images are built inside a builder that has memory and CPU limits
(apps.ContainerRuntime.limited_builder), with the plain build as the fallback."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from webmanager import apps, cleanup, settings_editor


def result(code=0, out="", err=""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


class FakeDocker:
    """Answers the docker commands a build runs; .calls is what was run."""

    def __init__(self, builder_exists=False, create=0, bootstrap=0, build=(0, "#1 [internal] load\n#5 DONE\n"),
                 listing=""):
        self.calls = []
        self.builder_exists = builder_exists
        self.create, self.bootstrap, self.build, self.listing = create, bootstrap, build, listing

    def __call__(self, command, **kwargs):
        arguments = command[1:]
        self.calls.append(arguments)
        self.env = kwargs.get("env")
        if arguments[:2] == ["buildx", "inspect"]:
            if "--bootstrap" in arguments:
                return result(self.bootstrap, err="could not start" if self.bootstrap else "")
            return result(0 if self.builder_exists else 1)
        if arguments[:2] == ["buildx", "ls"]:
            return result(0, out=self.listing)
        if arguments[:2] == ["buildx", "create"]:
            return result(self.create, err="no buildx" if self.create else "")
        if arguments[:2] == ["buildx", "build"]:
            return result(self.build[0], err=self.build[1])
        return result(0, out="#1 [internal] load\n")

    def ran(self, *start):
        return [call for call in self.calls if call[:len(start)] == list(start)]


class LimitedBuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.context = Path(self.tmp.name) / "context"
        self.context.mkdir()
        (self.context / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        apps._builder_failed_at.clear()
        self.addCleanup(apps._builder_failed_at.clear)

    def runtime(self, limits=(1024, 1.5), binary="docker"):
        return apps.ContainerRuntime(binary, Path(self.tmp.name) / "work", build_limits=limits)

    def build(self, docker, **kwargs):
        with patch.object(apps.subprocess, "run", docker):
            return self.runtime(**kwargs).build(7, self.context, "abc")

    def test_builds_in_a_builder_with_the_limits(self):
        docker = FakeDocker()
        self.assertEqual(self.build(docker), "webmanager-app-7:abc")
        create = docker.ran("buildx", "create")[0]
        self.assertIn("webmanager-build-1024m-150c", create)
        for option in ("memory=1024m", "memory-swap=1024m", "cpu-quota=150000", "cpu-period=100000"):
            self.assertIn(option, create)
        self.assertIn("docker-container", create)
        build = docker.ran("buildx", "build")[0]
        self.assertEqual(build[build.index("--builder") + 1], "webmanager-build-1024m-150c")
        self.assertIn("--load", build)
        self.assertIn("webmanager.app=7", build)
        self.assertEqual(docker.ran("build"), [])
        # The builder list is kept in WebManager's own folder.
        self.assertEqual(docker.env["BUILDX_CONFIG"], str(Path(self.tmp.name) / "work" / "buildx"))

    def test_an_existing_builder_is_used_again(self):
        docker = FakeDocker(builder_exists=True)
        self.build(docker)
        self.assertEqual(docker.ran("buildx", "create"), [])
        self.assertEqual(len(docker.ran("buildx", "build")), 1)

    def test_builders_for_old_limits_are_removed(self):
        listing = ("NAME/NODE DRIVER/ENDPOINT STATUS\n"
                   "webmanager-build-512m-100c docker-container\n"
                   "  webmanager-build-512m-100c0 unix:///var/run/docker.sock running\n"
                   "default * docker\n  default default running\n")
        docker = FakeDocker(listing=listing)
        self.build(docker)
        self.assertEqual(docker.ran("buildx", "rm"), [["buildx", "rm", "-f", "webmanager-build-512m-100c"]])

    def test_no_limits_or_podman_builds_the_plain_way(self):
        for kwargs in ({"limits": (0, 0.0)}, {"binary": "podman"}):
            docker = FakeDocker()
            self.build(docker, **kwargs)
            self.assertEqual(docker.ran("buildx"), [])
            self.assertEqual(len(docker.ran("build")), 1)

    def test_a_builder_that_cannot_start_falls_back_and_is_left_alone_for_a_while(self):
        for trouble in ({"create": 1}, {"bootstrap": 1}):
            apps._builder_failed_at.clear()
            docker = FakeDocker(**trouble)
            self.assertEqual(self.build(docker), "webmanager-app-7:abc")
            self.assertEqual(docker.ran("buildx", "build"), [])
            self.assertEqual(len(docker.ran("build")), 1)
            again = FakeDocker()
            self.build(again)
            self.assertEqual(again.ran("buildx"), [], "tried again right away")
            with patch.object(apps.time, "monotonic", return_value=apps.time.monotonic() + 3601):
                later = FakeDocker()
                self.build(later)
            self.assertEqual(len(later.ran("buildx", "build")), 1)

    def test_a_build_the_builder_never_started_is_retried_the_plain_way(self):
        docker = FakeDocker(build=(1, "ERROR: failed to solve: connection refused"))
        self.assertEqual(self.build(docker), "webmanager-app-7:abc")
        self.assertEqual(len(docker.ran("build")), 1)

    def test_an_app_whose_own_build_fails_is_not_retried(self):
        output = "#1 [internal] load build definition\n#6 [3/3] RUN make\n#6 ERROR: exit code: 2\n"
        docker = FakeDocker(build=(1, output))
        with self.assertRaises(apps.AppError):
            self.build(docker)
        self.assertEqual(docker.ran("build"), [])

    def test_running_out_of_memory_is_explained(self):
        output = "#1 [internal] load build definition\n#6 [3/3] RUN npm ci\n#6 ERROR: exit code: 137\n"
        with self.assertRaises(apps.AppError) as caught:
            self.build(FakeDocker(build=(1, output)))
        self.assertIn("WEBMANAGER_APP_BUILD_MEMORY_MB", str(caught.exception))
        self.assertIn("1024 MB", str(caught.exception))

    def test_cleanup_prunes_the_builder_and_keeps_its_container(self):
        docker = FakeDocker(builder_exists=True)
        ran = []

        def plain(binary, arguments, timeout=600):
            ran.append(arguments)
            return "buildx_buildkit_webmanager-build-1024m-150c0\nold-thing\n" if arguments[0] == "ps" else ""

        with patch.object(apps.subprocess, "run", docker), patch.object(cleanup, "_docker", plain):
            cleanup.clean_containers("docker", runtime=self.runtime())
        prune = docker.ran("buildx", "prune")[0]
        self.assertIn("webmanager-build-1024m-150c", prune)
        self.assertIn("until=24h", prune)
        self.assertIn(["rm", "old-thing"], ran)


class DefaultLimitTests(unittest.TestCase):
    def limits(self, memory_mb, cores, *given):
        pages = memory_mb * 1024 * 1024 // 4096
        with patch.object(apps.os, "sysconf", lambda name: 4096 if name == "SC_PAGE_SIZE" else pages), \
                patch.object(apps.os, "cpu_count", return_value=cores):
            return apps.default_build_limits(*given)

    def test_automatic(self):
        self.assertEqual(self.limits(2048, 2), (1228, 1.5))
        self.assertEqual(self.limits(16384, 8), (9830, 7.5))
        self.assertEqual(self.limits(1024, 1), (1024, 0.0))
        self.assertEqual(self.limits(512, 1), (512, 0.0))  # never more than the machine has

    def test_set_by_hand(self):
        self.assertEqual(self.limits(2048, 2, 1500, 1.0), (1500, 1.0))
        self.assertEqual(self.limits(2048, 2, 0, 0.0), (0, 0.0))
        self.assertEqual(self.limits(2048, 2, 8192, 16.0), (2048, 2.0))

    def test_the_settings_may_be_left_empty(self):
        self.assertEqual(settings_editor.normalize("WEBMANAGER_APP_BUILD_MEMORY_MB", ""), "")
        self.assertEqual(settings_editor.normalize("WEBMANAGER_APP_BUILD_MEMORY_MB", "0"), "0")
        self.assertEqual(settings_editor.normalize("WEBMANAGER_APP_BUILD_CPUS", "1.5"), "1.5")
        with self.assertRaises(ValueError):
            settings_editor.normalize("WEBMANAGER_APP_BUILD_MEMORY_MB", "-1")
        with self.assertRaises(ValueError):
            settings_editor.normalize("WEBMANAGER_APP_START_TIMEOUT", "")
        values = settings_editor.current_values({"APP_BUILD_MEMORY_MB": None, "APP_BUILD_CPUS": 1.5})
        self.assertEqual(values["WEBMANAGER_APP_BUILD_MEMORY_MB"], "")
        self.assertEqual(values["WEBMANAGER_APP_BUILD_CPUS"], "1.5")


@unittest.skipUnless(os.environ.get("WEBMANAGER_TEST_DOCKER_BUILDS") == "1",
                     "set WEBMANAGER_TEST_DOCKER_BUILDS=1 to build real images with Docker")
class RealDockerTests(unittest.TestCase):
    """With a real Docker (CI): the builder gets the limits, they hold for
    the build's own commands, and the image arrives in Docker. Everything is
    named after WEBMANAGER_TEST_BUILD_ID, so runs can share one Docker."""

    MEMORY_MB = 192

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        unique = os.environ.get("WEBMANAGER_TEST_BUILD_ID") or str(os.getpid())
        self.site_id = int("".join(ch for ch in unique if ch.isdigit())[-15:] or os.getpid())
        self.runtime = apps.ContainerRuntime(
            "docker", Path(self.tmp.name) / "work", build_limits=(self.MEMORY_MB, 1.0),
            builder_prefix=f"wm-test-{unique}-",
        )
        apps._builder_failed_at.clear()
        self.addCleanup(self.remove_everything)
        self.context = Path(self.tmp.name) / "context"
        self.context.mkdir()

    def remove_everything(self):
        self.runtime._run(["buildx", "rm", "-f", self.runtime.builder_name()], timeout=120, check=False,
                          env=self.runtime._builder_env())
        self.runtime.remove_images(self.site_id)

    def docker(self, *arguments):
        return subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=120, check=False)

    def test_a_limited_build(self):
        (self.context / "hello.txt").write_text("hello\n", encoding="utf-8")
        (self.context / "Dockerfile").write_text(
            "FROM busybox:stable\nCOPY hello.txt /hello.txt\nRUN cat /hello.txt\n", encoding="utf-8")
        log = Path(self.tmp.name) / "build.log"
        image = self.runtime.build(self.site_id, self.context, "ok", log_path=log)
        name = self.runtime.builder_name()
        self.assertNotIn(name, apps._builder_failed_at, log.read_text() if log.exists() else "")
        inspected = self.docker("inspect", f"buildx_buildkit_{name}0", "--format", "{{json .HostConfig}}")
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        host = json.loads(inspected.stdout)
        self.assertEqual(host["Memory"], self.MEMORY_MB * 1024 * 1024)
        self.assertEqual(host["MemorySwap"], self.MEMORY_MB * 1024 * 1024)
        self.assertEqual((host["CpuQuota"], host["CpuPeriod"]), (100000, 100000))
        labels = self.docker("image", "inspect", image, "--format", "{{json .Config.Labels}}")
        self.assertEqual(labels.returncode, 0, labels.stderr)
        self.assertEqual(json.loads(labels.stdout).get("webmanager.app"), str(self.site_id))

        # A build step that takes far more memory than the limit is stopped,
        # and the error says why. (The text doubles 25 times, to about 335 MB:
        # more than the limit, and little enough not to hurt if it isn't stopped.)
        (self.context / "Dockerfile").write_text(
            "FROM busybox:stable\n"
            "RUN awk 'BEGIN { x = \"aaaaaaaaaa\"; for (i = 0; i < 25; i++) x = x x; print length(x) }'\n",
            encoding="utf-8")
        with self.assertRaises(apps.AppError) as caught:
            self.runtime.build(self.site_id, self.context, "greedy")
        self.assertIn("WEBMANAGER_APP_BUILD_MEMORY_MB", str(caught.exception))
        self.assertNotIn(name, apps._builder_failed_at)
        self.assertIsNotNone(self.runtime.prune_builder_cache(aggressive=True))


if __name__ == "__main__":
    unittest.main()
