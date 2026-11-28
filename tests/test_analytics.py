"""Traffic reports must cover the whole period, not just since logrotate last
started a new log (it does that every day)."""

import gzip
import json
import os
import tempfile
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

from webmanager import analytics


def entry(days_ago, host="demo.example", client="203.0.113.5", uri="/", status=200, size=100):
    moment = datetime.now(timezone.utc) - timedelta(days=days_ago, minutes=5)
    return json.dumps(
        {"time": moment.isoformat(), "host": host, "status": status, "bytes": size,
         "client": client, "uri": uri}
    )


class RotatedLogTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.log = Path(self.directory.name) / "access.log"
        analytics._indexes.clear()

    def write(self, name, lines, compress=False, age_days=0):
        path = self.log.parent / name
        data = ("\n".join(lines) + "\n").encode()
        path.write_bytes(gzip.compress(data) if compress else data)
        moment = time.time() - age_days * 86400
        os.utime(path, (moment, moment))
        return path

    def report(self, days=30, hosts=("demo.example",)):
        return analytics.aggregate_analytics(self.log, {1: list(hosts)}, days)

    def test_requests_in_rotated_logs_are_counted(self):
        self.write("access.log", [entry(0)])
        self.write("access.log.1", [entry(1), entry(1)], age_days=0.5)
        self.write("access.log.2.gz", [entry(2)] * 3, compress=True, age_days=1.5)

        data = self.report()

        self.assertEqual(data["requests"], 6)
        series = dict(data["daily"])
        self.assertEqual(sum(1 for count in series.values() if count), 3, "three different days")

    def test_the_period_is_respected(self):
        self.write("access.log", [entry(0)])
        self.write("access.log.1", [entry(3)], age_days=2.9)
        self.write("access.log.2.gz", [entry(40)], compress=True, age_days=39.9)

        self.assertEqual(self.report(days=7)["requests"], 2)
        self.assertEqual(self.report(days=90)["requests"], 3)
        self.assertEqual(self.report(days=30)["requests"], 2)

    def test_logs_from_before_the_longest_period_are_not_even_read(self):
        self.write("access.log", [entry(0)])
        old = self.write("access.log.5.gz", [entry(100)], compress=True, age_days=99)

        self.report(days=30)

        self.assertNotIn(old, analytics._index_for(self.log).files_read)

    def test_a_broken_archive_does_not_break_the_report(self):
        self.write("access.log", [entry(0)])
        (self.log.parent / "access.log.2.gz").write_bytes(b"not gzip at all")
        self.write("access.log.3.gz", [entry(3)], compress=True, age_days=2.9)

        self.assertEqual(self.report()["requests"], 2)

    def test_other_sites_and_unrelated_files_are_ignored(self):
        self.write("access.log", [entry(0), entry(0, host="other.example")])
        (self.log.parent / "access.log.old").write_text(entry(1) + "\n")
        (self.log.parent / "error.log.1").write_text(entry(1) + "\n")

        self.assertEqual(self.report()["requests"], 1)

    def test_one_report_reads_a_bounded_amount(self):
        self.write("access.log", [entry(0)] * 50)
        self.write("access.log.1", [entry(1)] * 50, age_days=0.5)
        original = analytics.MAX_LOG_BYTES
        analytics.MAX_LOG_BYTES = len(entry(0)) * 60
        self.addCleanup(setattr, analytics, "MAX_LOG_BYTES", original)

        self.assertLessEqual(self.report()["requests"], 60)
        self.assertGreater(self.report()["requests"], 50, "today's log is read first, then older ones")

    def test_a_rotated_log_cut_short_by_the_budget_is_finished_later(self):
        self.write("access.log", [entry(0)] * 10)
        self.write("access.log.2.gz", [entry(1)] * 100, compress=True, age_days=0.5)
        original = analytics.MAX_LOG_BYTES
        analytics.MAX_LOG_BYTES = (len(entry(0)) + 1) * 60
        self.addCleanup(setattr, analytics, "MAX_LOG_BYTES", original)

        first = self.report()["requests"]
        self.assertLess(first, 110, "the budget cut the compressed log short")
        index = analytics._index_for(self.log)
        rotated = next(state for state in index.files.values() if state["offset"] and not state["complete"])
        self.assertFalse(rotated["complete"])
        self.assertEqual(self.report()["requests"], 110, "the rest is read on the next refresh")
        self.assertTrue(all(state["complete"] for state in index.files.values()
                            if state is not index.files.get(analytics._identity(self.log))))
        self.report()
        self.assertEqual(index.bytes_read, 0, "once read to its end it isn't read again")

    def test_only_new_lines_are_read_after_the_first_report(self):
        self.write("access.log", [entry(0)] * 20)
        self.write("access.log.1", [entry(1)] * 20, age_days=0.5)
        self.assertEqual(self.report()["requests"], 40)
        index = analytics._index_for(self.log)

        self.report()
        self.assertEqual(index.bytes_read, 0, "unchanged logs: nothing read again")

        line = entry(0) + "\n"
        with self.log.open("a") as handle:
            handle.write(line)
        self.assertEqual(self.report()["requests"], 41)
        self.assertEqual(index.bytes_read, len(line.encode()), "only the new line")

    def test_a_half_written_line_is_counted_once_it_is_complete(self):
        self.write("access.log", [entry(0)])
        line = entry(0)
        with self.log.open("a") as handle:
            handle.write(line[:20])
        self.assertEqual(self.report()["requests"], 1)
        with self.log.open("a") as handle:
            handle.write(line[20:] + "\n")
        self.assertEqual(self.report()["requests"], 2)

    def test_rotation_never_counts_a_line_twice_or_loses_one(self):
        """logrotate's copytruncate, then delaycompress a day later."""
        self.write("access.log", [entry(0, uri="/a")] * 3)
        self.assertEqual(self.report()["requests"], 3)
        with self.log.open("a") as handle:  # written after the last report
            handle.write(entry(0, uri="/b") + "\n")
        # Rotation 1: copy to .1, empty the log, new traffic arrives.
        (self.log.parent / "access.log.1").write_bytes(self.log.read_bytes())
        self.log.write_text(entry(0, uri="/c") + "\n")
        self.assertEqual(self.report()["requests"], 5)
        # Rotation 2: .1 is compressed to .2.gz, the log copied to .1 again.
        old = self.log.parent / "access.log.1"
        (self.log.parent / "access.log.2.gz").write_bytes(gzip.compress(old.read_bytes()))
        old.write_bytes(self.log.read_bytes())
        self.log.write_text(entry(0, uri="/d") + "\n")
        data = self.report()
        self.assertEqual(data["requests"], 6)
        self.assertEqual(dict(data["top_paths"]), {"/a": 3, "/b": 1, "/c": 1, "/d": 1})

    def test_a_single_site_report_also_spans_rotations(self):
        self.write("access.log", [entry(0)])
        self.write("access.log.1", [entry(1, client="198.51.100.9")], age_days=0.5)

        data = analytics.site_analytics(self.log, "demo.example", days=30)

        self.assertEqual(data["requests"], 2)
        self.assertEqual(data["visitors"], 2)

    def test_the_health_checks_own_visits_are_not_traffic(self):
        probe = json.dumps({"time": datetime.now(timezone.utc).isoformat(), "host": "demo.example",
                            "status": 200, "bytes": 5, "client": "", "uri": "/", "agent": analytics.HEALTH_PROBE_AGENT})
        self.write("access.log", [entry(0), probe, probe])
        self.assertEqual(self.report()["requests"], 1)
        self.assertEqual(analytics.site_analytics(self.log, "demo.example")["requests"], 1)

    def test_it_is_fine_when_there_is_no_log_yet(self):
        self.assertEqual(self.report()["requests"], 0)


if __name__ == "__main__":
    unittest.main()


class ChartAxisTests(unittest.TestCase):
    def labels(self, maximum):
        import re

        from tests import test_app as base

        case = base.WebManagerTestCase()
        case.setUp()
        try:
            with case.app.test_request_context("/"):
                html = case.app.jinja_env.from_string(
                    '{% import "_ui.html" as ui %}{{ ui.area_chart(series) }}'
                ).render(series=[("2026-11-01", 0), ("2026-11-02", maximum)])
        finally:
            case.tearDown()
        return re.findall(r'text-anchor="end">([\d,]+)</text>', html)

    def test_every_gridline_has_its_true_value(self):
        # Gridlines sit at quarters of the top value: it must divide by 4, or
        # rounding labels a line at 2.5 as "2" (the axis read 0, 1, 2, 4, 5).
        self.assertEqual(self.labels(3), ["4", "3", "2", "1", "0"])
        self.assertEqual(self.labels(5), ["8", "6", "4", "2", "0"])
        self.assertEqual(self.labels(21), ["24", "18", "12", "6", "0"])
        self.assertEqual(self.labels(950), ["1,200", "900", "600", "300", "0"])
        self.assertEqual(self.labels(0), ["4", "3", "2", "1", "0"])


class FloodResistanceTests(unittest.TestCase):
    """The tunnel sends every name under a domain to the gateway, and the
    visitor address comes from a header clients set. Neither may make the
    traffic index grow without bound."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.log = Path(self.directory.name) / "access.log"
        analytics._indexes.clear()

    def write(self, lines):
        self.log.write_text("".join(line + "\n" for line in lines), encoding="utf-8")

    def index(self):
        return analytics._index_for(self.log)

    def test_made_up_subdomains_are_not_kept(self):
        flood = [entry(0, host=f"x{n}.example.com", client=f"10.0.{n % 250}.{n % 200}") for n in range(50_000)]
        self.write(flood + [entry(0, host="real.example.com")])
        data = analytics.aggregate_analytics(self.log, {1: ["real.example.com"]}, 30)
        self.assertEqual(data["requests"], 1)
        hosts = {host for host, _day in self.index().buckets}
        self.assertEqual(hosts, {"real.example.com"}, "only the site's hostname has totals")

    def test_the_hostnames_come_from_the_sites_each_refresh(self):
        self.write([entry(0, host="a.example.com"), entry(0, host="b.example.com")])
        index = self.index()
        index.refresh({"a.example.com", "b.example.com"})
        self.assertEqual({host for host, _ in index.buckets}, {"a.example.com", "b.example.com"})
        index.refresh({"a.example.com"})  # b's site was deleted
        self.assertEqual({host for host, _ in index.buckets}, {"a.example.com"})

    def test_only_real_ip_addresses_count_as_visitors(self):
        self.write([
            entry(0, client="203.0.113.5"),
            entry(0, client="203.0.113.6, 10.0.0.1"),
            entry(0, client="2001:db8::1"),
            entry(0, client="not-an-ip"),
            entry(0, client="<script>"),
            entry(0, client="999.1.1.1"),
            entry(0, client=""),
        ])
        data = analytics.aggregate_analytics(self.log, {1: ["demo.example"]}, 30)
        self.assertEqual(data["requests"], 7)
        self.assertEqual(data["visitors"], 3)

    def test_visitors_per_day_are_capped(self):
        original = analytics.MAX_VISITORS_PER_BUCKET
        analytics.MAX_VISITORS_PER_BUCKET = 10
        self.addCleanup(setattr, analytics, "MAX_VISITORS_PER_BUCKET", original)
        self.write([entry(0, client=f"198.51.100.{n}") for n in range(50)])
        data = analytics.aggregate_analytics(self.log, {1: ["demo.example"]}, 30)
        self.assertEqual(data["requests"], 50)
        self.assertEqual(data["visitors"], 10)

    def test_long_paths_are_cut(self):
        self.write([entry(0, uri="/" + "a" * 5000)])
        data = analytics.aggregate_analytics(self.log, {1: ["demo.example"]}, 30)
        self.assertEqual(len(data["top_paths"][0][0]), analytics.MAX_PATH_LENGTH)

    def test_logs_are_read_in_chunks_and_lines_across_chunks_still_count(self):
        original = analytics.READ_CHUNK_BYTES
        analytics.READ_CHUNK_BYTES = 37  # shorter than one line: every line spans chunks
        self.addCleanup(setattr, analytics, "READ_CHUNK_BYTES", original)
        self.write([entry(0, uri=f"/p{n}") for n in range(40)])
        reads = []
        real_open = Path.open

        def spy_open(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            if path == self.log:
                real_read = handle.read
                handle.read = lambda size=-1: (reads.append(size), real_read(size))[1]
            return handle

        with unittest.mock.patch.object(Path, "open", spy_open):
            data = analytics.aggregate_analytics(self.log, {1: ["demo.example"]}, 30)
        self.assertEqual(data["requests"], 40)
        self.assertTrue(reads)
        self.assertLessEqual(max(reads), 37)
        self.assertNotIn(-1, reads)


class IndexedHostnamesInTheAppTests(unittest.TestCase):
    def test_the_app_indexes_every_sites_hostnames_and_nothing_else(self):
        from tests import test_app as base

        case = base.WebManagerTestCase()
        case.setUp()
        self.addCleanup(case.tearDown)
        user = case.add_user("alice")
        root = Path(case.temp_directory.name) / "repo" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("x")
        site = case.add_site(user, case.add_repository(user, root), root)
        log = Path(case.app.config["NGINX_ROOT"]) / "access.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(entry(0, host="demo.webmanager.example") + "\n" + entry(0, host="made-up.webmanager.example") + "\n")
        analytics._indexes.clear()
        with case.app.app_context():
            analytics.aggregate_analytics(log, {site: ["demo.webmanager.example"]}, 30)
        index = analytics._index_for(log)
        self.assertIn("demo.webmanager.example", index.allowed)
        self.assertNotIn("made-up.webmanager.example", index.allowed)
        self.assertEqual({host for host, _ in index.buckets}, {"demo.webmanager.example"})
