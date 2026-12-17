"""Layout and accessibility rules in the shared stylesheet that the browser
check (tests/ui_shots.py --check) relies on. These are quick text checks so a
plain test run catches a rule being dropped; the browser check proves they work."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "webmanager" / "static" / "app.css").read_text(encoding="utf-8")
JS = (ROOT / "webmanager" / "static" / "app.js").read_text(encoding="utf-8")
TEMPLATES = ROOT / "webmanager" / "templates"

# Lengths that are not spacing: they line text up under an icon or avatar,
# or are 1px lines. Everything else uses the scale.
OFFSETS = {"1px", "26px", "30px", "42px", "44px", "50px", "56px"}


class SpacingScaleTests(unittest.TestCase):
    def test_the_scale_is_defined_once(self):
        for step in ("0h", "1", "1h", "2", "2h", "3", "3h", "4", "5", "6", "8"):
            with self.subTest(step=step):
                self.assertEqual(len(re.findall(rf"--space-{step}:", CSS)), 1)

    def test_padding_margin_and_gap_use_the_scale(self):
        raw = []
        for prop, value in re.findall(r"(?<![\w-])((?:padding|margin)(?:-[a-z-]+)?|gap|row-gap|column-gap)\s*:\s*([^;{}]+)", CSS):
            for length in re.findall(r"(?<![\w.#-])-?\d+px\b", value):
                if length.lstrip("-") not in OFFSETS and length != "0px":
                    raw.append(f"{prop}: {value.strip()}")
        self.assertEqual(raw, [], "Use var(--space-*) instead of a px length.")

    def test_a_card_is_padded_the_same_in_its_header_body_and_footer(self):
        for rule in (r"\.card-body \{ padding: var\(--card-pad\); \}",
                     r"\.card-header \{[^}]*padding: var\(--card-pad-y\) var\(--card-pad\);",
                     r"\.card-footer \{[^}]*padding: var\(--space-3h\) var\(--card-pad\);"):
            with self.subTest(rule=rule):
                self.assertRegex(CSS, rule)
        self.assertIn(":root { --card-pad: var(--space-4); }", CSS[CSS.index("@media (max-width: 480px)"):])

    def test_spacing_helpers_come_last_so_they_win(self):
        for reset in (".facts {", ".plain-list {", ".plain-steps {"):
            with self.subTest(reset=reset):
                self.assertGreater(CSS.rindex(".mt-16 {"), CSS.rindex(reset))


class RulesTests(unittest.TestCase):
    def test_the_new_site_page_cannot_grow_wider_than_the_screen(self):
        self.assertRegex(CSS, r"\.new-site, \.deploy-simple \{[^}]*grid-template-columns: minmax\(0, 1fr\)")

    def test_the_closed_phone_menu_is_out_of_the_tab_order(self):
        self.assertRegex(CSS, r"\.sidebar:not\(\.open\) \{ visibility: hidden; \}")
        # ...in a phone block, never on desktop where the sidebar has no "open".
        before = CSS[:CSS.index(".sidebar:not(.open)")]
        self.assertGreater(before.rindex("@media (max-width: 860px)"), before.rindex("\n}\n"))

    def test_the_phone_top_bar_stays_one_line(self):
        self.assertRegex(CSS, r"\.topbar \.brand strong \{[^}]*text-overflow: ellipsis; white-space: nowrap;")

    def test_links_in_sentences_are_underlined(self):
        self.assertRegex(CSS, r"p a:not\(\.btn\):not\(\.back-link\),[^{]*\{\s*text-decoration: underline;")

    def test_no_colour_is_hard_coded_on_the_count_badge(self):
        badge = re.search(r"\.nav-badge \{[^}]*\}", CSS).group(0)
        self.assertNotRegex(badge, r"#[0-9a-fA-F]{3,6}")
        self.assertEqual(CSS.count("--on-warning:"), 2)  # dark and light

    def test_a_long_address_keeps_its_ellipsis_and_icon(self):
        page = (TEMPLATES / "dashboard.html").read_text(encoding="utf-8")
        self.assertEqual(page.count('<span class="truncate">{{ domain_info'), 3)
        self.assertRegex(CSS, r"\.site-domains a \.icon \{ flex: none; \}")

    def test_markup_axe_checks(self):
        admin = (TEMPLATES / "admin" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn('<div class="site-error" role="cell" data-mesh-problem', admin)
        self.assertIn('<div role="cell" class="mesh-manage-cell">', admin)
        account = (TEMPLATES / "account.html").read_text(encoding="utf-8")
        self.assertNotRegex(account, r'<div class="copy-row"><dt>')  # only dt and dd inside a dl's div
        self.assertEqual(account.count('<dd class="copy-row">'), 3)
        self.assertIn('role="region" aria-labelledby="failover-title"',
                      (TEMPLATES / "_failover.html").read_text(encoding="utf-8"))
        login = (TEMPLATES / "auth" / "login.html").read_text(encoding="utf-8")
        self.assertEqual(login.count("<span>Email</span>"), 1)

    def test_scrolling_code_boxes_can_be_focused(self):
        self.assertIn('document.querySelectorAll("pre")', JS)
        self.assertIn("pre.tabIndex = 0", JS)


if __name__ == "__main__":
    unittest.main()
