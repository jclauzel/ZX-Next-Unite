# -*- coding: utf-8 -*-
"""`zx-next-unite.py -headless` and the server switches: the real app, started
with no window in a folder of its own, asked over HTTP what it serves."""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILURES = []


def check(label, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + label
          + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


def free_port():
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def taken(port):
    """Is something listening on this port of this PC (Julien's own app)?"""
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def until(fn, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.2)
    return False


def ask(url, body=None, **headers):
    """(the HTTP status, the text); (0, "") when nobody answers."""
    if body is not None:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers), timeout=10) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except OSError:
        return 0, ""


def source(function):
    """A function of zxnu_main, which no test can import: it starts the app."""
    with open(os.path.join(REPO, "zxnu_main.py"), encoding="utf-8") as f:
        return re.search(rf"^def {function}\(.*?(?=^\S|\Z)", f.read(), re.S | re.M).group(0)


class App:
    """The app started with `switches`, its settings a file of its own."""

    def __init__(self, *switches, **settings):
        self.web, self.mcp = free_port(), free_port()
        self.home = tempfile.mkdtemp(prefix="zxnu_headless_")
        settings = {"nextsync_http_port": self.web, "mcp_port": self.mcp,
                    "wizard_enabled": "false", "zxnu_update_check": "false",
                    **settings}
        with open(os.path.join(self.home, "hdfg.cfg"), "w", encoding="utf-8") as f:
            f.writelines(f"{k}={v}\n" for k, v in settings.items())
        self.out = os.path.join(self.home, "out.txt")
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        env["ZX_NEXT_UNITE_HOME"] = self.home
        with open(self.out, "wb") as f:
            self.proc = subprocess.Popen(
                [sys.executable, os.path.join(REPO, "zx-next-unite.py"), *switches],
                stdout=f, stderr=subprocess.STDOUT, env=env, cwd=self.home)

    def text(self):
        with open(self.out, encoding="utf-8", errors="replace") as f:
            return f.read()

    def settings(self):
        with open(os.path.join(self.home, "hdfg.cfg"), encoding="utf-8") as f:
            return dict(line.rstrip("\n").split("=", 1) for line in f if "=" in line)

    def bridge(self, path="/u/hello"):
        return ask(f"http://127.0.0.1:{self.web}{path}")[1]

    def bridge_status(self, token=None):
        headers = {"ZXNEXTUNITE-BRIDGE-TOKEN": token} if token else {}
        return ask(f"http://127.0.0.1:{self.web}/u/hello", **headers)[0]

    def mcp_tools(self):
        reply = ask(f"http://127.0.0.1:{self.mcp}/mcp", json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode())[1]
        return len(json.loads(reply)["result"]["tools"]) if reply else 0

    def mcp_call(self, name, **arguments):
        reply = ask(f"http://127.0.0.1:{self.mcp}/mcp", json.dumps(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": name, "arguments": arguments}}).encode())[1]
        return reply

    def end(self):
        """SIGTERM where there is one (the exit code), else a kill (None)."""
        if self.proc.poll() is None and sys.platform != "win32":
            self.proc.send_signal(signal.SIGTERM)
            try:
                return self.proc.wait(20)
            except subprocess.TimeoutExpired:
                pass
        code = self.proc.poll()
        if code is None:
            self.proc.kill()
            self.proc.wait()
        return code


def test_all_servers():
    print("\n== -headless -allservers ==")
    own_app = taken(2048)      # a NextSync server runs on this PC already
    app = App("-headless", "-allservers", nextsync_http_token="fromthefile", nextsync_http_token_enabled="true")
    try:
        check("the HTTP bridge is up", until(lambda: app.bridge().startswith("OK unite-browser"), 60), app.text()[-800:])
        check("...and asks for no token, none being given, whatever hdfg.cfg says", app.bridge_status() == 200)
        check("the MCP server is up, with its tools", until(lambda: app.mcp_tools() > 40, 20), app.mcp_tools())
        check("a tool that reads the window answers", "nextsync" in app.mcp_call("app_status"))
        if own_app:
            print("SKIP  the NextSync listener (port 2048 is in use on this PC)")
        else:
            check("the NextSync listener is up", until(lambda: "listening: yes" in app.bridge("/status"), 20),
                  app.bridge("/status"))
        check("the console is on the terminal", "HTTP bridge" in app.text(), app.text()[-400:])
        check("still running", app.proc.poll() is None)
    finally:
        code = app.end()
    if sys.platform != "win32":
        check("SIGTERM ends it, code 0", code == 0, (code, app.text()[-400:]))
        saved = app.settings()
        check("the saved settings do not say to start them next time",
              all(saved.get(k, "").lower() not in ("true", "1") for k in (
                  "nextsync_http_bridge", "mcp_server", "nextsync_re_autostart")), saved)


def test_one_server():
    print("\n== -httpserver and a token, over an hdfg.cfg that says the opposite ==")
    app = App("-headless", "--httpserver", "-httpserverbearertoken", "fromtheline",
              nextsync_http_bridge="false", mcp_server="true", nextsync_re_autostart="true",
              nextsync_http_token="fromthefile", nextsync_http_token_enabled="false")
    try:
        check("the HTTP bridge is up, and asks for a token", until(lambda: app.bridge_status() == 401, 60), app.text()[-800:])
        check("the command line's token opens it", app.bridge_status("fromtheline") == 200)
        check("hdfg.cfg's does not", app.bridge_status("fromthefile") == 401)
        time.sleep(2)
        check("the servers not named are not started", app.mcp_tools() == 0
              and "waiting for '.sync5'" not in app.text(), app.text()[-800:])
        check("the token is not on the console", "fromtheline" not in app.text())
    finally:
        app.end()
    if sys.platform != "win32":        # ended by SIGTERM: hdfg.cfg was saved
        saved = app.settings()
        check("hdfg.cfg is saved with what it held",
              [saved.get(k) for k in ("nextsync_http_bridge", "mcp_server", "nextsync_re_autostart",
                                      "nextsync_http_token", "nextsync_http_token_enabled")]
              == ["false", "true", "true", "fromthefile", "false"], saved)


def test_the_command_line():
    print("\n== the switches, read ==")

    def read(*argv):
        names = {"sys": type(sys)("sys"), "os": type(sys)("os"), "_ZXNU_HEADLESS": False,
                 "_ZXNU_SETTINGS_BY_SWITCH": {}, "_ZXNU_START_RE_LISTENER": False,
                 **{n: n for n in ("SETTING_NEXTSYNC_RE_AUTOSTART", "SETTING_NEXTSYNC_HTTP_BRIDGE", "SETTING_MCP_SERVER",
                                   "SETTING_NEXTSYNC_HTTP_TOKEN", "SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED", "SETTING_ITCHIO_API_KEY")}}
        names["sys"].argv, names["sys"].exit, names["os"].environ = ["app", *argv], sys.exit, {}
        exec(source("_zxnu_parse_headless_args"), names)
        try:
            names["_zxnu_parse_headless_args"]()
        except SystemExit as e:
            return str(e)
        return (names["_ZXNU_SETTINGS_BY_SWITCH"], names["sys"].argv[1:], names["_ZXNU_HEADLESS"], names["_ZXNU_START_RE_LISTENER"])

    def servers(bridge, mcp, listener, **token):
        return {"SETTING_NEXTSYNC_HTTP_BRIDGE": bridge, "SETTING_MCP_SERVER": mcp, "SETTING_NEXTSYNC_RE_AUTOSTART": listener,
                **({"SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED": "false"} if bridge == "true" else {}), **token}
    check("no switch: nothing is overridden", read("-style", "fusion") == ({}, ["-style", "fusion"], False, False), read("-style", "fusion"))
    check("-headless alone leaves the servers to hdfg.cfg", read("-headless") == ({}, [], True, False))
    check("-allservers", read("--allservers") == (servers("true", "true", "true"), [], False, True), read("--allservers"))
    check("one server decides for all three", read("-mcpserver")[0] == servers("false", "true", "false"))
    for given in (("-itchioapikey", "abc"), ("-itchioapikey=abc",), ("--itchioapikey", "abc")):
        check(" ".join(given), read(*given) == ({"SETTING_ITCHIO_API_KEY": "abc"}, [], False, False), read(*given))
    check("-httpserver: no token is required, unless one is given", read("-httpserver")[0] == servers("true", "false", "false")
          and read("-httpserverbearertoken", "abc", "-httpserver")[0] == servers(
              "true", "false", "false", SETTING_NEXTSYNC_HTTP_TOKEN="abc", SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED="true"))
    check("a token is required as soon as it is given", read("-httpserverbearertoken=x=y")[0]
          == {"SETTING_NEXTSYNC_HTTP_TOKEN": "x=y", "SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED": "true"})
    for given in (("-httpserverbearertoken",), ("-httpserverbearertoken", ""), ("-httpserverbearertoken=",),
                  ("-httpserverbearertoken", "-headless")):
        check(f"{given}: refused, never an open bridge", read(*given) == "-httpserverbearertoken needs a value", read(*given))


def test_no_question_is_left_waiting():
    """The real function, on an app and consoles of its own."""
    print("\n== nothing asks a question nobody sees ==")
    code = (
        "import os; os.environ['QT_QPA_PLATFORM'] = 'offscreen'\n"
        "import logging, sys\n"
        "from PySide6.QtCore import QTimer\n"
        "from PySide6.QtWidgets import QApplication, QListWidget, QListWidgetItem, QMessageBox\n"
        "logging.basicConfig(level=logging.INFO, stream=sys.stdout)\n"
        + source("_zxnu_go_headless") +
        "app = QApplication([])\n"
        "class W: nextsync_log, listWidgetLog = QListWidget(), QListWidget()\n"
        "_zxnu_go_headless(app, W)\n"
        "box = QMessageBox(); box.setText('update\\nnow?'); yes = box.addButton('Yes', QMessageBox.AcceptRole)\n"
        "box.exec()\n"
        "print('CLICKED', box.clickedButton() is yes)\n"
        "print('QUESTION', QMessageBox.question(None, 't', 'sure?', QMessageBox.Yes | QMessageBox.No) == QMessageBox.Yes)\n"
        "[W.nextsync_log.insertItem(0, QListWidgetItem('line %d' % i)) for i in range(1500)]\n"
        "app.processEvents(); app.processEvents()\n"
        "print('KEPT', W.nextsync_log.count(), W.nextsync_log.item(0).text())\n")
    try:
        got = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        check("no question waits", False, "it did")
        return
    out = got.stdout
    check("a message box answers by itself, and not yes", "CLICKED False" in out and "QUESTION False" in out, out[-400:] + got.stderr[-400:])
    check("...and is logged", "answered No to: update now?" in out and "answered No to: sure?" in out, out[-400:])
    check("the console is mirrored, and kept to its newest thousand lines",
          "INFO:root:line 1499" in out and "KEPT 1000 line 1499" in out, out[-200:])


if __name__ == "__main__":
    test_the_command_line()
    test_no_question_is_left_waiting()
    test_one_server()
    test_all_servers()
    print("\nFAILURES: " + ", ".join(FAILURES) if FAILURES else "\nALL PASSED")
    sys.exit(1 if FAILURES else 0)
