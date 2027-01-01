"""Run the whole ZX-Next-Unite test suite and print one summary.

Usage:  python tests/run_all.py [--coverage]

Each test file is run in its own process (they patch/monkey with Qt and
sys.meta_path, so isolation matters). Suites whose optional dependency is
missing are reported as SKIPPED rather than failed:
  - test_http_bridge.py needs Flask (the bridge itself is optional in-app)
  - test_ui_offscreen.py phases 1-3 skip internally without hdfmonkey

--coverage measures line coverage of the application modules
(zx-next-unite.py, zxnu_*.py, nextsync5.py) across every suite INCLUDING
their child processes: the offscreen UI phases run a scratch copy of
zx-next-unite.py, which tests/.coveragerc folds back onto the repo file.
Prints a per-file table (worst first) and writes an annotated-source HTML
report to tests/htmlcov/. Needs coverage.py: python -m pip install coverage

Exit code: 0 when nothing failed (skips allowed), 1 otherwise. Coverage is
reporting only — it never changes the exit code.
"""
import glob
import importlib.util
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

SUITES = [
    # (file, timeout seconds, required import or None)
    ("test_api_parsers.py",     120, None),
    ("test_data_root.py",       240, None),
    ("test_deploypak.py",       120, None),
    ("test_path_history.py",    120, None),
    ("test_packaging.py",       120, None),
    # The licences of everything in a release, gathered, packed and shown.
    ("test_licences.py",        120, None),
    ("test_sync5_img_deploy.py", 120, None),
    ("test_nextzxos_image.py",  120, None),
    ("test_hdfmonkey_discovery.py", 120, None),
    ("test_mame_install.py",     120, None),
    # Which ESP card the emulated Next gets in MAME (9.7.48): the
    # -listslots parser, the chooser, the launch tokens; its live probe
    # skips without a MAME under downloads/, as on CI.
    ("test_mame_esp_card.py",    120, None),
    # The CSpect UARTRS232 plugin and the app's half of it (9.7.58): the
    # carried binary is whole, checked in, and built from the source as it
    # stands; deploy, the launch environment, the -com refusal.
    ("test_cspect_esp_plugin.py", 120, None),
    # "CSpect - Discard Beta or Patreons, Builders updates" (9.7.58): the
    # startup update check leaves the password-protected builds out.
    ("test_cspect_update_filter.py", 120, None),
    # The Settings tab's Basic / Advanced mode and its three group boxes
    # (9.7.63): the registrar tables, the switch widget, the row-widget
    # collector and the wiring tripwires - headless; the real tab is
    # driven in offscreen phase 7, the MAME RS232 ESP offer in phase 12.
    ("test_settings_basic_advanced.py", 120, None),
    # The Legacy NextSync sub-tab ("Classic sync" before) is hidden unless
    # Settings enables it (9.7.80): the decoder (unset = off), the row, the
    # catalogs and the wiring tripwires - headless; the real tab is driven
    # in offscreen phases 7 and 18.
    ("test_legacy_nextsync_tab.py", 120, None),
    # A search box with autocompletion stays one that can be clicked into
    # (9.7.81): a popup's focus policy reaches the line edit it has for a
    # focus proxy, and four panes set it on every suggestion list.
    ("test_search_box_focus.py", 120, None),
    ("test_openal_install.py",   120, None),
    ("test_startup_tab_activation.py", 120, None),
    ("test_transfer_tab.py",     120, None),
    ("test_cspect_autostart.py",  120, None),
    ("test_cspect_launch.py",    120, None),
    ("test_mame_reader.py",      120, None),
    ("test_default_sync_root.py", 120, None),
    ("test_mame_autostart.py",   120, None),
    # "Start MAME with file" goes through NextZXOS on the card (9.7.55): the
    # real launch_mame on a fake host, plus a live run of the generated Lua
    # when a MAME is under downloads/ (skipped on CI).
    ("test_mame_nextzxos_start.py", 180, None),
    # Gallery sends ask which disk image / which Next when there is a choice.
    ("test_send_target_picker.py", 120, None),
    ("test_nextsync_autostart.py", 120, None),
    ("test_nextsync_verify_crc.py", 120, None),
    ("test_nextsync_sessions.py", 120, None),
    ("test_listen_single_seat.py", 180, None),
    ("test_listen_busy.py",     120, None),   # the multi-Next roster (Sessions On)
    # Several Nexts updated at once (9.7.87): the baton leaves a seat whose
    # update runs, and an update that never ran gets its verdict.
    ("test_concurrent_updates.py", 180, None),
    ("test_image_lock.py",      120, None),
    # The SD usage gauge's FAT reader (.hdf headers, MBR vs superfloppy,
    # FAT12/16/32) and the gauge's two empty states. Headless; its real
    # hdfmonkey cases skip without one, as on CI.
    ("test_image_usage.py",     120, None),
    ("test_pane_imports.py",    120, None),
    ("test_hdf_workers.py",     120, None),
    # Both SD Card transfer-arrow buttons act on the WHOLE selection
    # (9.7.42): the real closures on a fake host, headless.
    ("test_transfer_buttons.py", 120, None),
    # tree_row_on_screen against a REAL QTreeView over QFileSystemModel +
    # DotDotFirstProxyModel, with the view's own layout as the oracle.
    ("test_tree_row_on_screen.py", 120, None),
    ("test_esp_emu.py",         120, None),
    # The Settings station-address picker (9.7.54), driven with REAL key and
    # mouse events - the signal-level echo is exactly what it must ignore.
    ("test_esp_ip_combo.py",    120, None),
    ("test_classic_sync.py",    180, None),
    ("test_listen.py",          120, None),
    # 240 since 9.7.46: ~111 s before it, ~130 s with the QLNextRemote
    # fresh-install cases (each update scenario is a fresh worker, ~1.3 s).
    # 300 since 9.7.50: ~172 s with the QL Next Transfer cases, whose happy
    # paths move two REAL 192 KB QL jobs each when the QL repo is beside.
    ("test_remote_listen.py",   300, None),
    ("test_bridge_stall.py",    180, None),
    # A QLNextRemote seat that went silent (9.7.45): the QL-only silence
    # limit, Disconnect's drop, and no quit left behind for another seat -
    # fake peers over real sockets, with every other brand as a twin.
    ("test_qlnr_stale_seat.py", 240, None),
    ("test_invalid_drive.py",    60, None),   # .sync5 5.9.16: the 'F'+DRV refusal
    ("test_put_size.py",         90, None),   # 9.7.71: a put's size for ZXNR 1.13.0+
    ("test_put_block.py",       120, None),   # 9.7.98: 1 KB put blocks for ZXNR 1.30.1+ with flow control
    ("test_listener_bytes.py",  300, None),   # every byte sent to a listener that is not asked for bigger blocks
    ("test_next_abort.py",       90, None),   # 9.7.72: BREAK on a ZXNR 1.14.0+ Next
    ("test_layout_and_background.py", 120, None),   # 9.7.73: path rows on top, Random once, inverted selection
    ("test_cancel_transfer.py",  180, None),   # 9.7.73: Cancel ends the put/get in flight; per-file progress bar
    ("test_search_paths.py",     120, None),   # 9.7.73: additional search paths for the emulators and hdfmonkey
    # One operation per seated Next (9.8.4). The worker's half: every
    # report names its seat, a seat's work moves to its own queue when the
    # pane drives another Next, one seat's drain and cancel.
    ("test_seat_work.py",        180, None),
    # The widget's half: an operation per session, its progress in a panel
    # of the Next pane, the block of that pane alone, switching Next while
    # one works.
    ("test_session_ops.py",      180, None),
    # The glue: the pane wires the one seat signal and the three per-seat
    # hooks, Stop drains the seats before its goodbye, the question asked
    # when the window is closed under a running operation, the catalogs.
    ("test_seat_wiring.py",      180, None),
    # The same three pieces for a ZX Spectrum Next dialing from another
    # machine (9.7.47): its fakes patch _re_same_host to count as real
    # hardware. ~280 s on its own (with the write-chain, bridge-hold and
    # keepalive cases); 480 leaves room on a loaded runner.
    ("test_next_stale_seat.py", 480, None),
    # The narrow unit test of bind_select_all_except_updir, against a
    # synthetic fixture: it is the only cover for the SD-tab regression
    # where SingleSelection killed Ctrl-A. The Remote Explorer's two
    # panes are covered on the real widget by the suite below. It sat
    # unregistered - and so never ran - until 9.7.33.
    ("test_select_all_updir.py", 120, None),
    # The displayed folder survives the name filter. Needs no hdfmonkey,
    # unlike offscreen phase 1 - which is why that regression shipped.
    ("test_filter_keeps_root.py", 120, None),
    # The local trees' sort fast path (9.7.39) orders every column exactly
    # as the old lessThan did, and is actually taken. Headless.
    ("test_proxy_sort_fastpath.py", 120, None),
    # A filtered-away image row must not stay a Delete/Download target.
    # Headless on purpose: CI cannot run offscreen phases 1-3.
    ("test_image_filter_selection.py", 120, None),
    ("test_remote_explorer_widget.py", 180, None),
    ("test_http_bridge.py",     240, "flask"),
    # The MCP server's docker_* tools, over a stand-in for docker.
    ("test_docker.py",          120, None),
    # `-headless` and the server switches: the real app, with no window.
    ("test_headless.py",        240, "flask"),
    # The bridge's catalogue routes (/u/hello, /u/list, /u/sheet) and
    # zxnu_browse, the service behind them: fake sources, no network.
    ("test_browse_routes.py",   180, "flask"),
    # zxnu_nextpic: the pictures of /u/sheet as the Next stores them (the
    # palette, the fit, the column order, the run-length code). QImage
    # alone: no application object, no Flask, no network.
    ("test_nextpic.py",         120, None),
    # The MCP server (9.7.57): the JSON-RPC dispatcher, the loopback HTTP
    # transport, the stdio shim and every tool over a fake host - headless.
    ("test_mcp_server.py",      180, None),
    ("test_powershell_module.py", 300, "flask"),  # skips without powershell/pwsh
    ("test_retro_log_widget.py", 120, None),
    ("test_i18n.py",            120, None),
    ("test_wizard.py",          120, None),
    ("test_network.py",         120, None),
    ("test_ui_offscreen.py",    3600, None),   # runs its 16 phases itself
]

WITH_COVERAGE = "--coverage" in sys.argv[1:]
unknown = [a for a in sys.argv[1:] if a != "--coverage"]
if unknown:
    sys.exit(f"unknown argument(s): {' '.join(unknown)} — only --coverage is supported")

child_env = None
if WITH_COVERAGE:
    if importlib.util.find_spec("coverage") is None:
        sys.exit("--coverage needs coverage.py:  python -m pip install coverage")
    # Stale data files from an aborted earlier run would pollute the combine.
    # (.coverage / .coverage.* only — never the .coveragerc config next door.)
    for stale in ([os.path.join(HERE, ".coverage")]
                  + glob.glob(os.path.join(HERE, ".coverage.*"))):
        try:
            os.remove(stale)
        except OSError:
            pass
    child_env = dict(os.environ)
    child_env["COVERAGE_PROCESS_START"] = os.path.join(HERE, ".coveragerc")
    child_env["COVERAGE_FILE"] = os.path.join(HERE, ".coverage")
    # sys.monitoring measurement core: near-zero overhead on Python 3.12+.
    # coverage falls back (with a warning) where it is unsupported.
    child_env.setdefault("COVERAGE_CORE", "sysmon")
    child_env["PYTHONPATH"] = (os.path.join(HERE, "covhook") + os.pathsep
                               + child_env.get("PYTHONPATH", ""))

results = []
for name, timeout, needs in SUITES:
    print(f"\n======== {name} ========", flush=True)
    if needs is not None and importlib.util.find_spec(needs) is None:
        print(f"SKIPPED: optional dependency '{needs}' is not installed")
        results.append((name, "SKIP", 0.0))
        continue
    t0 = time.monotonic()
    try:
        rc = subprocess.call([sys.executable, os.path.join(HERE, name)],
                             timeout=timeout, env=child_env)
    except subprocess.TimeoutExpired:
        print(f"TIMED OUT after {timeout}s")
        rc = 1
    results.append((name, "PASS" if rc == 0 else "FAIL",
                    time.monotonic() - t0))

print("\n======== summary ========")
width = max(len(n) for n, _s, _t in results)
failed = False
for name, status, secs in results:
    print(f"{name.ljust(width)}  {status}  ({secs:5.1f}s)")
    failed = failed or status == "FAIL"

if WITH_COVERAGE:
    print("\n======== coverage ========", flush=True)
    cov = [sys.executable, "-m", "coverage"]
    rcfile = "--rcfile=" + os.path.join(HERE, ".coveragerc")
    # cwd=REPO: the [paths] remap in .coveragerc resolves "." to the repo root.
    if subprocess.call(cov + ["combine", rcfile], cwd=REPO, env=child_env) == 0:
        subprocess.call(cov + ["report", rcfile], cwd=REPO, env=child_env)
        subprocess.call(cov + ["html", rcfile], cwd=REPO, env=child_env)
        # App modules no suite ever imported produce no data at all, so they
        # are invisible in the table above — name them rather than hide them.
        from coverage import CoverageData
        data = CoverageData(os.path.join(HERE, ".coverage"))
        data.read()
        measured = {os.path.basename(f) for f in data.measured_files()}
        app_files = sorted(["zx-next-unite.py", "nextsync5.py"]
                           + [os.path.basename(p)
                              for p in glob.glob(os.path.join(REPO, "zxnu_*.py"))])
        unmeasured = [f for f in app_files if f not in measured]
        if unmeasured:
            print("\nNever imported by any suite (0%, absent from the table above):")
            for f in unmeasured:
                print(f"  {f}")

sys.exit(1 if failed else 0)
