#!/usr/bin/env python3
"""gather_licences.py - every licence of what a release holds, in one file: THIRD-PARTY-LICENSES.txt

    python extra/licences/gather_licences.py THIRD-PARTY-LICENSES.txt [--toc build/zx-next-unite/Analysis-00.toc]

Run with the Python that builds the release, before PyInstaller, which takes the file in with
--add-data "THIRD-PARTY-LICENSES.txt:." (release.yml). It walks the packages the app asks for, and the ones those ask
for, as installed here, and copies each one's licence files. What the packages do not carry (Qt, PySide6, pygame-ce and
the libraries inside them) comes from texts/, which make_texts.py fetched. A package with no licence text at all STOPS
the build: that is the point of the script. Add its text to texts/ and its name to OURS.

--toc (Linux): PyInstaller also takes libraries of the build machine's own system. Given the list an earlier build
left, the copyright files of the Debian packages those come from are added.

Standard library only, but for `packaging`, which PyInstaller and pip both bring.
"""
import argparse
import ast
import os
import platform
import re
import subprocess
import sys
from importlib import metadata

try:
    from packaging.requirements import Requirement          # (PyInstaller brings it)
except ImportError:
    from pip._vendor.packaging.requirements import Requirement

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
RULE = "=" * 78
# What the app imports (REQUIREMENTS.txt without its two development tools), and what PyInstaller adds to a build
ROOTS = ("PySide6", "pygame-ce", "itch-dl", "Send2Trash", "flask", "setuptools", "pyinstaller")
QT = ("LGPL-3.0.txt", "GPL-3.0.txt")
OURS = {"pyside6": (), "pyside6-essentials": (), "pyside6-addons": (), "shiboken6": (), "pygame-ce": ()}      # their part is Qt's, pygame's
NOT_A_LICENCE = ("LicenseRef-Qt-Commercial.txt",)          # the other licence Qt is sold under: not the one used here
GPL_ONLY = ("libreadline", "libgdbm")                      # Python modules bring them; the app needs neither: --exclude-module
SYSTEM = ("/usr/lib/", "/lib/", "/usr/lib64/", "/lib64/")


def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def closure(roots):
    """The packages installed here that the roots need, by name."""
    found, todo = {}, list(roots)
    while todo:
        name = todo.pop()
        if norm(name) in found:
            continue
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            print("not installed, so not in this build: " + name)
            continue
        found[norm(name)] = dist
        if norm(name) == "pyinstaller":                     # a build tool: only its own start-up code is in a release
            continue
        for line in dist.requires or ():
            r = Requirement(line)
            if r.marker is None or r.marker.evaluate({"extra": ""}):
                todo.append(r.name)
    return dict(sorted(found.items()))


def read(path):
    with open(path, "rb") as f:
        data = f.read()
    try:
        s = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        s = data.decode("latin-1")
    return "\n".join(line.rstrip() for line in s.replace("\r\n", "\n").split("\n")).strip("\n") + "\n"


def own_texts(dist):
    """The licence files a package was installed with (not those of what it has only vendored for itself)."""
    out = []
    for f in dist.files or ():
        parts = f.parts
        if ".dist-info" not in parts[0] or f.name in NOT_A_LICENCE:
            continue
        if re.match(r"(licen[sc]e|copying|notice|authors)", f.name, re.I) or "licenses" in parts:
            path = dist.locate_file(f)
            if os.path.isfile(path):
                out.append((f.name, read(path)))
    return sorted(out)


def python_text():
    for base in (sys.base_prefix, os.path.join(sys.base_prefix, "lib", "python%d.%d" % sys.version_info[:2]),
                 os.path.dirname(os.__file__)):
        for name in ("LICENSE.txt", "LICENSE"):
            if os.path.isfile(os.path.join(base, name)):
                return read(os.path.join(base, name))
    return ""


def from_system(toc):
    """The system libraries of a PyInstaller build, and the copyright files of their Debian packages."""
    with open(toc, encoding="utf-8") as f:
        data = ast.literal_eval(f.read())
    paths, todo = set(), [data]
    while todo:
        x = todo.pop()
        if isinstance(x, (list, tuple)):
            if len(x) == 3 and all(isinstance(v, str) for v in x) and x[2] == "BINARY" and x[1].startswith(SYSTEM):
                paths.add(x[1])
            else:
                todo.extend(x)
    owners, lost = {}, []
    for path in sorted(paths):
        names = {path, os.path.realpath(path)}
        names |= {re.sub(r"^/usr", "", p) for p in names} | {"/usr" + p for p in names if not p.startswith("/usr")}
        for p in sorted(names):
            got = subprocess.run(["dpkg", "-S", p], capture_output=True, text=True)
            if got.returncode == 0:
                owners.setdefault(got.stdout.split(":")[0].split(",")[0].strip(), []).append(os.path.basename(path))
                break
        else:
            lost.append(path)
    out, seen, common = [], {}, set()
    lost.extend("%s (GPL: leave it out of the build)" % pack for pack in owners if pack.startswith(GPL_ONLY))
    for pack, libs in sorted(owners.items()):
        path = "/usr/share/doc/%s/copyright" % pack
        if not os.path.isfile(path):
            lost.extend(libs)
            continue
        text = read(path)
        for name in re.findall(r"/usr/share/common-licenses/([A-Za-z0-9.-]+)", text):
            name = name.rstrip(".")                         # (the end of a sentence; and some write GPL-2.0 for GPL-2)
            for p in (os.path.join("/usr/share/common-licenses", n) for n in (name, re.sub(r"\.0$", "", name))):
                if os.path.isfile(p):
                    common.add(os.path.realpath(p))
                    break
            else:
                lost.append("%s (named by %s)" % (name, pack))
        if text in seen:
            text = "(the same text as %s's)\n" % seen[text]
        else:
            seen[text] = pack
        out.append("%s\n%s (of the system this was built on: %s)\n%s\n\n%s" % (RULE, pack, ", ".join(sorted(libs)), RULE, text))
    if out:
        out.insert(0, """%s
The libraries of the system this was built on
%s

They are not modified. Their source code is the distribution's own: "apt-get source <name>" on the same system (Ubuntu
22.04 for the releases), or https://packages.ubuntu.com/. The licences they name as /usr/share/common-licenses/... are
after them.
""" % (RULE, RULE))
    for path in sorted(common):
        out.append("%s\n%s\n%s\n\n%s" % (RULE, path, RULE, read(path)))
    return out, lost


def build(toc=None):
    """(the whole text, what has no licence text)"""
    with open(os.path.join(REPO, "zxnu_config.py"), encoding="utf-8") as f:
        version = re.search(r'ZX_NEXT_UNITE_VERSION = "([^"]+)"', f.read()).group(1)
    dists, missing, parts = closure(ROOTS), [], []
    v = {name: d.version for name, d in dists.items()}

    def texts(name):
        return read(os.path.join(HERE, "texts", name))

    table = ["  %-26s %-14s %s" % ("Python", platform.python_version(), "PSF License")]
    for name, d in dists.items():
        said = d.metadata.get("License-Expression") or (d.metadata.get("License") or "").split("\n")[0]
        if not said or len(said) > 60:
            said = next((c.split(" :: ")[-1] for c in d.metadata.get_all("Classifier") or () if c.startswith("License ::")), "see below")
        table.append("  %-26s %-14s %s" % (d.metadata["Name"], d.version, said))
    parts.append("""THIRD-PARTY LICENCES
%s

ZX-Next-Unite %s is by Julien Clauzel, under the MIT licence (the first text below). This file holds the licences of
everything else in this release. Who made what, and what the app uses it for:
https://github.com/jclauzel/ZX-Next-Unite/blob/main/THIRD-PARTY-NOTICES.md

%s
""" % (RULE, version, "\n".join(table)))
    if "pyside6" in v:
        q = v["pyside6"]
        parts.append("""Qt %s and Qt for Python (PySide6, Shiboken6) are used under the GNU LESSER GENERAL PUBLIC LICENSE VERSION 3, whose
text is below with the GPL 3 it refers to. They are not modified. Their complete source code:
  https://download.qt.io/official_releases/qt/%s/%s/single/
  https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-%s-src/
""" % (q, ".".join(q.split(".")[:2]), q, q))
    if "pygame-ce" in v:
        parts.append("""pygame-ce %s is used under the GNU LESSER GENERAL PUBLIC LICENSE VERSION 2.1, whose text is below. It is not modified.
Its complete source code:
  https://github.com/pygame-community/pygame-ce/tree/%s
""" % (v["pygame-ce"], v["pygame-ce"]))
    parts.append("""OpenSSL (libcrypto and libssl, which Python uses) is Copyright (c) 1998-2026 The OpenSSL Project Authors, under the
Apache License 2.0: its text is under "requests" below. https://www.openssl.org/
""")
    parts.append("""You may change those libraries and use this program with your own versions of them: its whole source code, and the
commands that build this release, are at https://github.com/jclauzel/ZX-Next-Unite (pyinstaller, .github/workflows/release.yml),
and run from source it uses the libraries you have installed. Nothing here forbids taking it apart to do so.
""")
    def part(title, text):
        parts.append("%s\n%s\n%s\n\n%s" % (RULE, title, RULE, text))
    part("ZX-Next-Unite: the MIT licence", read(os.path.join(REPO, "LICENSE")))
    part("NextSync (Jari Komppa): the Unlicense", read(os.path.join(REPO, "nextsync", "LICENSE")))
    text = python_text()
    part("Python %s, with the libraries in it" % platform.python_version(), text)
    if len(text) < 2000:
        missing.append("Python")
    if any(n in v for n in ("pyside6", "shiboken6")):
        part("Qt, PySide6, Shiboken6: GNU LGPL 3", texts("LGPL-3.0.txt"))
        part("the GNU GPL 3, which the LGPL 3 above refers to", texts("GPL-3.0.txt"))
        part("The code of others inside Qt (not all of it is in every release)", texts("qt-third-party.txt"))
    if "pygame-ce" in v:
        part("pygame-ce: GNU LGPL 2.1", texts("LGPL-2.1.txt"))
        part("The libraries inside pygame-ce (not all of them are in every release)", texts("pygame-third-party.txt"))
    for name, d in dists.items():
        if name in OURS:
            continue
        own = own_texts(d)
        if not own:
            missing.append(name)
        part("%s %s" % (d.metadata["Name"], d.version), "\n".join(("[%s]\n\n%s" % (n, t) if len(own) > 1 else t) for n, t in own))
    if toc:
        more, lost = from_system(toc)
        parts.extend(more)
        missing.extend(lost)
    return "\n".join(parts), missing


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out")
    ap.add_argument("--toc", help="the Analysis-00.toc of an earlier build, for the system's libraries (Linux)")
    a = ap.parse_args()
    text, missing = build(a.toc)
    if missing:
        sys.exit("no licence text for: " + ", ".join(missing))
    with open(a.out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print("%s: %d bytes, %d parts" % (a.out, len(text.encode("utf-8")), text.count(RULE + "\n") // 2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
