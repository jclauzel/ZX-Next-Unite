"""The Legacy NextSync sub-tab is hidden unless Settings enables it (9.7.80).

The Transfer tools tab's third sub-tab - the one-way NextSync push, PC to
Next only - read "Classic sync" and sat beside the Remote Explorer as an
equal choice. It is "Legacy NextSync" now and HIDDEN by default, behind the
Advanced Settings row "Enable legacy NextSync tab"
(``SETTING_LEGACY_NEXTSYNC_TAB``, ``legacy_nextsync_tab``). A key never saved
means OFF: a new user and a cfg written before 9.7.80 both get the Remote
Explorer alone.

Covered headlessly here (CI has no hdfmonkey; this needs none):

* the decoder: only an explicit true shows the tab; unset, empty, garbage
  and an explicit false all hide it;
* the key is persisted (``CONFIG_FILE_SETTINGS``) - a key left off that tuple
  is never written;
* the Settings row: registered, Advanced only, where it was asked for;
* the label and the refusal toast in all six catalogs;
* the wiring, as source tripwires: the tab is titled from the one constant,
  never hidden at build (Qt would pick another current tab on the spot), the
  restore reads the choice BEFORE the two NextSync restores and applies it
  after them, the FIRST-RUN branch applies it too (no hdfg.cfg skips the
  whole restore body), and hiding is refused while the Classic server runs.

The real thing - the tab hidden on a first run, the restore from a cfg, the
checkbox, leaving the legacy view from its own tab and from the SD Card
page, the refusal - is driven in offscreen phases 7 and 18; the wizard's
side in tests/test_wizard.py.

Run: python tests/test_legacy_nextsync_tab.py  (no pytest, matching the suite).
"""
import os
import re
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, REPO)

import zxnu_config as zc  # noqa: E402
import zxnu_settings_pane as sp  # noqa: E402
from zxnu_i18n import CATALOGS, UI_LANGUAGES, _TOAST_CATALOGS  # noqa: E402

FAIL = []
LANGS = [code for code, _n in UI_LANGUAGES if code != "en"]


def check(label, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + label
          + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAIL.append(label)


def _src(name):
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


def test_setting():
    print("\n== the setting: default OFF, unset means OFF ==")
    key = zc.SETTING_LEGACY_NEXTSYNC_TAB
    on = zc.legacy_nextsync_tab_enabled
    check("the key is spelled legacy_nextsync_tab", key == "legacy_nextsync_tab", key)
    check("it is persisted (CONFIG_FILE_SETTINGS)", key in zc.CONFIG_FILE_SETTINGS)
    check("no cfg at all means off", not on(None) and not on({}))
    check("a key never saved (the pre-seeded empty string) means off",
          not on({key: ""}) and not on({key: None}) and not on({key: "   "}))
    check("an explicit false means off",
          not any(on({key: v}) for v in ("false", "False", "0", "no", "off")))
    check("garbage means off - only an explicit true shows the tab",
          not any(on({key: v}) for v in ("maybe", "2", "tru", "enabled")))
    check("true shows it, in the spellings the other switches accept",
          all(on({key: v}) for v in ("true", "True", " TRUE ", "1", "yes", "on")))


def test_title():
    print("\n== the sub-tab: renamed, same index, same saved token ==")
    title = zc.TRANSFER_SUBTAB_LEGACY_TITLE
    check("the title reads Legacy NextSync",
          "Legacy NextSync" in title and "Classic" not in title, title)
    check("the index and the saved token did not move (saved cfgs carry it)",
          zc.TRANSFER_SUBTAB_CLASSIC == 2
          and zc.TRANSFER_SUBTAB_TOKENS[zc.TRANSFER_SUBTAB_CLASSIC] == "classic"
          and zc.TRANSFER_SUBTAB_BY_TOKEN["classic"] == zc.TRANSFER_SUBTAB_CLASSIC)
    pane = _src("zxnu_nextsync_pane.py")
    adds = re.findall(r"nextsync_mode_tabs\.addTab\(([^)]*)\)", pane)
    check("the pane builds three sub-tabs, the third from the constant",
          len(adds) == 3 and adds[2].strip() == "TRANSFER_SUBTAB_LEGACY_TITLE",
          str(adds))
    check("no sub-tab is titled 'Classic sync' any more",
          not any("Classic" in a for a in adds), str(adds))


def test_settings_row():
    print("\n== the Settings row: Advanced, where it was asked for ==")
    rows = sp.SETTINGS_TAB_ROWS
    check("the row is registered", "legacy_nextsync_tab" in rows)
    check("it is an Advanced row (not in SETTINGS_BASIC_ROWS)",
          "legacy_nextsync_tab" not in sp.SETTINGS_BASIC_ROWS)
    check("it sits in the main grid, in no group box",
          sp.settings_grid_group("legacy_nextsync_tab") == "")
    i = rows.index("legacy_nextsync_tab")
    check("...between the NextSync starfield row and the itch.io tab row",
          rows[i - 1] == "nextsync_pygame_anim" and rows[i + 1] == "itchio_tab",
          str(rows[i - 1:i + 2]))
    src = _src("zxnu_settings_pane.py")
    check("the checkbox is labelled as asked and placed by name",
          'QCheckBox(\n        "Enable legacy NextSync tab")' in src.replace("\r\n", "\n")
          and '_place("legacy_nextsync_tab", '
              'host.settings_legacy_nextsync_tab_checkbox, 0, 1, 2)' in src)
    check("it is built unticked - the default is off",
          "host.settings_legacy_nextsync_tab_checkbox.setChecked(False)" in src)
    handler = src[src.index("def _settings_legacy_nextsync_tab_changed"):
                  src.index("host.settings_legacy_nextsync_tab_checkbox = QCheckBox")]
    check("the handler persists the choice and saves",
          "configuration_dictionary[SETTING_LEGACY_NEXTSYNC_TAB]" in handler
          and "save_configuration_file()" in handler)
    check("...writes it BEFORE the tab moves (hiding can select the Remote "
          "Explorer, whose handler saves the whole cfg)",
          handler.index("configuration_dictionary[SETTING_LEGACY_NEXTSYNC_TAB]")
          < handler.index("_set_visible(on)"))
    check("...asks the pane's ONE show/hide at click time",
          '"_legacy_nextsync_tab_set_visible"' in handler)
    check("...and a refusal ticks the box again, signals blocked, with a toast",
          "cb.blockSignals(True)" in handler and "cb.setChecked(True)" in handler
          and "host._show_toast(" in handler)


def test_catalogs():
    print("\n== every new text in all six catalogs ==")
    for lang in LANGS:
        got = CATALOGS[lang].get("Enable legacy NextSync tab", "")
        check(f"{lang}: the Settings label is translated",
              bool(got) and got != "Enable legacy NextSync tab", got)
        check(f"{lang}: ...naming the tab as it reads on screen (titles are "
              "never translated)", "Legacy NextSync" in got, got)
        for text in ("Legacy NextSync tab still shown",
                     "The Classic NextSync server is running: stop it first, "
                     "then turn this setting off."):
            check(f"{lang}: toast text catalogued: {text[:32]}",
                  bool(_TOAST_CATALOGS[lang].get(text)))


def test_wiring():
    print("\n== the wiring ==")
    pane = _src("zxnu_nextsync_pane.py").replace("\r\n", "\n")
    helper = pane[pane.index("def _legacy_nextsync_tab_set_visible(on):"):
                  pane.index("host._legacy_nextsync_tab_set_visible = ")]
    check("the pane exports the ONE show/hide helper",
          "host._legacy_nextsync_tab_set_visible = "
          "_legacy_nextsync_tab_set_visible" in pane)
    check("the tab is shown or hidden in ONE place, with setTabVisible",
          pane.count(".setTabVisible(") == 1 and ".setTabVisible(" in helper
          and "TRANSFER_SUBTAB_CLASSIC" in helper)
    # Hiding the CURRENT tab makes Qt select another one at once. At build
    # the legacy tab is current and its handler is not connected yet, so a
    # hide there would move the bar with none of the views following.
    check("...defined after the bar's currentChanged is connected (never at build)",
          pane.index("nextsync_mode_tabs.currentChanged.connect(")
          < pane.index("def _legacy_nextsync_tab_set_visible(on):"))
    check("hiding leaves the legacy view first: its own tab moves to the "
          "Remote Explorer",
          "tabs.setCurrentIndex(TRANSFER_SUBTAB_REMOTE)" in helper
          and helper.index("tabs.setCurrentIndex(TRANSFER_SUBTAB_REMOTE)")
          < helper.index(".setTabVisible("))
    check("...and from the SD Card page only the experience behind it switches",
          "_nextsync_toggle_remote_explorer(True)" in helper)
    check("hiding is refused while the Classic server runs",
          "_nextsync_thread" in helper and "is_alive()" in helper
          and "return False" in helper
          and helper.index("return False") < helper.index(".setTabVisible("))

    io_src = _src("zxnu_config_io.py").replace("\r\n", "\n")
    check("the restore decodes the choice through the one decoder",
          "legacy_nextsync_tab_enabled(configuration_dictionary)" in io_src)
    _read = io_src.find("_legacy_tab_on = _legacy_nextsync_tab_on()")
    _re_at = io_src.find("Restore the Remote Explorer view if it was open")
    _apply = io_src.find("_apply_legacy_nextsync_tab(_legacy_tab_on)")
    _auto = io_src.find("-start-remote-explorer-listener: the command-line switch")
    check("the restore reads it BEFORE the Remote Explorer restore",
          -1 < _read < _re_at, f"read={_read} re={_re_at}")
    check("...and applies it after both restores, above the autostart block",
          -1 < _re_at < _apply < _auto, f"re={_re_at} apply={_apply} auto={_auto}")
    norm = io_src[io_src.index("def _legacy_nextsync_tab_on():"):
                  io_src.index("def _apply_legacy_nextsync_tab(on):")]
    check("with the tab off, a saved 'classic' choice is read as the Remote "
          "Explorer's (both keys)",
          'configuration_dictionary[SETTING_NEXTSYNC_REMOTE_EXPLORER] = "true"' in norm
          and "TRANSFER_SUBTAB_TOKENS[TRANSFER_SUBTAB_CLASSIC]" in norm
          and "TRANSFER_SUBTAB_TOKENS[TRANSFER_SUBTAB_REMOTE]" in norm)
    apply_fn = io_src[io_src.index("def _apply_legacy_nextsync_tab(on):"):
                      io_src.index("def _start_re_view_and_listener():")]
    check("the restore ticks the checkbox with its signals blocked (no save)",
          "blockSignals(True)" in apply_fn and "setChecked(on)" in apply_fn)
    # No hdfg.cfg skips the whole restore body, so a restore-only hide would
    # show the tab to exactly the users it is hidden for.
    first_run = io_src[io_src.index("if not config_loaded_with_success:"):
                       io_src.index("return config_loaded_with_success")]
    check("the FIRST-RUN branch applies it too",
          "_apply_legacy_nextsync_tab(_legacy_nextsync_tab_on())" in first_run)
    check("...after the default sync root, which the Remote Explorer reads "
          "when it is built",
          first_run.index("_fill_default_nextsync_root()")
          < first_run.index("_apply_legacy_nextsync_tab("))

    wiz = _src("zxnu_wizard.py")
    check("the wizard never walks the user onto the hidden tab",
          "def _legacy_subtab_shown(self):" in wiz
          and "isTabVisible(zxnu_config.TRANSFER_SUBTAB_CLASSIC)" in wiz)
    import zxnu_wizard_content as wc
    nodes = wc.GUIDES["nextsync"]["nodes"]
    check("the guide's Legacy branch is marked as needing its tab",
          nodes["ns.classic"].get("needs_legacy_tab") is True)
    check("the wizard's button for it carries the tab's new name, in every language",
          all("Legacy NextSync" in t and "Classic" not in t
              for t in wc.TEXTS["btn.classic"].values()),
          str(wc.TEXTS["btn.classic"]))
    check("no wizard text names a 'Classic Sync' tab any more",
          not any("Classic Sync" in t
                  for texts in wc.TEXTS.values() for t in texts.values()))

    tour = _src(os.path.join("extra", "tour_capture.py"))
    # Its one use is the wiki's own picture of it, in the --stills run.
    start = tour.index("def wiki_stills():")
    recordings = tour[:start] + tour[tour.index("\n    if WIZZY:", start):]
    check("no tour recording shows or films the legacy view",
          "transfer_subtab(TRANSFER_SUBTAB_CLASSIC)" not in recordings
          and "legacy_nextsync_tab" not in recordings)


def main():
    test_setting()
    test_title()
    test_settings_row()
    test_catalogs()
    test_wiring()
    print()
    if FAIL:
        print(f"FAILED: {len(FAIL)}")
        for f in FAIL:
            print("  -", f)
        sys.exit(1)
    print("RESULT: ALL PASS")


if __name__ == "__main__":
    main()
