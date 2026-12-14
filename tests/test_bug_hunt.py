"""Bugs found by going through every page with made-up data (scripts/demo.py):
one test for each, so they stay fixed. (The ones about apps, sharing, sign-in
and GitHub are next to those features' own tests.)"""

import html
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_app as base
from webmanager import git_service
from webmanager.db import get_db
from webmanager.deployments import HOST_LABEL_RE, slugify, unique_slug
from webmanager.nginx import NginxConfigError, build_site_config, validate_site_config
from webmanager.services import RuntimeManager

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "webmanager" / "templates"


class EnterInAFormTests(unittest.TestCase):
    """Pressing Enter runs a form's FIRST submit button. Where that was "Send
    a test" or "Reset to defaults", what was typed was thrown away."""

    # The first button IS what Enter should do here.
    MEANT = {("welcome.html", "deployments.welcome_seen")}

    def test_the_first_submit_button_of_every_form_is_its_own_action(self):
        wrong = []
        for path in sorted(TEMPLATES.rglob("*.html")):
            text = path.read_text(encoding="utf-8")
            for form in re.findall(r"<form\b.*?</form>", text, re.S):
                first = re.search(r"<button\b[^>]*type=\"submit\"[^>]*>|\{\{\s*ui\.default_submit\(", form)
                if first is None or first.group(0).startswith("{{"):
                    continue
                button = first.group(0)
                if any((path.name, endpoint) in self.MEANT for endpoint in re.findall(r"url_for\('([\w.]+)'", form)):
                    continue
                if "formaction=" in button or re.search(r"\sname=", button):
                    wrong.append(f"{path.relative_to(TEMPLATES)}: {button[:110]}")
        self.assertEqual(wrong, [], "Call ui.default_submit() first in these forms.")

    def test_the_unseen_save_button_is_there_where_it_is_needed(self):
        for name, count in (("admin/dashboard.html", 3), ("account.html", 1), ("app_resources.html", 1),
                            ("dashboard.html", 1)):
            with self.subTest(template=name):
                self.assertEqual((TEMPLATES / name).read_text(encoding="utf-8").count("ui.default_submit("), count)

    def test_a_pressed_button_still_sends_its_own_name(self):
        # Disabling the buttons during the submit event left the pressed
        # button's name=value out, so "Reset to defaults" reset nothing.
        script = (ROOT / "webmanager" / "static" / "app.js").read_text(encoding="utf-8")
        handler = script[script.index('form[data-loading]'):script.index('window.addEventListener("pageshow"')]
        self.assertIn("window.setTimeout(", handler)
        self.assertLess(handler.index("window.setTimeout("), handler.index("button.disabled = true"))
        # ...and the busy button tells a screen reader what it is doing.
        self.assertIn("button.dataset.loadingText", handler)


class Case(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user
    csrf = base.WebManagerTestCase.csrf
    add_repository = base.WebManagerTestCase.add_repository
    add_site = base.WebManagerTestCase.add_site

    def setUp(self):
        self.setUp_base()
        self.alice = self.add_user("alice", "alice@example.com")
        self.root = Path(self.temp_directory.name) / "repo" / "public"
        self.root.mkdir(parents=True)
        (self.root / "index.html").write_text("hi", encoding="utf-8")
        self.repository = self.add_repository(self.alice, self.root)
        self.login_user(self.alice)
        for patcher in (patch.object(RuntimeManager, "sync_nginx_configs", return_value=None),
                        patch.object(RuntimeManager, "restart_site", return_value="nginx")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def db(self):
        return get_db()

    def site_row(self, site_id):
        with self.app.app_context():
            return self.db().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()

    def page(self, path):
        return html.unescape(self.client.get(path, follow_redirects=True).get_data(as_text=True))

    def save_settings(self, site_id, **changes):
        site = self.site_row(site_id)
        form = {"_csrf_token": self.csrf(), "name": site["name"], "slug": site["slug"], "folder": site["folder"],
                "port": str(site["port"]), "domain_id": str(site["domain_id"]), "spa_fallback": "on", **changes}
        return html.unescape(self.client.post(f"/sites/{site_id}/settings", data=form,
                                              follow_redirects=True).get_data(as_text=True))


class AddressTests(Case):
    def test_a_long_name_never_gives_an_address_ending_in_a_dash(self):
        for name in ("x" * 47 + " y", "A site with a really long name that should wrap around", "-- odd --"):
            with self.subTest(name=name):
                self.assertRegex(slugify(name), HOST_LABEL_RE)
        site_id = self.add_site(self.alice, self.repository, self.root)
        with self.app.app_context():
            database = self.db()
            database.execute("UPDATE sites SET slug = ? WHERE id = ?", (slugify("x" * 46 + " y"), site_id))
            database.commit()
            second = unique_slug(database, "x" * 46 + " y")
        self.assertRegex(second, HOST_LABEL_RE)
        self.assertNotIn("--", second)

    def test_an_empty_subdomain_box_keeps_the_address(self):
        site_id = self.add_site(self.alice, self.repository, self.root)
        page = self.save_settings(site_id, name="Renamed", slug="")
        self.assertIn("Site settings saved", page)
        site = self.site_row(site_id)
        self.assertEqual((site["name"], site["slug"]), ("Renamed", "demo"))

    def test_an_address_from_before_is_not_changed_by_an_unrelated_save(self):
        site_id = self.add_site(self.alice, self.repository, self.root)
        with self.app.app_context():
            self.db().execute("UPDATE sites SET slug = 'old-style-' WHERE id = ?", (site_id,)).connection.commit()
        self.assertIn("Site settings saved", self.save_settings(site_id, name="Renamed"))
        self.assertEqual(self.site_row(site_id)["slug"], "old-style-")
        # A new address is still cleaned up.
        self.save_settings(site_id, slug="New Address")
        self.assertEqual(self.site_row(site_id)["slug"], "new-address")


class DashboardTests(Case):
    def test_the_filter_counts_what_the_list_shows(self):
        # Running, but its index page is gone: listed under Attention only.
        broken_root = Path(self.temp_directory.name) / "repo" / "gone"
        made = []
        for port, status in ((43100, "running"), (43101, "running"), (43102, "stopped")):
            made.append(self.add_site(self.alice, self.repository, self.root, port=port, status=status,
                                      runtime_backend="nginx" if status == "running" else None))
            with self.app.app_context():  # add_site always uses the address "demo"
                self.db().execute("UPDATE sites SET slug = ? WHERE id = ?",
                                  (f"site-{port}", made[-1])).connection.commit()
        with self.app.app_context():
            self.db().execute("UPDATE sites SET document_root = ? WHERE id = ?",
                              (str(broken_root), made[1])).connection.commit()
        page = self.page("/?view=sites")
        for status in ("running", "stopped", "attention"):
            with self.subTest(status=status):
                pill = int(re.search(rf'data-status-count="{status}">(\d+)<', page).group(1))
                self.assertEqual(pill, len(re.findall(rf'data-status="{status}"', page)))
                self.assertEqual(pill, 1)
        # The cards above still count by what the site is really doing.
        self.assertRegex(page, r'<span>Running</span><strong>2</strong>')

    def test_new_site_does_not_offer_a_deploy_that_would_be_refused(self):
        self.add_site(self.alice, self.repository, self.root)
        with self.app.app_context():
            self.db().execute("UPDATE users SET max_sites = 1, max_sources = 1").connection.commit()
        self.assertNotIn("You can still deploy", self.page("/new"))
        with self.app.app_context():
            self.db().execute("UPDATE users SET max_sites = 5").connection.commit()
        self.assertIn("You can still deploy", self.page("/new"))


class ConfigEditorTests(unittest.TestCase):
    def test_a_missing_semicolon_is_called_that(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = build_site_config("Demo", root, "index.html", 8123, True)
            end = config.rstrip().rindex("}")
            broken = config[:end] + "    garbage here\n}" + config[end + 1:]
            with self.assertRaises(NginxConfigError) as caught:
                validate_site_config(broken, root, 8123)
        self.assertIn("Missing ';'", str(caught.exception))
        self.assertNotIn("closing brace", str(caught.exception))


class RepositoryKeyTests(unittest.TestCase):
    def test_one_repository_however_its_address_is_written(self):
        for address in ("https://github.com/You/Site.git", "git@github.com:You/Site.git",
                        "ssh://git@github.com/You/Site", "https://GitHub.com/you/site/", "http://github.com/you/site"):
            with self.subTest(address=address):
                self.assertEqual(git_service.repository_key(address), "github.com/you/site")
        self.assertNotEqual(git_service.repository_key("https://gitlab.com/you/site"), "github.com/you/site")


class AdminPagesTests(Case):
    def setUp(self):
        super().setUp()
        self.admin = self.add_user("root", "root@example.com", is_admin=True)
        self.login_user(self.admin)

    def test_every_people_and_access_section_has_that_title(self):
        for section in ("people", "plans", "teams"):
            with self.subTest(section=section):
                self.assertIn("<title>People & access", self.page(f"/admin/?section={section}"))
        self.assertIn("<title>System", self.page("/admin/?section=updates"))

    def test_saving_a_person_comes_back_to_that_person(self):
        self.assertIn(f'id="user-{self.alice}"', self.page("/admin/?section=people"))
        answer = self.client.post(f"/admin/users/{self.alice}", data={
            "_csrf_token": self.csrf(), "display_name": "Alice A", "is_active": "on"})
        self.assertTrue(answer.headers["Location"].endswith(f"/admin/?section=people#user-{self.alice}"),
                        answer.headers["Location"])


class TypedValuesTests(AdminPagesTests):
    """A refused form comes back with what was typed in it, once."""

    def test_add_domain_forms_keep_what_was_typed(self):
        for path, field in (("/admin/domains/dashboard", "is_primary"), ("/admin/domains", "is_default")):
            with self.subTest(path=path):
                answer = self.client.post(path, data={"_csrf_token": self.csrf(), "name": "not a domain!",
                                                      field: "on"}, follow_redirects=True)
                page = answer.get_data(as_text=True)
                self.assertIn('value="not a domain!"', page)
                self.assertRegex(page, rf'name="{field}" checked')
                self.assertNotIn('value="not a domain!"', self.page("/admin/domains"))

    def test_a_refused_deploy_keeps_what_was_typed(self):
        self.login_user(self.alice)
        self.add_site(self.alice, self.repository, self.root)
        taken = self.site_row(1)["slug"]
        select = f"/repositories/{self.repository}/select"
        answer = self.client.post(f"/repositories/{self.repository}/deploy-choice", data={
            "_csrf_token": self.csrf(), "choice": "site:public", "site_name": "My typed name", "slug": taken})
        self.assertEqual(answer.headers["Location"], select)
        page = self.page(select)
        self.assertIn('value="My typed name"', page)
        self.assertIn(f'name="slug" value="{taken}"', page)
        self.assertIn("data-restored", page)
        self.assertNotIn("spa_fallback\" checked", page)
        again = self.page(select)
        self.assertNotIn('value="My typed name"', again)
        self.assertNotIn("data-restored", again)


if __name__ == "__main__":
    unittest.main()
