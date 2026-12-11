"""The container's update at start: prints the folder of the app to run.

    update.py                  look on GitHub; the newest there is
    update.py --requirements F the image's form of a REQUIREMENTS.txt

A newer release of the app is unpacked into /data/app/<version>, which the
container's volume keeps, with whatever Python packages it needs and the image
lacks beside it. The image's own copy is never touched: -noautoupdate runs it.
Nothing here may stop the container from starting. Whatever goes wrong - no
network, a release that does not load - is said, and the newest copy that is
here already runs.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

IMAGE_APP = "/opt/zx-next-unite"
KEPT = os.path.join(os.environ.get("ZX_NEXT_UNITE_HOME", "/data"), "app")
LATEST = "https://api.github.com/repos/jclauzel/ZX-Next-Unite/releases/latest"
SOURCE = "https://github.com/jclauzel/ZX-Next-Unite/archive/refs/tags/{tag}.tar.gz"
DEPS = ".deps"             # the packages folder of a kept copy (PYTHONUSERBASE)
# What the image's own copy holds (docker/Dockerfile).
WANTED = re.compile(r"[^/]+\.(py|png)|REQUIREMENTS\.txt|LICENSE|"
                    r"THIRD-PARTY-NOTICES\.md|nextsync/LICENSE|"
                    r"nextsync/sync/server/.+")


def say(text):
    print(f"update: {text}", file=sys.stderr, flush=True)


def numbers(version):
    """'v1.2.30' as (1, 2, 30); () for a text that is no version."""
    if not re.fullmatch(r"v?\d+(\.\d+)+", version or ""):
        return ()
    return tuple(int(n) for n in version.lstrip("v").split("."))


def version_of(folder):
    """The version of the copy of the app in `folder`, or ''."""
    try:
        with open(os.path.join(folder, "zxnu_config.py"), encoding="utf-8") as f:
            found = re.search(r'^ZX_NEXT_UNITE_VERSION = "([^"]+)"', f.read(), re.M)
    except OSError:
        return ""
    return found.group(1) if found else ""


def image_requirements(text):
    """REQUIREMENTS.txt for this image: PySide6_Essentials for PySide6 (the
    app uses QtCore, QtGui and QtWidgets only; the full package adds hundreds
    of MB), and no developer tools."""
    text = re.sub(r"(?m)^PySide6(?=[<>=])", "PySide6_Essentials", text)
    return re.sub(r"(?m)^(ruff|coverage)\b.*\n?", "", text)


def fetch(url, timeout):
    request = urllib.request.Request(url, headers={"User-Agent": "ZX-Next-Unite"})
    return urllib.request.urlopen(request, timeout=timeout)


def latest_tag():
    """The tag of the newest published release (no draft, no pre-release)."""
    with fetch(LATEST, 10) as reply:
        return str(json.load(reply).get("tag_name") or "")


def unpack(stream, folder):
    """Write the app's files of a source archive into `folder`."""
    with tarfile.open(fileobj=stream, mode="r|gz") as archive:
        for member in archive:
            path = member.name.partition("/")[2]     # without its top folder
            if (not member.isfile() or not WANTED.fullmatch(path)
                    or ".." in path.split("/")):
                continue
            target = os.path.join(folder, *path.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as out:
                shutil.copyfileobj(archive.extractfile(member), out)


def run(argv, folder, timeout):
    """Run Python in `folder` as the app will be; its output when it fails."""
    done = subprocess.run(
        [sys.executable, *argv], cwd=folder, timeout=timeout,
        env={**os.environ, "PYTHONUSERBASE": os.path.join(folder, DEPS),
             "QT_QPA_PLATFORM": "offscreen"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if done.returncode:
        raise RuntimeError(done.stdout.decode("utf-8", "replace").strip()[-400:])


def prepare(folder):
    """The packages a new copy needs and the image lacks, then: does it load?
    (zxnu_main is left out: importing it starts the app.)"""
    with open(os.path.join(folder, "REQUIREMENTS.txt"), encoding="utf-8") as f:
        needs = image_requirements(f.read())
    with open(os.path.join(folder, "REQUIREMENTS.txt"), "w", encoding="utf-8") as f:
        f.write(needs)
    run(["-m", "pip", "install", "--user", "--quiet", "--no-cache-dir",
         "--disable-pip-version-check", "--no-warn-script-location",
         "-r", "REQUIREMENTS.txt"], folder, 900)
    modules = sorted(os.path.basename(p)[:-3]
                     for p in glob.glob(os.path.join(folder, "zxnu_*.py")))
    run(["-c", "import " + ", ".join(m for m in modules if m != "zxnu_main")],
        folder, 120)


def install(tag):
    """Unpack the release `tag` under KEPT; its folder."""
    os.makedirs(KEPT, exist_ok=True)
    part = tempfile.mkdtemp(prefix=".part-", dir=KEPT)
    try:
        with fetch(SOURCE.format(tag=tag), 60) as reply:
            unpack(reply, part)
        if numbers(version_of(part)) != numbers(tag):
            raise RuntimeError(f"the archive holds version {version_of(part)!r}")
        prepare(part)
        os.chmod(part, 0o755)
        folder = os.path.join(KEPT, tag.lstrip("v"))
        if not os.path.isdir(folder):       # another container, meanwhile
            os.rename(part, folder)
        return folder
    finally:
        shutil.rmtree(part, ignore_errors=True)


def tidy(folders):
    """Keep the two newest copies (another container may run one), and no
    leftover of an update that was cut short."""
    for folder in folders[:-2]:
        shutil.rmtree(folder, ignore_errors=True)
    for part in glob.glob(os.path.join(glob.escape(KEPT), ".part-*")):
        if time.time() - os.path.getmtime(part) > 3600:
            shutil.rmtree(part, ignore_errors=True)


def main():
    best, kept = IMAGE_APP, []
    try:
        kept = sorted((p for p in glob.glob(os.path.join(glob.escape(KEPT), "*"))
                       if numbers(version_of(p))), key=lambda p: numbers(version_of(p)))
        if kept and numbers(version_of(kept[-1])) > numbers(version_of(IMAGE_APP)):
            best = kept[-1]
        here, tag = version_of(best), latest_tag()
        if numbers(tag) > numbers(here):
            say(f"ZX Next Unite {tag.lstrip('v')} is out, this is {here}: updating")
            best = install(tag)
            say(f"updated to {version_of(best)}")
            kept.append(best)
        else:
            say(f"ZX Next Unite {here} is the latest")
        tidy(kept)
    except Exception as ex:                                # noqa: BLE001
        say(f"not updated ({type(ex).__name__}: {ex}): running {version_of(best)}")
    print(best)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--requirements"]:
        with open(sys.argv[2], encoding="utf-8") as _f:
            print(image_requirements(_f.read()), end="")
    else:
        main()
