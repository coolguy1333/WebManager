"""User-edited site configs are checked against an allow list of directives,
and the dashboard never takes its host from X-Forwarded-Host."""

import tempfile
import unittest
from pathlib import Path

from unittest import mock

from flask import request

from tests import test_app as base
from webmanager.nginx import NginxConfigError, build_site_config, validate_site_config

HOSTS = ["demo.webmanager.example"]


class AllowListTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.base = build_site_config("Demo", self.root, "index.html", 43100, True, HOSTS, 43099)

    def tearDown(self):
        self.temp.cleanup()

    def with_extra(self, extra):
        return self.base.replace(
            "    disable_symlinks on;", "    disable_symlinks on;\n" + extra, 1
        )

    def check(self, config, strict=True):
        validate_site_config(config, self.root, 43100, HOSTS, 43099, strict=strict)

    def test_generated_configs_pass(self):
        self.check(self.base)
        self.check(build_site_config("Demo", self.root, "index.html", 43100, False, HOSTS, 43099))
        validate_site_config(build_site_config("Demo", self.root, "index.html", 8123, True), self.root, 8123)

    def test_legacy_dotfile_block_passes(self):
        self.check(self.base.replace("location ~ /\\. {\n        return 404;", "location ~ /\\. {\n        deny all;", 1))

    def test_common_static_tweaks_pass(self):
        self.check(self.with_extra(
            "    gzip on;\n    gzip_types text/css application/javascript;\n"
            "    location /assets/ { expires 30d; add_header Cache-Control \"public\"; }\n"
            "    location = /old { return 301 /new; }\n"
            "    rewrite ^/blog/(.*)$ /posts/$1 permanent;\n"
            "    types { text/html html; application/wasm wasm; }\n"
            "    location /files/ { autoindex on; }\n"
        ))

    def test_unknown_directives_are_refused(self):
        for extra in (
            "    mirror /x;",
            "    aio threads;",
            "    secure_link_secret x;",
            "    location /x { mirror /y; }",
            "    proxy_cache_path /tmp/x keys_zone=a:1m;",
            "    set $x 1;",
        ):
            with self.subTest(extra=extra), self.assertRaises(NginxConfigError):
                self.check(self.with_extra(extra))

    def test_types_block_only_lists_mime_types(self):
        for extra in (
            "    types { include /etc/passwd; }",
            "    types { text/html { } }",
            "    types { text/html; }",
            "    types;",
        ):
            with self.subTest(extra=extra), self.assertRaises(NginxConfigError):
                self.check(self.with_extra(extra))

    def test_stored_configs_keep_the_old_check(self):
        # An unusual directive saved before the allow list keeps running...
        self.check(self.with_extra("    mirror /x;"), strict=False)
        # ...but the deny list still applies to them.
        with self.assertRaises(NginxConfigError):
            self.check(self.with_extra("    include /etc/nginx/nginx.conf;"), strict=False)


class ForwardedHostTests(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown

    def setUp(self):
        real = base.create_app
        with mock.patch.object(base, "create_app", lambda config: real({**config, "TRUST_PROXY": True})):
            self.setUp_base()

    def test_trust_proxy_ignores_x_forwarded_host(self):
        seen = {}

        @self.app.route("/__host_probe")
        def _probe():
            seen["host"] = request.host
            seen["scheme"] = request.scheme
            return "ok"

        self.app.test_client().get(
            "/__host_probe",
            headers={
                "Host": "webmgr.example",
                "X-Forwarded-Host": "evil.example",
                "X-Forwarded-Proto": "https",
            },
        )
        self.assertEqual(seen, {"host": "webmgr.example", "scheme": "https"})


if __name__ == "__main__":
    unittest.main()
