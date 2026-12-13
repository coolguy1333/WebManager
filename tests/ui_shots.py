#!/usr/bin/env python3
"""Look at every page in a real browser (not part of the unit tests).

    python tests/ui_shots.py                 # screenshots of every page -> ui-shots/
    python tests/ui_shots.py --check         # the browser check CI runs: fails on problems
    python tests/ui_shots.py --only riley:dashboard,avery:system-health --widths 390

It starts the made-up demo (scripts/demo.py) on 127.0.0.1, signs in as each
made-up person and opens every page the demo lists (/demo/pages.json).

Screenshots are full pages, one pixel per CSS pixel, in dark (the default) at
390 (phone), 768 (tablet), 861 (just above the 860 px breakpoint) and 1280
(desktop), and in light at 390 and 1280:  OUT/<theme>-<width>/<person>--<page>.png

--check opens every page at 390, 768 and 1280 in dark and light and fails on
a page wider than the screen, an error in the browser console, a failed
request, or a serious accessibility problem (axe). OUT/report.json lists what
it found, with a screenshot of each page that failed.

Needs Playwright with Chromium (and, for --check, axe-core), which are not in
requirements.txt:

    pip install playwright axe-playwright-python && python -m playwright install chromium
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHOT_SIZES = {"dark": (390, 768, 861, 1280), "light": (390, 1280)}
CHECK_SIZES = {"dark": (390, 768, 1280), "light": (390, 768, 1280)}
# axe impacts that fail the check.
SERIOUS = {"serious", "critical"}
# Looks for what sticks out past the right edge of the screen.
OVERFLOW_JS = """() => {
  const width = document.documentElement.clientWidth;
  const page = Math.max(document.documentElement.scrollWidth, document.body ? document.body.scrollWidth : 0);
  if (page <= width + 1) return null;
  const culprits = [];
  for (const element of document.querySelectorAll('body *')) {
    const box = element.getBoundingClientRect();
    if (box.width && box.right > width + 1 && getComputedStyle(element).position !== 'fixed') {
      let scrolled = false;  // inside something that scrolls sideways by design
      for (let parent = element.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
        const overflow = getComputedStyle(parent).overflowX;
        if (overflow === 'auto' || overflow === 'scroll' || overflow === 'hidden') { scrolled = true; break; }
      }
      if (!scrolled) {
        const name = element.tagName.toLowerCase() + (element.id ? '#' + element.id : '') +
          (typeof element.className === 'string' && element.className ? '.' + element.className.trim().split(/\\s+/).join('.') : '');
        culprits.push(name + ' (right edge ' + Math.round(box.right) + ')');
      }
    }
  }
  return {page, width, culprits: culprits.slice(0, 6)};
}"""


def axe_source() -> str:
    """axe-core's script, from axe-playwright-python or a node_modules folder."""
    candidates = []
    try:
        import axe_playwright_python

        candidates.append(Path(axe_playwright_python.__file__).parent / "axe.min.js")
    except ModuleNotFoundError:
        pass
    candidates += [ROOT / "node_modules" / "axe-core" / "axe.min.js",
                   Path(os.environ.get("AXE_CORE_JS") or ROOT / "axe.min.js")]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise SystemExit("axe-core isn't installed. Run: pip install axe-playwright-python")


class Demo:
    """scripts/demo.py in its own process (it refuses outside connections and
    programs, which would stop the browser from starting in this one)."""

    def __enter__(self):
        environment = {key: value for key, value in os.environ.items() if not key.startswith("WEBMANAGER_")}
        # On the shared CI runner the made-up data goes in the job's own temporary folder.
        if os.environ.get("RUNNER_TEMP"):
            environment["TMPDIR"] = os.environ["RUNNER_TEMP"]
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts" / "demo.py"), "--port", "0"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=environment, cwd=ROOT)
        line = self.process.stdout.readline()
        found = re.search(r"(http://127\.0\.0\.1:\d+)/demo/", line)
        if not found:
            self.process.kill()
            raise SystemExit(f"The demo didn't start: {line.strip() or 'no output (run scripts/demo.py to see why)'}")
        self.url = found.group(1)
        return self

    def __exit__(self, *_exc):
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()

    def pages(self) -> dict:
        # Straight to this machine (never through a proxy), and patient: the
        # demo prints its address just before it starts listening.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for attempt in range(50):
            try:
                with opener.open(f"{self.url}/demo/pages.json", timeout=10) as answer:
                    return json.load(answer)
            except OSError:
                if attempt == 49:
                    raise
                time.sleep(0.2)


def expected_status(name: str) -> int:
    found = re.match(r"error-(\d{3})", name)
    return int(found.group(1)) if found else 200


def look_at(page, demo, name, path, axe):
    """Open one page; returns the problems found there."""
    problems = []
    console, failed, statuses = [], [], []
    listeners = {
        "console": lambda message: console.append(message.text) if message.type == "error" else None,
        "pageerror": lambda error: console.append(f"Uncaught: {error}"),
        "requestfailed": lambda request: failed.append(f"{request.method} {request.url}: {request.failure}"),
        "response": lambda response: statuses.append((response.status, response.url)),
    }
    for event, listener in listeners.items():
        page.on(event, listener)
    try:
        answer = page.goto(demo.url + path, wait_until="load")
        if answer is None:  # only the #tab changed: the same document
            answer = page.reload(wait_until="load")
        page.wait_for_timeout(350)  # tabs open, first poll answers
        status = answer.status if answer is not None else 0
        if status != expected_status(name):
            problems.append(f"answered {status}, expected {expected_status(name)}")
        for code, url in statuses:
            if code >= 400 and url != page.url:
                problems.append(f"a request failed: {code} {url.replace(demo.url, '')}")
        # "Failed to load resource" repeats what the response list already says.
        problems += [f"console error: {text}" for text in console if "Failed to load resource" not in text]
        problems += [f"request failed: {text.replace(demo.url, '')}" for text in failed if "ERR_ABORTED" not in text]
        overflow = page.evaluate(OVERFLOW_JS)
        if overflow:
            problems.append(f"wider than the screen: {overflow['page']}px of page in {overflow['width']}px"
                            + (f" ({'; '.join(overflow['culprits'])})" if overflow["culprits"] else ""))
        if axe:
            page.evaluate(axe)
            results = page.evaluate("() => axe.run(document, {resultTypes: ['violations']})")
            for violation in results["violations"]:
                if violation["impact"] in SERIOUS:
                    targets = "; ".join(" ".join(node["target"]) for node in violation["nodes"][:3])
                    problems.append(f"axe {violation['impact']}: {violation['id']} ({violation['help']}) "
                                    f"on {len(violation['nodes'])} element(s): {targets}")
    finally:
        for event, listener in listeners.items():
            page.remove_listener(event, listener)
    return problems


def run(arguments) -> int:
    from playwright.sync_api import sync_playwright

    sizes = CHECK_SIZES if arguments.check else SHOT_SIZES
    if arguments.widths:
        wanted = {int(width) for width in arguments.widths.split(",")}
        sizes = {theme: tuple(width for width in widths if width in wanted) or tuple(sorted(wanted))
                 for theme, widths in sizes.items()}
    if arguments.themes:
        sizes = {theme: widths for theme, widths in sizes.items() if theme in arguments.themes.split(",")}
    only = set(arguments.only.split(",")) if arguments.only else None
    out = Path(arguments.out)
    out.mkdir(parents=True, exist_ok=True)
    axe = axe_source() if arguments.check or arguments.axe else None
    report, shots = [], 0
    with Demo() as demo, sync_playwright() as playwright:
        # A browser installed some other way (PLAYWRIGHT_CHROMIUM names its program).
        chromium = os.environ.get("PLAYWRIGHT_CHROMIUM")
        browser = playwright.chromium.launch(**({"executable_path": chromium} if chromium else {}))
        people = demo.pages()
        for theme, widths in sizes.items():
            for width in widths:
                for person, pages in people.items():
                    chosen = {name: path for name, path in pages.items()
                              if only is None or f"{person}:{name}" in only or person in only}
                    if not chosen:
                        continue
                    context = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme,
                                                  device_scale_factor=1)
                    page = context.new_page()
                    if person != "signed-out":
                        page.goto(f"{demo.url}/demo/sign-in/{person}?next=/license", wait_until="load")
                    # The failover banner shows on every page once it's on: look at it last.
                    for name, path in sorted(chosen.items(), key=lambda item: "/demo/failover/" in item[1]):
                        problems = look_at(page, demo, name, path, axe)
                        target = out / f"{theme}-{width}" / f"{person}--{name}.png"
                        if not arguments.check or problems:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            page.screenshot(path=str(target), full_page=True)
                            shots += 1
                        if problems:
                            report.append({"person": person, "page": name, "path": path, "theme": theme,
                                           "width": width, "screenshot": str(target), "problems": problems})
                        if "/demo/failover/on" in path:
                            page.goto(f"{demo.url}/demo/failover/off?next=/license", wait_until="load")
                    context.close()
        browser.close()
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for entry in report:
        print(f"{entry['person']}:{entry['page']} ({entry['theme']}, {entry['width']}px, {entry['path']})")
        for problem in entry["problems"]:
            print(f"    {problem}")
    print(f"{shots} screenshot(s) in {out}/; {len(report)} page view(s) with problems (see {out / 'report.json'}).")
    return 1 if arguments.check and report else 0


def main():
    parser = argparse.ArgumentParser(description="Screenshots and browser checks of every page of the demo.")
    parser.add_argument("--out", default=str(ROOT / "ui-shots"), help="folder for screenshots and report.json")
    parser.add_argument("--check", action="store_true",
                        help="check instead of taking screenshots: exit 1 on overflow, console errors, failed "
                             "requests or serious axe problems")
    parser.add_argument("--axe", action="store_true", help="also run axe while taking screenshots")
    parser.add_argument("--only", help="person or person:page, comma-separated (e.g. riley:dashboard,avery)")
    parser.add_argument("--widths", help="only these widths, comma-separated (e.g. 390,1280)")
    parser.add_argument("--themes", help="only these themes, comma-separated (dark,light)")
    raise SystemExit(run(parser.parse_args()))


if __name__ == "__main__":
    main()
