"""Keeps the repo free of owner-specific setup details (patterns only; no real values live here).

Every tracked text file is checked for private network addresses, MAC addresses, tailnet / tunnel / Access team
hostnames, internal-service hostnames, home folders, container numbers and phone numbers. Examples must use the
placeholders: 192.0.2.10 / 198.51.100.x (or 192.168.1.10 where a private range must be shown), 10.0.x.x,
100.64.0.x, hosts pve1 / pve2 / pbs1, containers CT 101 / CT 102, example.com, my-tunnel, your-team.

Run: python3 -m unittest discover -s <this folder> -p test_generic.py
"""
import fnmatch
import ipaddress
import os
import re
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
THIS = os.path.relpath(os.path.abspath(__file__), ROOT)

# Files a check skips, by glob (e.g. a public page that has to show its own contact phone).
EXEMPT = {
    "phone": [],
}
SKIP = ["package-lock.json", "*.lock", "*.min.js", "*.min.css", "*.svg", "*.map", "LICENSE"]

IPV4 = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?:/(\d{1,2}))?(?![\w.]*\d)")
# Network base addresses of the standard private ranges, which code may list.
RANGE_BASES = {"10.0.0.0", "172.16.0.0", "192.168.0.0", "100.64.0.0", "169.254.0.0", "127.0.0.0", "0.0.0.0"}


def ip_problem(addr):
    try:
        ip = ipaddress.IPv4Address(addr)
    except ValueError:
        return None
    if addr in RANGE_BASES or ip.is_loopback or ip.is_unspecified or addr == "255.255.255.255":
        return None
    o = [int(x) for x in addr.split(".")]
    if o[0] == 192 and o[1] == 168:
        return None if o[2] == 1 else "private address outside the 192.168.1.x placeholder range"
    if o[0] == 10:
        return None if o[1] == 0 else "private address outside the 10.0.x.x placeholder range"
    if o[0] == 100 and 64 <= o[1] <= 127:
        if (o[1], o[2]) == (64, 0) or addr in ("100.100.100.100", "100.127.255.254", "100.127.255.255"):  # range edges
            return None
        return "tailnet (100.64.0.0/10) address outside the 100.64.0.x placeholder range"
    return None


MAC = re.compile(r"(?<![\w:])((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})(?![\w:])")
MAC_OK = re.compile(r"^(?:00:00:00:00:00:00|ff:ff:ff:ff:ff:ff|00:00:5e:00:53:[0-9a-f]{2}|02:00:00:00:00:[0-9a-f]{2})$")
PATTERNS = [
    ("tailnet", re.compile(r"\b[a-z0-9-]+\.ts\.net\b", re.I), re.compile(r"^(?:your-tailnet|tailnet-name|example)", re.I)),
    ("tunnel", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.cfargotunnel\.com\b", re.I), None),
    ("access team", re.compile(r"\b[a-z0-9-]+\.cloudflareaccess\.com\b", re.I), re.compile(r"^(?:your-team|team|example|evil|other)\.", re.I)),
    ("internal hostname", re.compile(r"\b(?:pve|pbs|proxmox|connector|upt|replica)\d*(?:\.[a-z0-9-]+)*\.(?:com|net|org|dev|club|cc|io|app|lan|home|me|gg|co|us|uk|xyz|site|tech|cloud|info|biz)\b(?![.-][a-z0-9])", re.I),
     re.compile(r"(?:\.example(?:\.(?:com|org|net))?|\.test|\.invalid|\.local|\.internal|\.localhost)$", re.I)),
    ("home folder", re.compile(r"/(?:home|Users)/[a-z][a-z0-9_.-]*"),
     re.compile(r"^/(?:home|Users)/(?:[a-z]|user|you|me|runner|agent|someone|example|alice|bob|username)$")),
    ("container number", re.compile(r"\b(CT|VM|VMID|LXC)[ #-]?(\d{3,4})\b"), None),
    ("phone", re.compile(r"(?<![\d.\w-])\(?\d{3}\)?[-. ]\d{3}[-. ]\d{4}(?![\d\w-])"), re.compile(r"555[-. ]01\d\d$|^\(?555\)?[-. ]")),
]


def tracked_files():
    try:
        out = subprocess.run(["git", "-C", ROOT, "ls-files", "-z"], capture_output=True, check=True).stdout
        return [p for p in out.decode().split("\0") if p]
    except (OSError, subprocess.CalledProcessError):
        return [os.path.relpath(os.path.join(d, f), ROOT) for d, _, fs in os.walk(ROOT) if "/.git" not in d + "/" and "node_modules" not in d for f in fs]


def skipped(path, check=None):
    globs = SKIP + (EXEMPT.get(check, []) if check else [])
    return path == THIS or any(fnmatch.fnmatch(path, g) or fnmatch.fnmatch(os.path.basename(path), g) for g in globs)


class NoOwnerDetails(unittest.TestCase):
    def test_no_owner_specific_details(self):
        problems = []
        for path in tracked_files():
            if skipped(path):
                continue
            full = os.path.join(ROOT, path)
            try:
                with open(full, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            if b"\0" in data[:8000]:
                continue
            for n, line in enumerate(data.decode("utf-8", "replace").split("\n"), 1):
                for m in IPV4.finditer(line):
                    why = ip_problem(m.group(1))
                    if why:
                        problems.append(f"{path}:{n}: {why}: {m.group(0)}")
                for m in MAC.finditer(line):
                    if not MAC_OK.match(m.group(1).lower()):
                        problems.append(f"{path}:{n}: MAC address (use 00:00:5e:00:53:xx): {m.group(1)}")
                for name, rx, ok in PATTERNS:
                    if skipped(path, name):
                        continue
                    for m in rx.finditer(line):
                        s = m.group(0)
                        if name == "container number":
                            n = int(m.group(2))
                            # Placeholders CT 101 / CT 102 (100-199); VMs may also use a 900-999 block scheme.
                            if 100 <= n <= 199 or (m.group(1).startswith("VM") and 900 <= n <= 999):
                                continue
                        elif ok is not None and ok.search(s):
                            continue
                        problems.append(f"{path}:{n}: {name}: {s}")
        self.assertEqual(problems, [], "Owner-specific details found; use the placeholders in this file's docstring:\n"
                         + "\n".join(problems[:200]))


if __name__ == "__main__":
    unittest.main()
