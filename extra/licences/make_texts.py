#!/usr/bin/env python3
"""make_texts.py - fetch the licence texts that the Python packages themselves do not carry -> extra/licences/texts/

    python extra/licences/make_texts.py [--qt 6.11] [--pygame 2.5.9] [--only gnu|pygame|qt]

Run by hand, and the result committed: a release must not depend on ten web sites. Run it again when Qt's minor
version or pygame-ce changes, and read the difference. The PySide6 wheels hold only the note about Qt's COMMERCIAL
licence, and the pygame-ce wheel holds no licence at all (looked at on 2027-01-01: 6.11.3 and 2.5.9), so what the LGPL
asks us to give with those libraries is here:

  LGPL-3.0.txt, GPL-3.0.txt   Qt and PySide6 (the LGPL 3 is written as additions to the GPL 3: both go together)
  LGPL-2.1.txt                pygame-ce
  qt-third-party.txt          the code of others inside Qt, from Qt's own records of it (qt_attribution.json)
  pygame-third-party.txt      SDL and the libraries beside it in pygame-ce's wheel, from pygame-ce's docs/licenses

gather_licences.py puts them together with the packages' own. Needs git and the network; standard library only.
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TEXTS = os.path.join(HERE, "texts")
RULE = "-" * 78
# The Qt repositories whose libraries or plugins PyInstaller takes into the release, and Qt's names for those modules
QT_REPOS = ("qtbase", "qtsvg", "qtdeclarative", "qtimageformats", "qtvirtualkeyboard")
QT_SKIP_PATHS = ("/examples/", "/tests/", "/android/", "/gradle/", "/wasm/", "/cmake/", "/util/", "/qmltest")
GNU = {"LGPL-3.0.txt": "https://www.gnu.org/licenses/lgpl-3.0.txt", "GPL-3.0.txt": "https://www.gnu.org/licenses/gpl-3.0.txt",
       "LGPL-2.1.txt": "https://www.gnu.org/licenses/old-licenses/lgpl-2.1.txt"}
PYGAME = "https://raw.githubusercontent.com/pygame-community/pygame-ce/%s/docs/licenses/LICENSE.%s.txt"
PYGAME_LIBS = ("sdl2", "sdl2_image", "sdl2_mixer", "sdl_gfx", "freetype", "jpeg", "png", "tiff", "webp", "zlib", "ogg-vorbis",
               "opus", "opusfile", "FLAC", "mpg123", "modplug", "fluidsynth", "portmidi", "sse2neon-h")
# in its wheels, and not in its docs/licenses
PYGAME_MORE = {"SDL2_ttf": "https://raw.githubusercontent.com/libsdl-org/SDL_ttf/SDL2/LICENSE.txt",
               "HarfBuzz (in SDL2_ttf)": "https://raw.githubusercontent.com/harfbuzz/harfbuzz/main/COPYING",
               "libxmp": "https://raw.githubusercontent.com/libxmp/libxmp/master/docs/COPYING",
               "libsndfile (its LGPL 2.1 is pygame-ce's own, above)": "https://raw.githubusercontent.com/libsndfile/libsndfile/master/AUTHORS",
               "Brotli": "https://raw.githubusercontent.com/google/brotli/master/LICENSE",
               "zlib-ng": "https://raw.githubusercontent.com/zlib-ng/zlib-ng/develop/LICENSE.md",
               "ncurses": "https://raw.githubusercontent.com/mirror/ncurses/master/COPYING",
               "WavPack": "https://raw.githubusercontent.com/dbry/WavPack/master/COPYING"}
PDFIUM = "https://pdfium.googlesource.com/pdfium/+/refs/heads/main/LICENSE?format=TEXT"
MESA = """Mesa 3D Graphics Library (opengl32sw.dll, the software OpenGL beside Qt on Windows)
Licence: MIT - https://docs.mesa3d.org/license.html

Copyright (C) 1999-2007  Brian Paul   All Rights Reserved.

"""


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "licence-texts"}), timeout=60) as r:
        return r.read()


def clean(data):
    """Text as UTF-8 with LF line ends and no form feeds."""
    for code in ("utf-8-sig", "latin-1"):
        try:
            s = data.decode(code)
            break
        except UnicodeDecodeError:
            continue
    lines = s.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip("\n") + "\n"


def save(name, text):
    with open(os.path.join(TEXTS, name), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print("%-24s %7d bytes" % (name, len(text.encode("utf-8"))))


def records(path):
    with open(path, encoding="utf-8") as f:
        data = json.loads(f.read(), strict=False)          # (some have line ends inside a string)
    return data if isinstance(data, list) else [data]


def qt(branch, work):
    """Every third-party record of those repositories, once each, with its copyright lines and its licence's text."""
    out, seen, used = [], set(), {}
    for repo in QT_REPOS:
        where = os.path.join(work, repo)
        subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", branch, "--filter=blob:none", "--no-checkout",
                        "https://github.com/qt/%s.git" % repo, where], check=True)
        subprocess.run(["git", "-C", where, "sparse-checkout", "set", "--no-cone", "/LICENSES/", "qt_attribution.json", "**/LICEN*",
                        "**/COPYING*", "**/COPYRIGHT*", "**/*[Ll]icen*"], check=True)
        subprocess.run(["git", "-C", where, "checkout", "-q"], check=True)
        for folder, _, files in sorted(os.walk(where)):
            place = folder.replace(os.sep, "/") + "/"
            if "qt_attribution.json" not in files or any(s in place for s in QT_SKIP_PATHS):
                continue
            for rec in records(os.path.join(folder, "qt_attribution.json")):
                key = (rec.get("Name"), rec.get("LicenseId"))
                if key in seen:
                    continue
                seen.add(key)
                texts = []
                names = rec.get("LicenseFiles") or ([rec["LicenseFile"]] if rec.get("LicenseFile") else [])
                for name in names:
                    path = os.path.normpath(os.path.join(folder, name))
                    if os.path.exists(path):
                        with open(path, "rb") as f:
                            texts.append(clean(f.read()))
                for spdx in (rec.get("LicenseId") or "").replace("(", " ").replace(")", " ").split():
                    path = os.path.join(where, "LICENSES", spdx + ".txt")
                    if not texts and os.path.exists(path):
                        with open(path, "rb") as f:
                            used.setdefault(spdx, clean(f.read()))
                who = rec.get("Copyright") or ""
                who = "\n".join(who) if isinstance(who, list) else who
                out.append("%s\n%s %s\nLicence: %s (%s)\n%s\n\n%s%s\n" % (
                    RULE, rec.get("Name"), rec.get("Version", ""), rec.get("License"), rec.get("LicenseId", "-"), rec.get("Homepage", ""),
                    who.strip() + "\n\n" if who else "",
                    "\n".join(texts) if texts else "(its licence's text is at the end of this part: %s)" % rec.get("LicenseId")))
    mit = clean(get("https://raw.githubusercontent.com/spdx/license-list-data/main/text/MIT.txt")).split("\n\n", 2)[-1]
    out.append("%s\n%s%s\n" % (RULE, MESA, mit))
    out.append("%s\nPDFium (in Qt6Pdf, which Qt's PDF picture plugin uses)\n\n%s\n" % (RULE, clean(base64.b64decode(get(PDFIUM)))))
    for spdx, text in sorted(used.items()):
        out.append("%s\nThe licence %s\n\n%s\n" % (RULE, spdx, text))
    print("Qt %s: %d records" % (branch, len(seen)))
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--qt", default="6.11", help="Qt's branch")
    ap.add_argument("--pygame", default="2.5.9", help="pygame-ce's tag")
    ap.add_argument("--only", choices=("gnu", "pygame", "qt"), help="one part")
    a = ap.parse_args()
    os.makedirs(TEXTS, exist_ok=True)
    for name, url in GNU.items() if a.only in (None, "gnu") else ():
        save(name, clean(get(url)))
    parts = [(name, PYGAME % (a.pygame, name)) for name in PYGAME_LIBS] + list(PYGAME_MORE.items())
    if a.only in (None, "pygame"):
        save("pygame-third-party.txt", "\n".join("%s\n%s\n\n%s" % (RULE, name, clean(get(url))) for name, url in parts))
    if a.only in (None, "qt"):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            save("qt-third-party.txt", qt(a.qt, work))
    return 0


if __name__ == "__main__":
    sys.exit(main())
