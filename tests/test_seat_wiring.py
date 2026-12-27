"""One operation per seated Next (9.8.4): the pane wiring and the glue.

The Remote Explorer keeps an operation per seated Next and shows its progress
in a panel of the Next pane, so the user can switch to another Next while one
works. The worker's half is pinned by test_seat_work.py and the widget's by
test_session_ops.py; this file pins what joins them:

  * zxnu_nextsync_pane connects the worker's ONE seat signal to the widget's
    one slot, and no longer connects the widget's per-command slots to the
    legacy signals (a report would be handled twice); connected / disconnected
    / peers still reach the widget, and every consumer that is not the widget
    is still on its legacy signal.
  * the three per-seat hooks handed to the widget (detach, drain_to,
    cancel_transfer_for): the real closures, taken out of the builder by AST,
    read the right key of host._re_control, answer None / 0 / False when the
    worker installed nothing or the server is not running, and never raise.
  * Stop drains every seat's own queue BEFORE it queues the goodbye.
  * the sidebar's activity getter asks for an operation on ANY Next.
  * closing the window under a running operation asks first - and only for
    a close the person made on a visible window; a No leaves everything
    untouched.
  * stopping the server under a running operation asks first too, at the
    user's two doors (the Start / Stop button, the SD Card tab's menu entry):
    host._re_confirm_stop and both callers, the real closures on fake hosts.
  * the six new texts are in all six catalogs, and so are the stop question
    and the send picker's "is busy" text.

Headless; runs in CI.
"""
import ast
import os
import queue
import re
import string
import sys
import textwrap
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import zxnu_i18n  # noqa: E402
import zxnu_workers  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name
          + ((" - " + ascii(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def src(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
        return fh.read()


def functions(source, names):
    """{name: dedented RAW source} of the named functions, wherever they are
    nested. Raw source, never ast.unparse: its output differs between Python
    versions."""
    found = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            found.setdefault(node.name, []).append(
                textwrap.dedent(ast.get_source_segment(source, node)))
    return found


PANE = src("zxnu_nextsync_pane.py")
MAIN = src("zxnu_main.py")
RETRO = src("zxnu_retro_ui.py")

# The reports that ride seat_event, as the design lists them. The worker's
# own set must be this one: a name it envelopes that the pane still connected
# would be handled twice, a name it does not would never reach the widget.
SEAT_EVENTS = {"listing", "ls_failed", "got", "put_done", "op_done",
               "os_protected", "invalid_drive", "next_aborted",
               "xfer_progress", "drives", "free_space", "ident", "seat_ident",
               "fsize", "op_progress", "marked", "error"}

# ---- the wiring -------------------------------------------------------------
print("== the pane wires the seat signal ==")
check("the worker's signals carry seat_event",
      hasattr(zxnu_workers.RemoteExplorerSignals, "seat_event"))
check("the worker envelopes exactly the reports the pane stopped connecting",
      set(getattr(zxnu_workers, "RE_SEAT_EVENT_NAMES", ())) == SEAT_EVENTS,
      sorted(set(getattr(zxnu_workers, "RE_SEAT_EVENT_NAMES", ()))
             ^ SEAT_EVENTS))

start = functions(PANE, {"_nextsync_start_listen_server"})
check("one _nextsync_start_listen_server",
      len(start.get("_nextsync_start_listen_server", ())) == 1)
START = start["_nextsync_start_listen_server"][0]

# Every host._re_sig.<signal>.connect(<receiver>, ...) of the start function.
connections = []
for node in ast.walk(ast.parse(START)):
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "connect"
            and isinstance(node.func.value, ast.Attribute)
            and ast.get_source_segment(START, node.func.value.value)
            == "host._re_sig"):
        connections.append((
            node.func.value.attr,
            " ".join(ast.get_source_segment(START, node.args[0]).split()),
            [ast.get_source_segment(START, a) for a in node.args[1:]]))


def receivers(signal):
    return [r for s, r, _x in connections if s == signal]


check("the literal the other suites look for",
      "seat_event.connect(widget.on_seat_event)" in PANE)
check("seat_event has ONE consumer, the widget's slot",
      receivers("seat_event") == ["widget.on_seat_event"],
      receivers("seat_event"))
to_widget = sorted((s, r) for s, r, _x in connections
                   if r.startswith("widget."))
check("the widget is connected to connected, disconnected, peers and "
      "seat_event - and to nothing else",
      to_widget == [("connected", "widget.on_connected"),
                    ("disconnected", "widget.on_disconnected"),
                    ("peers", "widget.on_peers"),
                    ("seat_event", "widget.on_seat_event")],
      to_widget)
for name in sorted(SEAT_EVENTS):
    check("no legacy connection of %s to the widget" % name,
          not re.search(r"\b%s\s*\.\s*connect\(\s*widget\." % name, PANE))
check("the three roster signals are not enveloped (they stay legacy)",
      not ({"connected", "disconnected", "peers"} & SEAT_EVENTS))

print("== every other consumer stays on its legacy signal ==")


def has(signal, *needles, extra=None):
    for s, r, x in connections:
        if s == signal and all(n in r for n in needles):
            if extra is None or extra in x:
                return True
    return False


check("connected: the had-a-connection flag",
      has("connected", "lambda", "_re_had_connection"))
check("connected: the session toast",
      has("connected", "_re_notify_session_toast(True)"))
check("connected: the bridge state, on the worker thread",
      has("connected", "_bst.update(connected=True)",
          extra="Qt.DirectConnection"))
check("disconnected: the pane's server state",
      has("disconnected", "_nextsync_on_re_disconnected"))
check("disconnected: the session toast",
      has("disconnected", "_re_notify_session_toast(False)"))
check("disconnected: the bridge state, on the worker thread",
      has("disconnected", "_bst.update(connected=False",
          extra="Qt.DirectConnection"))
check("drives: the bridge state, on the worker thread",
      has("drives", "_bst.update(current=", extra="Qt.DirectConnection"))
check("drives has no other consumer", len(receivers("drives")) == 1,
      receivers("drives"))
check("dot_update: the verdict toast",
      receivers("dot_update") == ["_nextsync_on_dot_update"])
check("put_verify_failed: the red line and toast",
      receivers("put_verify_failed") == ["_nextsync_on_put_verify_failed"])
check("port_in_use", receivers("port_in_use") == ["_nextsync_on_re_port_in_use"])
check("peers: the bridge forgets its idents",
      has("peers", "lambda", "_re_bridge_forget_idents()"))
check("log: the console",
      len(receivers("log")) == 1
      and has("log", "lambda", "add_nextsync_log_window"))
check("error: the console, and only the console",
      len(receivers("error")) == 1
      and has("error", "lambda", 'add_nextsync_log_window("Remote explorer: "'))
legacy_left = sorted({s for s, _r, _x in connections} & SEAT_EVENTS)
check("of the enveloped reports only drives and error keep a legacy "
      "consumer (the bridge state, the console)",
      legacy_left == ["drives", "error"], legacy_left)

# ---- the widget gets the three hooks ----------------------------------------
print("== the hooks handed to the widget ==")
kw = {}
for node in ast.walk(ast.parse(PANE)):
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "RemoteExplorerWidget"):
        for k in node.keywords:
            kw[k.arg] = ast.get_source_segment(PANE, k.value)
check("detach=_re_detach", kw.get("detach") == "_re_detach", kw.get("detach"))
check("drain_to=_re_drain_seat", kw.get("drain_to") == "_re_drain_seat",
      kw.get("drain_to"))
check("cancel_transfer_for=_re_cancel_xfer_for",
      kw.get("cancel_transfer_for") == "_re_cancel_xfer_for",
      kw.get("cancel_transfer_for"))
check("the zero-argument cancel hook and the shared drain are kept",
      kw.get("cancel_transfer") == "_re_cancel_xfer"
      and kw.get("drain") == "_re_drain"
      and "cancel_transfer=_re_cancel_xfer" in PANE
      and "host._re_control.get('cancel_xfer')" in PANE)

HOOKS = ("_re_detach", "_re_drain_seat", "_re_cancel_xfer_for",
         "_re_cancel_xfer", "_re_drain")
hook_src = functions(PANE, set(HOOKS))
check("each hook is defined once in the builder",
      all(len(hook_src.get(n, ())) == 1 for n in HOOKS),
      {n: len(hook_src.get(n, ())) for n in HOOKS})


class Control(dict):
    """host._re_control, noting which keys are asked for."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.asked = []

    def get(self, key, default=None):
        self.asked.append(key)
        return super().get(key, default)


class Logging:
    def __init__(self):
        self.lines = []

    def exception(self, msg, *args):
        self.lines.append(msg % args if args else msg)


class Host:
    def __init__(self, control=None, running=True):
        self._re_control = Control(control or {})
        self._re_running = running
        self._re_queue = None


def hooks(host):
    env = {"host": host, "logging": Logging()}
    for n in HOOKS:
        exec(hook_src[n][0], env)
    return env


print("== the hooks: nothing installed, or no server ==")
h = Host({})
env = hooks(h)
check("detach: None with an empty control dict",
      env["_re_detach"](1, 2) is None and env["_re_detach"](1) is None)
check("detach reads 'bench_work'", h._re_control.asked == ["bench_work"] * 2,
      h._re_control.asked)
del h._re_control.asked[:]
got = env["_re_drain_seat"](1)
check("drain_to: 0 with an empty control dict", got == 0 and got is not None
      and not isinstance(got, bool), got)
check("drain_to(None): 0 too", env["_re_drain_seat"](None) == 0)
check("drain_to reads 'drain_seat'", h._re_control.asked == ["drain_seat"] * 2,
      h._re_control.asked)
del h._re_control.asked[:]
check("cancel_transfer_for: False with an empty control dict",
      env["_re_cancel_xfer_for"](1) is False)
check("cancel_transfer_for reads 'cancel_xfer'",
      h._re_control.asked == ["cancel_xfer"], h._re_control.asked)
check("nothing was logged: an absent function is no failure",
      env["logging"].lines == [])

calls = []


def control(bench=3, drained=2, cancelled=True):
    return {
        "bench_work": lambda *a: calls.append(("bench_work",) + a) or bench,
        "drain_seat": lambda *a: calls.append(("drain_seat",) + a) or drained,
        "cancel_xfer": lambda *a: calls.append(("cancel_xfer",) + a)
        or cancelled,
    }


h = Host(control(), running=False)
env = hooks(h)
check("a stopped server: None / 0 / False",
      env["_re_detach"](1, 2) is None and env["_re_drain_seat"](1) == 0
      and env["_re_cancel_xfer_for"](1) is False
      and env["_re_cancel_xfer"]() is False)
check("...and the worker's functions are not called", calls == [], calls)

print("== the hooks: a running server ==")
h = Host(control())
env = hooks(h)
check("detach(sid, to_sid) answers what the worker moved",
      env["_re_detach"](1, 2) == 3 and calls == [("bench_work", 1, 2)], calls)
del calls[:]
check("detach(sid): no baton change asked (to_sid None)",
      env["_re_detach"](4) == 3 and calls == [("bench_work", 4, None)], calls)
del calls[:]
check("drain_to(sid) answers how many were dropped",
      env["_re_drain_seat"](2) == 2 and calls == [("drain_seat", 2)], calls)
del calls[:]
check("cancel_transfer_for(sid) names its seat",
      env["_re_cancel_xfer_for"](2) is True
      and calls == [("cancel_xfer", 2)], calls)
del calls[:]
check("the zero-argument cancel still takes no seat (every pane transfer, "
      "as before)",
      env["_re_cancel_xfer"]() is True and calls == [("cancel_xfer",)], calls)
del calls[:]

# 0 commands moved is a SUCCESS (the whole batch was already handed out): the
# widget tells "could not" by None alone.
env = hooks(Host(control(bench=0, drained=0, cancelled=False)))
got = env["_re_detach"](1, 2)
check("detach: 0 moved is 0, not None", got == 0 and got is not None, got)
env = hooks(Host(control(bench=None, drained=None, cancelled=None)))
check("detach: the worker's None (a seat that left) is None",
      env["_re_detach"](9, 2) is None)
check("drain_to: a worker's None counts as 0",
      env["_re_drain_seat"](9) == 0)
check("cancel_transfer_for: a worker's None is False",
      env["_re_cancel_xfer_for"](9) is False)
del calls[:]


def boom(*_a):
    raise RuntimeError("worker gone")


env = hooks(Host({"bench_work": boom, "drain_seat": boom,
                  "cancel_xfer": boom}))
try:
    got = (env["_re_detach"](1, 2), env["_re_drain_seat"](1),
           env["_re_cancel_xfer_for"](1))
except Exception as exc:                                     # noqa: BLE001
    got = exc
check("a function that raises: None / 0 / False, never an exception",
      got == (None, 0, False) and got[2] is False, got)
check("...and each failure is logged", len(env["logging"].lines) == 3,
      env["logging"].lines)

# ---- Stop drains the seats before the goodbye ------------------------------
print("== Stop: every seat's own queue, then the quit ==")
stop_src = functions(PANE, {"_nextsync_stop_listen_server"})
check("one _nextsync_stop_listen_server",
      len(stop_src.get("_nextsync_stop_listen_server", ())) == 1)
STOP = stop_src["_nextsync_stop_listen_server"][0]
check("the stop drains the shared queue, then the seats, then says goodbye",
      0 < STOP.find("_re_drain()") < STOP.find("_re_drain_seat(None)")
      < STOP.find('q.put(("quit",))'))


class Label:
    def setVisible(self, _on):
        pass


class Widget:
    _connected = False


def run_stop(ctrl, queued=()):
    """The real stop function against a fake host; returns (events, queue
    contents, host)."""
    events = []

    class Q(queue.Queue):
        def put(self, item, *a, **k):
            events.append(("put", item))
            return super().put(item, *a, **k)

    host = Host(ctrl)
    q = Q()
    for c in queued:
        queue.Queue.put(q, c)
    host._re_queue = q
    host._re_thread = None
    host._re_stop = threading.Event()
    host._re_sig = object()
    host._re_widget = Widget()
    host.nextsync_re_play_label = Label()
    env = hooks(host)
    env.update(_re_stop_play_pulse=lambda: None,
               _re_update_start_button=lambda: events.append(("button",)))
    seat_fn = ctrl.get("drain_seat")
    if seat_fn is not None:
        host._re_control["drain_seat"] = (
            lambda sid: events.append(("drain_seat", sid, q.qsize()))
            or seat_fn(sid))
    exec(STOP, env)
    env["_nextsync_stop_listen_server"]()
    left = []
    while True:
        try:
            left.append(queue.Queue.get_nowait(q))
        except queue.Empty:
            break
    return events, left, host, env


events, left, host, env = run_stop(
    {"drain_seat": lambda sid: 4},
    queued=[("put", "a", "b"), ("put", "c", "d")])
check("the seats are drained - all of them (None) - once the shared queue "
      "is empty, and before the quit is queued",
      events[:2] == [("drain_seat", None, 0), ("put", ("quit",))], events)
check("the quit is the only command left for the Next",
      left == [("quit",)], left)
check("the server is recorded as stopped",
      host._re_running is False and host._re_queue is None
      and host._re_sig is None and host._re_thread is None)

events, left, host, env = run_stop({})
check("a worker that installed no drain_seat: the goodbye is still queued",
      events[:1] == [("put", ("quit",))] and left == [("quit",)], events)

events, left, host, env = run_stop({"drain_seat": boom})
check("a drain_seat that raises: the goodbye is still queued",
      ("put", ("quit",)) in events and left == [("quit",)], events)
check("...and the failure is logged, not swallowed",
      any("drain_seat" in line for line in env["logging"].lines),
      env["logging"].lines)

# ---- the sidebar's activity ------------------------------------------------
print("== the sidebar asks for an operation on any Next ==")
side = functions(RETRO, {"_sidebar_sync_activity"})
check("one _sidebar_sync_activity",
      len(side.get("_sidebar_sync_activity", ())) == 1)
SIDE = side["_sidebar_sync_activity"][0]
check("it asks any_op_active", "any_op_active" in SIDE)


class SideHost:
    _nextsync_thread = None
    _nextsync_transfer_active = False

    def __init__(self, widget, running=True):
        self._re_widget = widget
        self._re_running = running


def activity(widget, running=True):
    env = {"host": SideHost(widget, running)}
    exec(SIDE, env)
    return env["_sidebar_sync_activity"]()


class AnyOp:
    _op_active = False        # the Next on show is idle...

    def __init__(self, busy):
        self.busy = busy

    def any_op_active(self):
        if isinstance(self.busy, Exception):
            raise self.busy
        return self.busy


class OldWidget:
    def __init__(self, busy):
        self._op_active = busy


check("another Next works while the one on show is idle: transferring",
      activity(AnyOp(True)) == (True, True))
check("no Next works: running, not transferring",
      activity(AnyOp(False)) == (True, False))
check("a widget without the method: its own _op_active",
      activity(OldWidget(True)) == (True, True)
      and activity(OldWidget(False)) == (True, False))
check("no widget yet", activity(None) == (True, False))
check("a getter that raises never breaks the sidebar's timer",
      activity(AnyOp(RuntimeError("deleted"))) == (True, False))
check("no server: nothing to show, whatever the widget says",
      activity(AnyOp(True), running=False) == (False, False))

# ---- closing the window under a running operation ---------------------------
print("== closing the window while a Next works ==")
TITLE = "Transfer in progress"
TEXT = ("A transfer with a Next is still running. Close ZX Next Unite "
        "anyway? The transfer will be stopped.")
close_src = functions(MAIN, {"_mainwindow_close_needs_transfer_question",
                             "_mainwindow_close_event"})
check("both close functions exist in zxnu_main",
      all(len(close_src.get(n, ())) == 1 for n in
          ("_mainwindow_close_needs_transfer_question",
           "_mainwindow_close_event")))
CLOSE = close_src["_mainwindow_close_event"][0]
check("the question comes before the configuration is saved",
      0 < CLOSE.find("_mainwindow_close_needs_transfer_question(")
      < CLOSE.find("event.ignore()") < CLOSE.find("_save_configuration_file"))
check("MainWindow.closeEvent is that function",
      "MainWindow.closeEvent = _mainwindow_close_event" in MAIN)


class Buttons(str):
    def __or__(self, other):
        return Buttons(self + "|" + other)


class Box:
    """QMessageBox, scripted."""
    Yes, No = Buttons("yes"), Buttons("no")
    answer = No
    asked = []

    @classmethod
    def question(cls, parent, title, text, buttons, default):
        cls.asked.append((parent, title, text, buttons, default))
        return cls.answer


class Event:
    def __init__(self, spontaneous=True):
        self._spontaneous = spontaneous
        self.ignored = False

    def spontaneous(self):
        return self._spontaneous

    def ignore(self):
        self.ignored = True


class BaseWindow:
    def closeEvent(self, event):
        self.closed.append(event)


def window(widget="none", visible=True):
    env = {"QMessageBox": Box, "ui_tr_now": lambda s: s,
           "logging": Logging()}
    exec(close_src["_mainwindow_close_needs_transfer_question"][0], env)
    exec(CLOSE, env)

    class MainWindow(BaseWindow):
        closeEvent = env["_mainwindow_close_event"]

        def __init__(self):
            self.closed = []
            self.saves = 0
            if widget != "none":
                self._re_widget = widget

        def isVisible(self):
            if isinstance(visible, Exception):
                raise visible
            return visible

        def _save_configuration_file(self):
            self.saves += 1

    env["MainWindow"] = MainWindow
    return MainWindow(), env


def close(win, spontaneous=True, answer="no"):
    del Box.asked[:]
    Box.answer = Buttons(answer)
    ev = Event(spontaneous)
    win.closeEvent(ev)
    return ev


win, env = window(AnyOp(True))
ev = close(win, answer="no")
check("a Next works and the person closes the window: asked once",
      len(Box.asked) == 1, Box.asked)
check("...with the catalogued title and text, No by default",
      Box.asked and Box.asked[0][1:] == (TITLE, TEXT, "yes|no", "no"),
      Box.asked)
check("No: the close is ignored", ev.ignored)
check("No: nothing was saved and nothing torn down",
      win.saves == 0 and win.closed == [])
ev = close(win, answer="yes")
check("Yes: the window closes as it always did (saved, then closed)",
      not ev.ignored and win.saves == 1 and win.closed == [ev])

win, env = window(AnyOp(True))
ev = close(win, spontaneous=False)
check("a close the app makes itself (Ctrl-C, the self-updater's restart, a "
      "test) is never questioned",
      Box.asked == [] and not ev.ignored and win.saves == 1
      and win.closed == [ev])
win, env = window(AnyOp(True), visible=False)
ev = close(win)
check("a window nobody sees (-headless) is never questioned",
      Box.asked == [] and not ev.ignored and win.closed == [ev])
win, env = window(AnyOp(False))
ev = close(win)
check("no operation running: no question",
      Box.asked == [] and not ev.ignored and win.closed == [ev])
for label, widget in (("no Remote Explorer built yet", None),
                      ("no _re_widget attribute at all", "none"),
                      ("a widget without any_op_active", OldWidget(True))):
    win, env = window(widget)
    ev = close(win)
    check(label + ": no question",
          Box.asked == [] and not ev.ignored and win.closed == [ev])
win, env = window(AnyOp(RuntimeError("deleted")))
ev = close(win)
check("a widget that raises never makes the window impossible to close",
      Box.asked == [] and not ev.ignored and win.closed == [ev]
      and len(env["logging"].lines) == 1)

# The premise, on real Qt: a close the program makes is NOT spontaneous.
# (That the title bar's X IS was measured on the Windows platform plugin by
# posting WM_CLOSE to a window: True, against False for close() and for
# QApplication.quit(). No window system delivers one offscreen.)
from PySide6.QtWidgets import QApplication, QMainWindow  # noqa: E402

app = QApplication.instance() or QApplication([])
seen = []


class Probe(QMainWindow):
    def closeEvent(self, event):
        seen.append(event.spontaneous())
        event.accept()


probe = Probe()
probe.show()
probe.close()
check("Qt: QWidget.close() delivers a close event that is not spontaneous",
      seen == [False], seen)

# ---- stopping the server under a running operation --------------------------
print("== Stop while a Next works ==")
STOP_TEXT = ("A transfer with a Next is still running. Stop the Remote "
             "Explorer server anyway? The transfer will be stopped.")
SDOPS = src("zxnu_sdcard_ops.py")
stop_q = functions(PANE, {"_re_confirm_stop",
                          "_nextsync_re_start_button_clicked"})
check("both stop-question functions exist once in the pane",
      all(len(stop_q.get(n, ())) == 1 for n in
          ("_re_confirm_stop", "_nextsync_re_start_button_clicked")))
CONFIRM = stop_q["_re_confirm_stop"][0]
CLICKED = stop_q["_nextsync_re_start_button_clicked"][0]
check("the question is the host's: host._re_confirm_stop",
      "host._re_confirm_stop = _re_confirm_stop" in PANE)
Box.StandardButton = Box        # the pane spells QMessageBox.StandardButton.Yes


class StopHost:
    def __init__(self, widget="none", running=True):
        if widget != "none":
            self._re_widget = widget
        self._re_running = running
        self.toggles = 0
        self.stops = 0

    def _nextsync_re_toggle_server(self):
        self.toggles += 1

    def _nextsync_stop_listen_server_fn(self):
        self.stops += 1


def stop_env(widget="none", running=True, answer="no"):
    host_ = StopHost(widget, running)
    env_ = {"host": host_, "QMessageBox": Box, "ui_tr_now": lambda s: s}
    exec(CONFIRM, env_)
    exec(CLICKED, env_)
    host_._re_confirm_stop = env_["_re_confirm_stop"]
    del Box.asked[:]
    Box.answer = Buttons(answer)
    return host_, env_


for label, widget in (("no Remote Explorer built yet", None),
                      ("no _re_widget attribute at all", "none"),
                      ("no operation running", AnyOp(False)),
                      ("a widget without any_op_active", OldWidget(True)),
                      ("a widget that raises", AnyOp(RuntimeError("deleted")))):
    h, env = stop_env(widget)
    got = env["_re_confirm_stop"]()
    check("stop, %s: goes ahead, no question" % label,
          got is True and Box.asked == [], (got, Box.asked))
h, env = stop_env(AnyOp(True), answer="no")
got = env["_re_confirm_stop"]()
check("stop while a Next works: asked once, No by default",
      len(Box.asked) == 1
      and Box.asked[0][1:] == (TITLE, STOP_TEXT, "yes|no", "no")
      and Box.asked[0][0] is h, Box.asked)
check("...No: the stop does not go ahead", got is False, got)
h, env = stop_env(AnyOp(True), answer="yes")
got = env["_re_confirm_stop"]()
check("...Yes: it does", got is True and len(Box.asked) == 1, got)

# the Start / Stop button
check("the button is connected to the function that asks",
      re.search(r"nextsync_re_start_button\.clicked\.connect\(\s*"
                r"_nextsync_re_start_button_clicked\)", PANE) is not None
      and not re.search(r"nextsync_re_start_button\.clicked\.connect\(\s*"
                        r"(host\.)?_nextsync_re_toggle_server", PANE))
h, env = stop_env(AnyOp(True), running=False)
env["_nextsync_re_start_button_clicked"](False)
check("the button as Start: never questioned (takes the click's argument)",
      h.toggles == 1 and Box.asked == [])
h, env = stop_env(AnyOp(False))
env["_nextsync_re_start_button_clicked"]()
check("the button as Stop, nothing running: stops, no question",
      h.toggles == 1 and Box.asked == [])
h, env = stop_env(AnyOp(True), answer="no")
env["_nextsync_re_start_button_clicked"]()
check("the button as Stop while a Next works, No: the server keeps running",
      h.toggles == 0 and len(Box.asked) == 1, (h.toggles, Box.asked))
h, env = stop_env(AnyOp(True), answer="yes")
env["_nextsync_re_start_button_clicked"]()
check("...Yes: it is stopped, through the host's toggle",
      h.toggles == 1 and len(Box.asked) == 1, (h.toggles, Box.asked))

# the SD Card tab's 'Stop NextSync Remote Explorer'
sd = functions(SDOPS, {"_local_stop_re_server"})
check("one _local_stop_re_server in zxnu_sdcard_ops",
      len(sd.get("_local_stop_re_server", ())) == 1)
SD_STOP = sd["_local_stop_re_server"][0]
check("it asks host._re_confirm_stop before it stops",
      0 < SD_STOP.find('getattr(host, "_re_confirm_stop", None)')
      < SD_STOP.find("stop()"))


def sd_stop(host_):
    env_ = {"host": host_}
    exec(SD_STOP, env_)
    env_["_local_stop_re_server"]()
    return host_


h, env = stop_env(AnyOp(True), answer="no")
sd_stop(h)
check("the SD Card entry while a Next works, No: nothing is stopped",
      h.stops == 0 and len(Box.asked) == 1, (h.stops, Box.asked))
h, env = stop_env(AnyOp(True), answer="yes")
sd_stop(h)
check("...Yes: stopped", h.stops == 1 and len(Box.asked) == 1)
h, env = stop_env(AnyOp(False))
sd_stop(h)
check("...nothing running: stopped, no question",
      h.stops == 1 and Box.asked == [])
h, env = stop_env(AnyOp(True), running=False)
sd_stop(h)
check("...no server running: nothing to stop, nothing asked",
      h.stops == 0 and Box.asked == [])
h, env = stop_env(AnyOp(True), answer="no")
del h._re_confirm_stop                  # a host from before the question
sd_stop(h)
check("...a host without the question: stopped as before",
      h.stops == 1 and Box.asked == [])
check("the stop closure itself asks nothing (the app's exit, the "
      "auto-relisten and the MCP tool call it)",
      "_re_confirm_stop" not in STOP and "QMessageBox" not in STOP)

# ---- the catalogs -----------------------------------------------------------
print("== the six new texts, in six languages ==")
OK_MARK, WARN_MARK = "\u2705", "\u26a0"
TEXTS = (
    OK_MARK + "  Operation finished on another Next",
    "{machine}: {operation} - finished.",
    WARN_MARK + "  Operation interrupted",
    "{machine}: the connection ended before {operation} finished.",
    TITLE,
    TEXT,
)
LANGS = ("es", "pt", "pl", "ru", "cs", "fr")
check("six catalogs", sorted(zxnu_i18n.CATALOGS) == sorted(LANGS))
for lang in LANGS:
    cat = zxnu_i18n.CATALOGS[lang]
    missing = [t for t in TEXTS if not (cat.get(t) or "").strip()]
    check("%s: all six are translated" % lang, not missing, missing)
    if missing:
        continue
    fields_bad = [t for t in TEXTS
                  if sorted(f for _l, f, _s, _c in string.Formatter().parse(t)
                            if f)
                  != sorted(f for _l, f, _s, _c
                            in string.Formatter().parse(cat[t]) if f)]
    check("%s: the placeholders are kept" % lang, not fields_bad, fields_bad)
    try:
        for t in TEXTS[:4]:
            cat[t].format(machine="N1", operation="Uploading")
        rendered = True
    except Exception:                                        # noqa: BLE001
        rendered = False
    check("%s: the templates render" % lang, rendered)
    check("%s: the toast titles keep their mark and its two spaces" % lang,
          cat[TEXTS[0]].startswith(OK_MARK + "  ")
          and not cat[TEXTS[0]].startswith(OK_MARK + "   ")
          and cat[TEXTS[2]].startswith(WARN_MARK + "  ")
          and not cat[TEXTS[2]].startswith(WARN_MARK + "   "))
    check("%s: the toast texts are in the toast catalog" % lang,
          all(t in zxnu_i18n._TOAST_CATALOGS[lang] for t in TEXTS))
    check("%s: the product name is not translated" % lang,
          "ZX Next Unite" in cat[TEXT])
PICK_BUSY_TEXT = (
    "Several Nexts are connected to the Remote Explorer.\n"
    "Choose the one to send to\n"
    "(the Next the Remote Explorer shows is busy, so it is not in the list):")
for lang in LANGS:
    cat = zxnu_i18n.CATALOGS[lang]
    for t in (STOP_TEXT, PICK_BUSY_TEXT):
        tr = cat.get(t) or ""
        check("%s: %r is translated, placeholders and lines kept"
              % (lang, t[:34]),
              bool(tr.strip()) and tr != t
              and sorted(f for _l, f, _s, _c in string.Formatter().parse(t)
                         if f)
              == sorted(f for _l, f, _s, _c in string.Formatter().parse(tr)
                        if f)
              and tr.count("\n") == t.count("\n")
              and t in zxnu_i18n._TOAST_CATALOGS[lang], tr)
    check("%s: the product name is not translated in either" % lang,
          "Remote Explorer" in cat.get(STOP_TEXT, "")
          and "Remote Explorer" in cat.get(PICK_BUSY_TEXT, ""))
stop_through_tr = [
    node.args[0].value for node in ast.walk(ast.parse(CONFIRM))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    and node.func.id == "ui_tr_now" and node.args
    and isinstance(node.args[0], ast.Constant)]
check("the stop question is asked through ui_tr_now, with these exact texts",
      stop_through_tr == [TITLE, STOP_TEXT], stop_through_tr)
pane_consts = {node.value for node in ast.walk(ast.parse(PANE))
               if isinstance(node, ast.Constant)
               and isinstance(node.value, str)}
check("the pane carries the picker's 'is busy' text verbatim",
      PICK_BUSY_TEXT in pane_consts)
asked_through_tr = [
    node.args[0].value for node in ast.walk(ast.parse(CLOSE))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    and node.func.id == "ui_tr_now" and node.args
    and isinstance(node.args[0], ast.Constant)]
check("the close question is asked through ui_tr_now, with these exact texts",
      asked_through_tr == [TITLE, TEXT], asked_through_tr)

# ---- the three suites are registered ---------------------------------------
print("== tests/run_all.py runs the three suites ==")
RUN_ALL = src(os.path.join("tests", "run_all.py"))
for name in ("test_seat_work.py", "test_session_ops.py",
             "test_seat_wiring.py"):
    check("%s is registered, timeout 180" % name,
          re.search(r'\("%s",\s*180,\s*None\)' % re.escape(name), RUN_ALL)
          is not None)

print()
if FAILS:
    print("FAILED: %d check(s)" % len(FAILS))
    for f in FAILS:
        print("  - " + f)
    sys.exit(1)
print("ALL PASS")
