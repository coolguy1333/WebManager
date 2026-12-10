"""Styles made for the admin pages don't leak onto other pages, and the
admin's sideways tab rows can show which edge has more tabs."""

import re
import unittest
from pathlib import Path

from tests import test_app as base

ROOT = Path(__file__).resolve().parents[1] / "webmanager"


class AdminLayoutTests(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user
    add_repository = base.WebManagerTestCase.add_repository
    add_site = base.WebManagerTestCase.add_site

    def setUp(self):
        self.setUp_base()
        self.root = self.add_user("root", "root@example.com", is_admin=True)
        self.login_user(self.root)

    def test_the_delete_box_in_a_record_has_its_own_class(self):
        # A site's "Delete this site" card is .danger-zone; the smaller delete
        # box inside an admin record must not restyle it (and vice versa).
        page = self.client.get("/admin/?section=plans").get_data(as_text=True)
        self.assertIn('class="record-danger"', page)
        self.assertNotIn("danger-zone", page)
        css = (ROOT / "static" / "app.css").read_text(encoding="utf-8")
        rules = re.findall(r"\.danger-zone[^{]*\{([^}]*)\}", css)
        self.assertTrue(rules)
        for rule in rules:
            self.assertNotIn("dashed", rule)

    def test_the_site_page_keeps_its_delete_card(self):
        document_root = Path(self.temp_directory.name) / "repo" / "public"
        document_root.mkdir(parents=True)
        (document_root / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
        site = self.add_site(self.root, self.add_repository(self.root, document_root), document_root)
        page = self.client.get(f"/sites/{site}").get_data(as_text=True)
        self.assertIn('<section class="card danger-zone">', page)
        self.assertNotIn("record-danger", page)

    def test_tab_rows_fade_on_either_edge(self):
        css = (ROOT / "static" / "app.css").read_text(encoding="utf-8")
        self.assertIn("[data-strip][data-more-before]", css)
        self.assertIn("[data-strip][data-more-after]", css)
        script = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('document.querySelectorAll(".tabs, .settings-nav")', script)


if __name__ == "__main__":
    unittest.main()
