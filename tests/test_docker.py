# -*- coding: utf-8 -*-
"""The MCP server's docker_* tools' engine (zxnu_docker), over a stand-in for
the `docker` command: what it is asked, and what is never asked of it."""
import contextlib
import glob
import importlib.util
import io
import json
import os
import sys
import tarfile
import tempfile
import threading

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import zxnu_config                                             # noqa: E402
import zxnu_docker                                             # noqa: E402
from zxnu_docker import DockerError, ZxnuDocker                # noqa: E402

FAILURES = []


def check(label, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + label
          + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


class FakeDocker:
    """`docker`, as far as zxnu_docker uses it."""

    def __init__(self):
        self.calls, self.images, self.containers = [], {"latest"}, {}
        self.engine, self.run_error, self.dies = True, "", False
        self.build_gate, self.build_code = threading.Event(), 0
        self.build_gate.set()

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if not self.engine:
            return 1, "cannot connect"
        verb = argv[0]
        if verb == "version":
            return 0, "29.0"
        if verb == "image" and argv[1] == "ls":
            return 0, "\n".join(json.dumps({"Repository": zxnu_docker.IMAGE, "Tag": t, "Size": "879MB",
                                            "CreatedSince": "now"}) for t in sorted(self.images))
        if verb == "image":                        # inspect
            return (0, "[]") if argv[2] == zxnu_docker.IMAGE and self.images else (1, "no such image")
        if verb == "ps":
            return 0, "\n".join(json.dumps({"Names": n, "Image": "i", "State": s, "Status": s, "Ports": ""})
                                for n, s in self.containers.items())
        if verb == "container":                    # inspect [--format ...] name
            state = self.containers.get(argv[-1])
            return (0, state) if state else (1, "no such container")
        if verb == "run":
            name = argv[argv.index("--name") + 1]
            self.containers[name] = "created" if self.run_error else "exited" if self.dies else "running"
            return (125, self.run_error) if self.run_error else (0, "0123abcd")
        if verb == "logs":
            return 0, "starting\nNextSync HTTP bridge listening on port 80"
        if verb == "stop":
            self.containers[argv[-1]] = "exited"
            return 0, argv[-1]
        if verb == "rm":
            self.containers.pop(argv[-1], None)
            return 0, argv[-1]
        if verb == "build":
            self.build_gate.wait(10)
            return self.build_code, "step 1\nstep 2"
        raise AssertionError(argv)

    def asked(self, verb):
        return [c for c in self.calls if c[0] == verb]


def make(answers=True, **attrs):
    docker = FakeDocker()
    for k, v in attrs.items():
        setattr(docker, k, v)
    return docker, ZxnuDocker(run=docker, answers=lambda port: answers)


def refusal(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except DockerError as ex:
        return str(ex)
    return ""


def test_start():
    print("\n== start ==")
    docker, d = make()
    got = d.start()
    run = docker.asked("run")[0]
    check("the image, of no version in particular, never pulled", "jclauzel/zx-next-unite" in run
          and run[run.index("--pull") + 1] == "never", run)
    check("every server, both ports, its own data", run[run.index("jclauzel/zx-next-unite") + 1:]
          == ["-headless", "-httpserver", "-nserver", "-mcpserver"] and "80:80" in run and "2048:2048" in run
          and "zxnu-data:/data" in run and "--restart" not in run, run)
    check("the answer", got["state"] == "running" and got["bridge"] == {
        "port": 80, "token_required": False, "answers_on_this_pc": True}
        and got["mcp"] == "claude mcp add zxnu -- docker exec -i zxnu zx-next-unite-mcp", got)
    check("its name cannot be taken twice", "exists" in refusal(d.start))

    docker, d = make()
    got = d.start("proxy", ["http"], 8080, 2048, "s3cret", "itchkey", True)
    run = docker.asked("run")[0]
    check("the bridge alone, on another port, with a token and a key", run[-4:] == [
        "-headless", "-httpserver", "-httpserverbearertoken=s3cret", "-itchioapikey=itchkey"]
        and "8080:80" in run and "2048:2048" not in run and "--restart" in run, run)
    check("...neither is in the answer", "s3cret" not in json.dumps(got) and "itchkey" not in json.dumps(got)
          and got["bridge"]["token_required"] is True and "mcp" not in got, got)

    docker, d = make(answers=False)
    zxnu_docker.START_WAIT, kept = 0.1, zxnu_docker.START_WAIT
    got = d.start()
    zxnu_docker.START_WAIT = kept
    check("a port that is not reached from this PC is said", got["bridge"]["answers_on_this_pc"] is False
          and "mirrored" in got["bridge"]["why_not"], got)

    docker, d = make()
    d.start(auto_update=False)
    check("no auto-update", "-noautoupdate" in docker.asked("run")[0])
    docker, d = make(images=set())
    check("no image: build it first", "docker_build_image" in refusal(d.start) and not docker.asked("run"))
    docker, d = make(engine=False)
    check("no engine: said", "engine" in refusal(d.start))
    docker, d = make(run_error="port is already allocated for s3cret")
    text = refusal(d.start, bearer_token="s3cret")
    check("a start docker refuses: why, no token in it, nothing left behind",
          "already allocated" in text and "s3cret" not in text and docker.containers == {}, text)
    docker, d = make(dies=True)
    check("a container that stops at once is no success", "stopped at once" in refusal(d.start))
    for name in ("", "-v", "a b", "a;b", "--privileged", "x" * 64):
        docker, d = make()
        check(f"the name {name[:14]!r} is refused, docker not asked", refusal(d.start, name) and not docker.calls)
    docker, d = make()
    check("an unknown server is refused", "ftp" in refusal(d.start, "zxnu", ["http", "ftp"]) and refusal(d.start, "zxnu", []))


def test_stop():
    print("\n== stop, logs ==")
    docker, d = make(containers={"zxnu": "running", "old": "exited"})
    check("stop leaves the container", d.stop() == {"name": "zxnu", "stopped": True, "removed": False}
          and docker.containers["zxnu"] == "exited")
    d.stop("old", True)
    check("remove: the container, never its data", "old" not in docker.containers and not any(
        "-v" in c or "volume" in c for c in docker.calls if c[0] in ("rm", "volume")))
    check("only the app's own containers", "no ZX Next Unite container" in refusal(d.stop, "someone-elses")
          and "no ZX Next Unite container" in refusal(d.logs, "someone-elses")
          and ["ps", "-a", "--filter", f"label={zxnu_docker.LABEL}", "--format", "{{json .}}"] in docker.calls)
    check("logs", d.logs("zxnu", 5)["lines"][-1].startswith("NextSync HTTP bridge"))


def test_build():
    print("\n== build, status ==")
    docker, d = make()
    docker.build_gate.clear()
    got = d.build(0)
    check("a build under way answers at once", got["state"] == "building" and "lines" not in got, got)
    d.build(0)
    docker.build_gate.set()
    d._building.join(5)
    check("asked again meanwhile, it is joined", len(docker.asked("build")) == 1, docker.asked("build"))
    got = d.build_state()
    check("done, with its last lines", got["state"] == "done" and got["log"][-1] == "step 2", got)
    build = docker.asked("build")[0]
    check("from this checkout, with no version", build[-1] == REPO
          and build[build.index("-t") + 1] == "jclauzel/zx-next-unite" and "--build-arg" not in build
          and build[build.index("-f") + 1] == os.path.join(REPO, "docker", "Dockerfile"), build)
    docker, d = make(build_code=1)
    check("a build that fails says so", d.build(5)["state"] == "failed")
    d = ZxnuDocker(root=tempfile.mkdtemp(), run=docker)
    check("no source code: refused", "source code" in refusal(d.build, 0))
    docker, d = make(containers={"zxnu": "running"})
    got = d.status()
    check("status", got["engine"] == "29.0" and got["images"][0]["image"].endswith(":latest") and got["can_build"]
          and got["containers"][0]["name"] == "zxnu" and got["build"] == {"state": "none"}, got)
    docker, d = make(engine=False)
    check("status without an engine", "Docker Desktop" in d.status()["why_not"])
    check("nothing here publishes or fetches an image", not any(
        word in c for c in docker.calls for word in ("push", "pull", "login")))


def test_what_docker_is_given():
    print("\n== the image's files ==")
    text = open(os.path.join(REPO, "docker", "Dockerfile"), encoding="utf-8").read()
    check("the label its containers are found by is the image's", 'image.title="ZX Next Unite"' in text
          and zxnu_docker.LABEL.endswith("image.title=ZX Next Unite"))
    ignore = open(os.path.join(REPO, ".dockerignore"), encoding="utf-8").read().split("\n")
    kept = [line for line in ignore if line.startswith("!")]
    check("the build sees an allow-list, with nothing private in it", "*" in ignore and not any(
        word in line for line in kept for word in ("cfg", "log", "downloads", "!*\n")), kept)


# ---- docker/update.py: the container's update at start -----------------------
spec = importlib.util.spec_from_file_location("zxnu_update", os.path.join(REPO, "docker", "update.py"))
update = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update)


def archive(version, **extra):
    """A source archive of the app, as GitHub makes one."""
    files = {"zx-next-unite.py": "", "zxnu_config.py": f'ZX_NEXT_UNITE_VERSION = "{version}"\n', "a.png": "",
             "REQUIREMENTS.txt": "PySide6>=6.5\nflask\nruff\n", "nextsync/sync/server/dot/syncdev": "Z80",
             "tests/run_all.py": "", "docs/x.gif": "", "downloads/x.py": "", **extra}
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(f"ZX-Next-Unite-{version}/{name}")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text.encode()))
        link = tarfile.TarInfo(f"ZX-Next-Unite-{version}/evil.py")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    out.seek(0)
    return out


def updated(tag, image="9.7.1", kept=(), holds=None, loads=True):
    """Run the update over an image of that version: what it says to run
    (its folder's name, "image" for the image's), what it said, and the
    copies there are after it."""
    home = tempfile.mkdtemp()
    update.IMAGE_APP, update.KEPT = os.path.join(home, "image"), os.path.join(home, "app")
    for folder, version in [(update.IMAGE_APP, image)] + [(os.path.join(update.KEPT, v), v) for v in kept]:
        os.makedirs(folder)
        with open(os.path.join(folder, "zxnu_config.py"), "w") as f:
            f.write(f'ZX_NEXT_UNITE_VERSION = "{version}"\n')

    def latest():
        if tag is None:
            raise OSError("no network")
        return tag

    def prepare(folder):
        if not loads:
            raise RuntimeError("No module named x")
    update.latest_tag, update.prepare = latest, prepare
    update.fetch = lambda url, timeout: archive(holds or tag.lstrip("v"), **{"../../up.py": "bad"})
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        update.main()
    copies = sorted(os.listdir(update.KEPT)) if os.path.isdir(update.KEPT) else []
    return os.path.basename(out.getvalue().strip()), err.getvalue(), copies


def test_update():
    print("\n== docker/update.py ==")
    ran, said, copies = updated("v9.7.2")
    check("a newer release is had, and run", ran == "9.7.2" and copies == ["9.7.2"] and "updated to 9.7.2" in said, (ran, said, copies))
    folder = os.path.join(update.KEPT, "9.7.2")
    there = sorted(os.path.relpath(os.path.join(d, f), folder).replace(os.sep, "/") for d, _, fs in os.walk(folder) for f in fs)
    check("...the app's files of it alone", there == ["REQUIREMENTS.txt", "a.png", "nextsync/sync/server/dot/syncdev",
                                                     "zx-next-unite.py", "zxnu_config.py"], there)
    check("...and nothing outside its folder", not glob.glob(os.path.join(os.path.dirname(update.KEPT), "**", "up.py"), recursive=True))
    for tag, why in (("v9.7.1", "the same"), ("v9.7.0", "an older one"), ("nightly", "what is no version")):
        ran, said, copies = updated(tag)
        check(f"{why}: the image's own copy", ran == "image" and copies == [], (ran, said, copies))
    check("9.7.10 is newer than 9.7.9", updated("v9.7.10", image="9.7.9")[0] == "9.7.10")
    ran, said, _ = updated(None)
    check("no network: what is here runs, and it is said", ran == "image" and "not updated" in said, said)
    check("...the kept copy, when that is the newest", updated(None, kept=["9.7.5"])[0] == "9.7.5")
    check("an image newer than the kept copy", updated(None, image="9.8.0", kept=["9.7.5"])[0] == "image")
    ran, said, copies = updated("v9.7.2", loads=False)
    check("a release that does not load is not run, nor kept", ran == "image" and copies == [] and "No module named x" in said, (ran, said, copies))
    check("an archive that holds another version neither", updated("v9.7.2", holds="9.6.0")[::2] == ("image", []))
    check("the two newest copies are kept", updated("v9.7.9", kept=["9.7.5", "9.7.6", "9.7.10"][:2])[2] == ["9.7.6", "9.7.9"])
    text = open(os.path.join(REPO, "REQUIREMENTS.txt"), encoding="utf-8").read()
    lines = [x for x in update.image_requirements(text).split("\n") if x and not x.startswith("#")]
    check("the image's packages: Qt's essentials, no developer tools", lines[0].startswith("PySide6_Essentials>=")
          and not {"ruff", "coverage"} & set(lines) and {"flask", "itch-dl"} <= set(lines), lines)


def test_no_version_number():
    print("\n== no version in the Docker files ==")
    for name in ("Dockerfile", "entrypoint.sh", "README.md", "update.py"):
        text = open(os.path.join(REPO, "docker", name), encoding="utf-8").read()
        check(f"docker/{name}", zxnu_config.ZX_NEXT_UNITE_VERSION not in text)


if __name__ == "__main__":
    test_start()
    test_update()
    test_no_version_number()
    test_stop()
    test_build()
    test_what_docker_is_given()
    print("\nFAILURES: " + ", ".join(FAILURES) if FAILURES else "\nALL PASSED")
    sys.exit(1 if FAILURES else 0)
