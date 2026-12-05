"""A search box with autocompletion must stay a box one can click into.

The fault (Julien, 2026-12-05, on the Unite! tab: "I can click on the buttons
such as Latest, Random, they work but search input box doesn't work"; the
running app's box reported itself not focusable through UI Automation):

* QCompleter makes the line edit the FOCUS PROXY of its popup;
* QWidget.setFocusPolicy hands the policy on to a focus proxy;
* four panes wrote ``popup.setFocusPolicy(Qt.NoFocus)`` each time they
  showed the suggestion list, i.e. once the completer was on the line edit.

So the first list shown switched the SEARCH BOX to NoFocus. It kept the
focus it had, typing went on, and the first click elsewhere took the focus
away for good: the box could be neither clicked into nor typed in until the
app was restarted. The earlier fixes blamed mouse grabs and window flags.

Covered here, headless:

* the Qt fact itself, so that the reason stays checkable on a new Qt;
* zxnu_main._CompleterPopupHider (every pane makes one for its box) puts the
  box's own policy back when the popup shows or hides, when the box loses
  the focus and when it is clicked - the click that finds it locked unlocks
  it;
* source tripwires: no pane sets a popup's focus policy after the completer
  has been put on the line edit.

zxnu_main cannot be imported (it runs the app): the class is taken from its
source, as the offscreen suite takes what it needs.

Run: python tests/test_search_box_focus.py  (no pytest, matching the suite).
"""
import os
import re
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, REPO)

from PySide6 import QtCore                                          # noqa: E402
from PySide6.QtCore import QEvent, QPointF, QStringListModel, Qt    # noqa: E402
from PySide6.QtGui import QCursor, QFocusEvent, QMouseEvent         # noqa: E402
from PySide6.QtWidgets import (QApplication, QCompleter, QLineEdit,  # noqa: E402
                               QPushButton, QVBoxLayout, QWidget)

FAIL = []
PANES = ("zxnu_unite_pane.py", "zxnu_getit_pane.py", "zxnu_zxdb_pane.py",
         "zxnu_zxart_pane.py", "zxnu_itchio_pane.py")


def check(label, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + label
          + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAIL.append(label)


def _src(name):
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


def hider_class():
    """zxnu_main._CompleterPopupHider, from the source."""
    src = _src("zxnu_main.py")
    m = re.search(r"^class _CompleterPopupHider\(QtCore\.QObject\):.*?(?=^class )",
                  src, re.S | re.M)
    if not m:
        return None
    ns = {"QtCore": QtCore, "QCursor": QCursor}
    exec(m.group(0), ns)                                             # noqa: S102
    return ns["_CompleterPopupHider"]


def make(hider_cls):
    """A window with a search box built the way the panes build theirs:
    the popup's flags and policy first, then the completer on the box, then
    the hider. Returns (window, box, button, completer, popup, hider)."""
    win = QWidget()
    lay = QVBoxLayout(win)
    box = QLineEdit(win)
    btn = QPushButton("Search", win)
    lay.addWidget(box)
    lay.addWidget(btn)
    comp = QCompleter(QStringListModel(["santa", "saucer", "cspect"], win), win)
    popup = comp.popup()
    popup.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint
                         | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus)
    popup.setFocusPolicy(Qt.NoFocus)
    popup.setAttribute(Qt.WA_ShowWithoutActivating)
    box.setCompleter(comp)
    hider = hider_cls(box, comp, win) if hider_cls else None
    win.show()
    return win, box, btn, comp, popup, hider


def click(widget):
    for kind in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease):
        pos = QPointF(widget.rect().center())
        ev = QMouseEvent(kind, pos, widget.mapToGlobal(pos), Qt.LeftButton,
                         Qt.LeftButton if kind == QEvent.MouseButtonPress else Qt.NoButton,
                         Qt.NoModifier)
        QApplication.sendEvent(widget, ev)


def test_qt_fact():
    print("\n== the Qt fact: a popup's focus policy reaches its line edit ==")
    win, box, _btn, _comp, popup, _h = make(None)
    check("built the panes' way, the box is focusable (the popup's policy was set "
          "before the completer was on the box)", box.focusPolicy() == Qt.StrongFocus,
          str(box.focusPolicy()))
    check("the box is the popup's focus proxy", popup.focusProxy() is box)
    popup.setFocusPolicy(Qt.NoFocus)
    check("setting the popup's policy NOW switches the BOX to NoFocus: the fault",
          box.focusPolicy() == Qt.NoFocus, str(box.focusPolicy()))
    win.close()


def test_hider(hider_cls):
    print("\n== _CompleterPopupHider keeps the box focusable ==")
    check("zxnu_main has the class", hider_cls is not None)
    if hider_cls is None:
        return
    win, box, btn, _comp, popup, hider = make(hider_cls)
    check("it remembers the box's own policy", getattr(hider, "_policy", None) == Qt.StrongFocus)

    popup.setFocusPolicy(Qt.NoFocus)             # what a pane did on every list
    popup.show()
    QApplication.processEvents()
    check("the popup shown after its policy was set: the box is focusable again",
          box.focusPolicy() == Qt.StrongFocus, str(box.focusPolicy()))

    popup.setFocusPolicy(Qt.NoFocus)
    popup.hide()
    QApplication.processEvents()
    check("and when it hides", box.focusPolicy() == Qt.StrongFocus, str(box.focusPolicy()))

    box.setFocus()
    popup.setFocusPolicy(Qt.NoFocus)
    # The click elsewhere. The event is sent by hand: the offscreen platform
    # has no active window, and focus events only travel in one.
    QApplication.sendEvent(box, QFocusEvent(QEvent.FocusOut, Qt.MouseFocusReason))
    QApplication.processEvents()
    check("the box losing the focus gets its policy back",
          box.focusPolicy() == Qt.StrongFocus, str(box.focusPolicy()))

    box.setFocusPolicy(Qt.NoFocus)               # locked, whoever did it
    btn.setFocus()
    click(box)
    QApplication.processEvents()
    check("a click on a locked box unlocks it", box.focusPolicy() == Qt.StrongFocus,
          str(box.focusPolicy()))
    check("and that very click gives it the focus (it is its window's focus widget)",
          win.focusWidget() is box, str(win.focusWidget()))

    box.setFocusPolicy(Qt.ClickFocus)            # a box with another policy of its own
    other = hider_cls(box, _comp, win)
    popup.setFocusPolicy(Qt.NoFocus)
    popup.show()
    QApplication.processEvents()
    check("the policy put back is the box's own, not a fixed one",
          other._policy == Qt.ClickFocus and box.focusPolicy() in (Qt.ClickFocus, Qt.StrongFocus),
          str(box.focusPolicy()))
    win.close()


def test_sources():
    print("\n== no pane sets a popup's focus policy once the completer is on the box ==")
    for name in PANES:
        src = _src(name)
        at = src.find(".setCompleter(")
        check(f"{name}: has a completer", at > 0)
        tail = src[at:] if at > 0 else ""
        hits = [ln.strip() for ln in tail.splitlines()
                if "setFocusPolicy(" in ln and not ln.strip().startswith("#")]
        check(f"{name}: no setFocusPolicy after its setCompleter", not hits, "; ".join(hits))
        check(f"{name}: makes a _CompleterPopupHider for its box",
              "_CompleterPopupHider(" in src)


def main():
    app = QApplication.instance() or QApplication(sys.argv)          # noqa: F841
    test_qt_fact()
    test_hider(hider_class())
    test_sources()
    print("\nALL PASS" if not FAIL else f"\n{len(FAIL)} FAILED: " + "; ".join(FAIL))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
