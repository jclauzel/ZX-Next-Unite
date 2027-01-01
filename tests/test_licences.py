# -*- coding: utf-8 -*-
"""A release must carry the licence of everything in it.

The PySide6 and pygame-ce wheels do not hold their LGPL texts, so until 9.8.4
the release executables held Qt and pygame-ce without them. Now
extra/licences/gather_licences.py writes them all into one file, release.yml
packs it, and the Help tab's Licences button shows it. This pins the three.
"""
import importlib.util
import io
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
TOOL = os.path.join(REPO, "extra", "licences", "gather_licences.py")
FAILURES = []


def check(label, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + label
          + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


def read(*parts):
    return io.open(os.path.join(REPO, *parts), encoding="utf-8").read()


def load_tool():
    spec = importlib.util.spec_from_file_location("gather_licences", TOOL)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    return tool


def main():
    tool = load_tool()

    # A dependency added to REQUIREMENTS.txt must reach the gathered file.
    development = {"ruff", "coverage"}
    wanted = {tool.norm(m.group(0)) for m in
              (re.match(r"[A-Za-z0-9._-]+", line.strip())
               for line in read("REQUIREMENTS.txt").splitlines()) if m}
    roots = {tool.norm(r) for r in tool.ROOTS}
    check("every requirement of the app is one of ROOTS",
          wanted - development <= roots, sorted(wanted - development - roots))

    text, missing = tool.build()
    check("every installed package has its licence text", not missing, missing)
    for words in ("GNU LESSER GENERAL PUBLIC LICENSE\n                       Version 3",
                  "GNU GENERAL PUBLIC LICENSE\n                       Version 3",
                  "PYTHON SOFTWARE FOUNDATION LICENSE",
                  "HarfBuzz", "PDFium"):
        check("the file holds: " + " ".join(words.split()), words in text)
    lgpl2 = "GNU LESSER GENERAL PUBLIC LICENSE\n                       Version 2.1"
    check("the LGPL 2.1 comes with pygame-ce", (lgpl2 in text) == ("pygame-ce" in tool.closure(["pygame-ce"])))
    check("Qt's commercial licence is not given as ours", "LicenseRef-Qt-Commercial" not in text)

    # Every command that makes a build we publish packs the file.
    builds = [line for line in read(".github", "workflows", "release.yml").splitlines()
              if re.search(r"run: pyinstaller ", line)]
    check("release.yml's build packs the licences",
          len(builds) == 1 and "--add-data THIRD-PARTY-LICENSES.txt:." in builds[0], builds)

    # The licence files beside the packages must not be taken for an update.
    from zxnu_config import select_zxnu_release_asset
    for plat, name in (("win32", "zx-next-unite-v9.9.9.exe"),
                       ("linux", "zx-next-unite-v9.9.9-linux-x86_64.tar.gz"),
                       ("darwin", "zx-next-unite-v9.9.9-macos-arm64.zip")):
        names = ["THIRD-PARTY-LICENSES-%s.txt" % p for p in ("linux", "macos", "windows")] + [name]
        release = {"assets": [{"name": n, "browser_download_url": "https://example.invalid/" + n, "size": 1}
                              for n in names]}
        got = select_zxnu_release_asset(release, plat, "x86_64")
        check("the updater still picks the package on " + plat, got and got[0] == name, got)

    print("\n%d failure(s)" % len(FAILURES))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
