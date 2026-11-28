"""install.sh's env-file step, run for real in a sandbox (install/chown/chmod
stubbed): a new install given a domain by setup.sh is set up for https, and an
existing /etc/webmanager/webmanager.env is never changed."""

import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "deploy" / "debian" / "install.sh"


def env_step() -> str:
    text = INSTALLER.read_text(encoding="utf-8")
    start = text.index('install -d -o root -g webmanager -m 0750 "$CONFIG_DIR"')
    end = text.index('chown root:webmanager "$CONFIG_DIR/webmanager.env"')
    return text[start:end]


STUBS = r'''
set -Eeuo pipefail
install() {
    if [[ $1 == -d ]]; then mkdir -p "${@: -1}"; return; fi
    cp "${@: -2:1}" "${@: -1}"
}
chown() { :; }
chmod() { :; }
'''


class InstallEnvTests(unittest.TestCase):
    def run_step(self, config_dir: Path, domain: str = "", replica: str = "", existing: str | None = None):
        if existing is not None:
            config_dir.mkdir(parents=True, exist_ok=True)
            (config_dir / "webmanager.env").write_text(existing, encoding="utf-8")
        script = STUBS + f'''
CONFIG_DIR={config_dir}
SCRIPT_DIR={INSTALLER.parent}
DATA_DIR={config_dir}/data
REPLICA_OF={replica}
PEERS=
PEER_TOKEN=
PRIMARY_BASE_DOMAIN=
PRIMARY_SCHEME=
''' + env_step()
        environment = {"PATH": "/usr/bin:/bin"}
        if domain:
            environment["WEBMANAGER_INITIAL_SITE_BASE_DOMAIN"] = domain
        subprocess.run(["bash", "-c", script], check=True, env=environment, capture_output=True, text=True)
        return (config_dir / "webmanager.env").read_text(encoding="utf-8")

    @staticmethod
    def value(text: str, key: str) -> str | None:
        found = [line.split("=", 1)[1] for line in text.splitlines() if line.startswith(f"{key}=")]
        return found[-1] if found else None

    def test_new_install_with_a_domain_uses_https(self):
        with tempfile.TemporaryDirectory() as directory:
            text = self.run_step(Path(directory) / "etc", domain="example.com")
        self.assertEqual(self.value(text, "WEBMANAGER_SITE_BASE_DOMAIN"), "example.com")
        self.assertEqual(self.value(text, "WEBMANAGER_SITE_PUBLIC_SCHEME"), "https")
        self.assertEqual(self.value(text, "WEBMANAGER_SESSION_COOKIE_SECURE"), "1")

    def test_new_install_without_a_domain_keeps_http(self):
        with tempfile.TemporaryDirectory() as directory:
            text = self.run_step(Path(directory) / "etc")
        self.assertEqual(self.value(text, "WEBMANAGER_SITE_PUBLIC_SCHEME"), "http")
        self.assertEqual(self.value(text, "WEBMANAGER_SESSION_COOKIE_SECURE"), "0")

    def test_an_existing_env_file_is_never_changed(self):
        existing = "WEBMANAGER_SITE_PUBLIC_SCHEME=http\nWEBMANAGER_SESSION_COOKIE_SECURE=0\n"
        with tempfile.TemporaryDirectory() as directory:
            text = self.run_step(Path(directory) / "etc", domain="example.com", existing=existing)
        self.assertEqual(self.value(text, "WEBMANAGER_SITE_PUBLIC_SCHEME"), "http")
        self.assertEqual(self.value(text, "WEBMANAGER_SESSION_COOKIE_SECURE"), "0")


if __name__ == "__main__":
    unittest.main()
