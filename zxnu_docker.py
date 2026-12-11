"""zxnu_docker.py - the app's Docker image and containers, for the MCP server's
docker_* tools: build the image from this checkout (docker/Dockerfile), start
a container of it, look at the containers and stop them. What the image is and
does: docker/README.md.

It runs the `docker` command and nothing else. It never pulls or pushes an
image, never removes a volume (a container's settings and downloads), and
stops only containers made from the app's image.
"""
import collections
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request

from zxnu_config import subprocess_no_window_kwargs

IMAGE = "jclauzel/zx-next-unite"
# The image's own label (docker/Dockerfile), which its containers inherit.
LABEL = "org.opencontainers.image.title=ZX Next Unite"
DEFAULT_NAME = "zxnu"
SWITCHES = {"http": "-httpserver", "nextsync": "-nserver", "mcp": "-mcpserver"}
START_WAIT = 120.0         # seconds a container has to come up (and update)


class DockerError(Exception):
    """Why it was not done, in words for whoever asked."""


def run_docker(argv, timeout):
    """(exit code, output) of one docker command."""
    try:
        done = subprocess.run(["docker", *argv], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout, **subprocess_no_window_kwargs())
    except FileNotFoundError:
        raise DockerError("Docker is not installed on this PC (no docker "
                          "command): https://docs.docker.com/get-docker/") from None
    except subprocess.TimeoutExpired:
        raise DockerError(f"docker {argv[0]} did not end within "
                          f"{timeout:.0f} s") from None
    return done.returncode, done.stdout.decode("utf-8", "replace").strip()


def bridge_answers(port):
    """Does a container's bridge answer on this port of this PC? A refusal
    (no token) is an answer."""
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/u/hello", timeout=3).close()
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False
    return True


class ZxnuDocker:
    """`root` is the checkout the image is built from; `run` and `answers`
    are for the tests."""

    def __init__(self, root=None, run=run_docker, answers=bridge_answers):
        self._root = root or os.path.dirname(os.path.abspath(__file__))
        self._run = run
        self._answers = answers
        self._lock = threading.Lock()          # one start or stop at a time
        self._build_lock = threading.Lock()
        self._building = None                  # the Thread of the build under way
        self._build = {"state": "none"}

    # ---- what there is ------------------------------------------------
    def _dockerfile(self):
        return os.path.join(self._root, "docker", "Dockerfile")

    def _rows(self, *argv):
        code, out = self._run([*argv, "--format", "{{json .}}"], 30)
        if code:
            raise DockerError(out or f"docker {argv[0]} failed")
        return [json.loads(line) for line in out.splitlines() if line.startswith("{")]

    def _containers(self):
        return [{"name": row.get("Names", ""), "image": row.get("Image", ""),
                 "state": row.get("State", ""), "status": row.get("Status", ""),
                 "ports": row.get("Ports", "")}
                for row in self._rows("ps", "-a", "--filter", f"label={LABEL}")]

    def status(self):
        out = {"installed": shutil.which("docker") is not None,
               "engine": "", "why_not": "", "images": [], "containers": [],
               "can_build": os.path.isfile(self._dockerfile()),
               "build": self.build_state()}
        try:
            code, text = self._run(["version", "--format", "{{.Server.Version}}"], 30)
            if code:
                out["why_not"] = ("Docker's engine does not answer - is Docker "
                                  f"Desktop running? ({text[-300:]})")
                return out
            out["engine"] = text
            out["images"] = [
                {"image": f"{row.get('Repository')}:{row.get('Tag')}",
                 "size": row.get("Size", ""), "created": row.get("CreatedSince", "")}
                for row in self._rows("image", "ls", IMAGE)]
            out["containers"] = self._containers()
        except DockerError as ex:
            out["why_not"] = str(ex)
        return out

    # ---- the image ----------------------------------------------------
    def build_state(self):
        with self._build_lock:
            out = {k: v for k, v in self._build.items() if k not in ("lines", "began")}
            if self._build.get("lines"):
                out["log"] = list(self._build["lines"])
            if out["state"] == "building":
                out["seconds"] = round(time.monotonic() - self._build["began"])
            return out

    def build(self, wait):
        """Start building the image, or join the build under way; its state
        after `wait` seconds at the most. Minutes, the first time."""
        if not os.path.isfile(self._dockerfile()):
            raise DockerError(
                "the image is built from the app's source code, which this copy "
                "does not have (no docker/Dockerfile): use a git checkout of "
                "https://github.com/jclauzel/ZX-Next-Unite")
        with self._build_lock:
            if self._building is None or not self._building.is_alive():
                self._build = {"state": "building", "image": IMAGE,
                               "began": time.monotonic(),
                               "lines": collections.deque(maxlen=15)}
                self._building = threading.Thread(target=self._build_work,
                                                  daemon=True, name="zxnu-docker-build")
                self._building.start()
            thread = self._building
        thread.join(max(0.0, wait))
        return self.build_state()

    def _build_work(self):
        build = self._build
        try:
            code, out = self._run(
                ["build", "--progress", "plain", "-f", self._dockerfile(),
                 "-t", IMAGE, self._root], 3600)
            state = "failed" if code else "done"
        except Exception as ex:                            # noqa: BLE001
            state, out = "failed", str(ex)
        with self._build_lock:
            build["lines"].extend(out.splitlines())
            build["seconds"] = round(time.monotonic() - build["began"])
            build["state"] = state

    def _image_or_raise(self):
        if self._run(["image", "inspect", IMAGE], 30)[0] == 0:
            return
        code, text = self._run(["version", "--format", "{{.Server.Version}}"], 30)
        if code:
            raise DockerError(f"Docker's engine does not answer: {text[-300:]}")
        raise DockerError(f"there is no {IMAGE} image on this PC: "
                          "docker_build_image first")

    # ---- the containers -----------------------------------------------
    @staticmethod
    def _name(name):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", name):
            raise DockerError(f"{name!r} cannot name a container: letters, digits, "
                              "'-', '_' and '.', starting with a letter or a digit")
        return name

    def _ours(self, name):
        name = self._name(name)
        for row in self._containers():
            if row["name"] == name:
                return row
        raise DockerError(f"no ZX Next Unite container is named {name!r} "
                          "(docker_status lists them)")

    def _tail(self, name, lines):
        return self._run(["logs", "--tail", str(lines), name], 30)[1].splitlines()

    def start(self, name=DEFAULT_NAME, servers=tuple(SWITCHES), bridge_port=80,
              nextsync_port=2048, bearer_token="", itchio_api_key="",
              keep_running=False, auto_update=True):
        """Start a container with those servers; how it is doing. With
        `auto_update` it first updates the app in it, when GitHub has a newer
        release (docker/update.py)."""
        name = self._name(name)
        unknown = [s for s in servers if s not in SWITCHES]
        if unknown or not servers:
            raise DockerError(f"servers: one or more of {', '.join(SWITCHES)}"
                              + (f" (not {', '.join(unknown)})" if unknown else ""))
        http = "http" in servers and bridge_port
        ports = ((["-p", f"{bridge_port}:80"] if http else [])
                 + (["-p", f"{nextsync_port}:2048"]
                    if "nextsync" in servers and nextsync_port else []))
        # "=": a value may start with a dash.
        secrets = [s for s in (bearer_token, itchio_api_key) if s]
        switches = (["-headless"] + ([] if auto_update else ["-noautoupdate"])
                    + [SWITCHES[s] for s in SWITCHES if s in servers]
                    + ([f"-httpserverbearertoken={bearer_token}"] if bearer_token else [])
                    + ([f"-itchioapikey={itchio_api_key}"] if itchio_api_key else []))

        def told(text):
            for secret in secrets:
                text = text.replace(secret, "***")
            return text

        with self._lock:
            self._image_or_raise()
            if self._run(["container", "inspect", name], 30)[0] == 0:
                raise DockerError(
                    f"a container named {name!r} exists: docker_stop it with "
                    "remove=true first (its settings and downloads are kept), "
                    "or give another name")
            code, out = self._run(
                ["run", "-d", "--pull", "never", "--name", name,
                 *(["--restart", "unless-stopped"] if keep_running else []),
                 *ports, "-v", f"{name}-data:/data", IMAGE, *switches], 120)
            if code:
                # docker run leaves the container it could not start.
                self._run(["rm", "-f", name], 60)
                raise DockerError("the container did not start: " + told(out)[-600:])
            end, answers, came_up = time.monotonic() + START_WAIT, False, False
            while True:
                state = self._run(["container", "inspect", "--format",
                                   "{{.State.Status}}", name], 30)[1]
                log = [told(line) for line in self._tail(name, 40)]
                up = not http or any("HTTP bridge listening" in line for line in log)
                if up and not came_up:
                    # A port that is not reached by now will not be.
                    came_up, end = True, time.monotonic() + min(START_WAIT, 8)
                answers = bool(http and up and self._answers(bridge_port))
                if (state != "running" or (up and (answers or not http))
                        or time.monotonic() >= end):
                    break
                time.sleep(1)
        if state != "running":
            raise DockerError(f"the container {name!r} stopped at once ({state}): "
                              + " | ".join(log[-8:]))
        out = {"name": name, "image": IMAGE, "state": state, "servers": list(servers),
               "bridge": None, "log": log[-8:]}
        if http:
            out["bridge"] = {"port": bridge_port, "token_required": bool(bearer_token),
                             "answers_on_this_pc": answers}
            if not answers:
                out["bridge"]["why_not"] = (
                    "the container runs, but its port is not reached from this PC "
                    f"(127.0.0.1:{bridge_port}): on Windows, look at WSL's "
                    "networkingMode in %USERPROFILE%\\.wslconfig - with "
                    "'mirrored' a container's ports may not reach Windows")
        if "mcp" in servers:
            out["mcp"] = (f"claude mcp add {name} -- docker exec -i {name} "
                          "zx-next-unite-mcp")
        return out

    def stop(self, name=DEFAULT_NAME, remove=False):
        with self._lock:
            row = self._ours(name)
            if row["state"] in ("running", "paused", "restarting"):
                # It tells the Nexts connected to it to leave: give it time.
                code, out = self._run(["stop", "-t", "20", name], 90)
                if code:
                    raise DockerError(out or f"{name!r} could not be stopped")
            if remove:
                code, out = self._run(["rm", name], 60)
                if code:
                    raise DockerError(out or f"{name!r} could not be removed")
        return {"name": name, "stopped": True, "removed": bool(remove)}

    def logs(self, name=DEFAULT_NAME, lines=50):
        self._ours(name)
        return {"name": name, "lines": self._tail(name, lines)}
