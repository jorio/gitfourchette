# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

from __future__ import annotations

import gc
import logging
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2
import pytest
from pytestqt.qtbot import QtBot

from gitfourchette.application import GFApplication

if TYPE_CHECKING:
    # For '-> MainWindow' type annotation, without pulling in MainWindow in the actual fixture
    from gitfourchette.mainwindow import MainWindow
    import _pytest.nodes
    import _pytest.config

_GC_STATS_KEY = "gc_stats"
_GC_STATS_PER_WORKER = {}


def setUpGitConfigSearchPaths(prefix=""):
    """
    Prevent unit tests from accessing the host system's git config files.
    This modifies libgit2 search paths and GIT_CONFIG environment variables
    for vanilla git.
    """
    ConfigLevel = pygit2.enums.ConfigLevel

    levels = [
        ConfigLevel.GLOBAL,
        ConfigLevel.XDG,
        ConfigLevel.SYSTEM,
        ConfigLevel.PROGRAMDATA,
    ]

    for level in levels:
        if prefix:
            path = f"{prefix}_{level.name}"
        else:
            path = ""
        pygit2.settings.search_path[level] = path

    def vanillaGitConfigPath(level):
        path = pygit2.settings.search_path[level]
        if path:
            # When there are no valid config files in the search path, libgit2
            # will create a file named ".gitconfig" the first time it writes
            # a config object to disk
            path += "/.gitconfig"
        return path

    from gitfourchette.qt import INITIAL_ENVIRONMENT, FLATPAK

    # Replace userwide gitconfig
    os.environ["GIT_CONFIG_GLOBAL"] = vanillaGitConfigPath(ConfigLevel.GLOBAL)
    assert INITIAL_ENVIRONMENT.get("GIT_CONFIG_GLOBAL", None) != os.environ["GIT_CONFIG_GLOBAL"]

    # Replace systemwide gitconfig
    # FLATPAK: Except in a Flatpak environment where we have full control over the systemwide gitconfig
    if FLATPAK:
        assert os.environ["GIT_CONFIG_SYSTEM"] == "/app/sandboxed-gitconfig"
    else:
        os.environ["GIT_CONFIG_SYSTEM"] = vanillaGitConfigPath(ConfigLevel.SYSTEM)
        assert INITIAL_ENVIRONMENT.get("GIT_CONFIG_SYSTEM", None) != os.environ["GIT_CONFIG_SYSTEM"]


def setUpTestGitConfig(path: str):
    """
    The host system's git configuration is masked during unit tests.
    This sets up a replacement global config for the tests.
    """

    from gitfourchette.porcelain import GitConfigHelper, GitConfigLevel
    from gitfourchette.qt import WINDOWS
    from .util import HAS_LFS, TEST_SIGNATURE, getTestDataPath, getShimCommand

    sshCommand = getTestDataPath("isolated-ssh.sh" if not WINDOWS else "isolated-ssh.bat")
    errorCommand = getShimCommand("error.py")

    config = {
        # Fallback signature
        "user.name": TEST_SIGNATURE.name,
        "user.email": TEST_SIGNATURE.email,

        # Let vanilla git clone submodules from filesystem remotes (for offline tests)
        "protocol.file.allow": "always",

        # Prevent OpenSSH from looking at host user's key files
        "core.sshCommand": sshCommand,

        # Prevent background maintenance from interfering with shutil.copy, etc.
        "maintenance.auto": False,
        "maintenance.autoDetach": False,
        "gc.auto": 0,
        "gc.autoDetach": False,

        # Ensure external tool settings don't interfere with our tasks
        "diff.external": errorCommand,
        "core.editor": errorCommand,
        "sequence.editor": errorCommand,
        "color.ui": "always",
    }

    if HAS_LFS:
        # Allow using LFS (usually set up in /etc/gitconfig)
        config.update({
            "filter.lfs.clean": "git-lfs clean -- %f",
            "filter.lfs.smudge": "git-lfs smudge -- %f",
            "filter.lfs.process": "git-lfs filter-process -- %f",
            "filter.lfs.required": "true",
        })

    setUpGitConfigSearchPaths(path)
    globalGitConfig = GitConfigHelper.ensure_file(GitConfigLevel.GLOBAL, clear=True)
    for k, v in config.items():
        globalGitConfig[k] = v


@pytest.fixture(scope='session', autouse=True)
def maskHostGitConfig():
    """
    Keep libgit2 from looking at the host systems's git config.
    """
    setUpGitConfigSearchPaths("")


@pytest.fixture(scope='session', autouse=True)
def setUpLogging():
    rootLogger = logging.root
    rootLogger.setLevel(logging.DEBUG)

    yield

    # Chatty destructors may cause spam after pytest has wound down.
    # Work around https://github.com/pytest-dev/pytest/issues/5502
    for handler in rootLogger.handlers:
        rootLogger.removeHandler(handler)


@pytest.fixture(scope="session")
def qapp_args():
    mainPyPath = Path(__file__).parent.parent / "gitfourchette/__main__.py"
    return [mainPyPath.as_posix()]


@pytest.fixture(scope="session")
def qapp_cls(mockStandardPaths):
    yield GFApplication


@pytest.fixture(scope="session")
def mockStandardPaths():
    from gitfourchette.qt import QStandardPaths, qTempDir, QT5

    # QStandardPaths.writableLocation: inside application instance's temp path (per-worker)
    # Keep it short for socket paths on macOS
    def QStandardPaths_writableLocation(type: QStandardPaths.StandardLocation):
        return str(Path(qTempDir(), "qsp", str(type if QT5 else type.value)))

    # Mask other QStandardPaths functions
    def notImplemented(*args, **kwargs):
        raise NotImplementedError("QStandardPaths monkeypatch not implemented")

    with pytest.MonkeyPatch.context() as mp:
        # Extra safety precaution (overkill)
        QStandardPaths.setTestModeEnabled(True)

        mp.setattr(QStandardPaths, "writableLocation", QStandardPaths_writableLocation)

        for f in "displayName", "findExecutable", "locate", "locateAll", "standardLocations":
            mp.setattr(QStandardPaths, f, notImplemented)

        yield


@pytest.fixture
def tempDir(request: pytest.FixtureRequest) -> Iterator[tempfile.TemporaryDirectory]:
    # Prepare prefix (short test name)
    overhead = len(Path(tempfile.gettempdir(), ".XXXXXXXX").as_posix())
    maxLength = 72 - overhead  # leave some slack for tempGpgHome
    if maxLength > 0:
        prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", request.node.originalname).strip("._-")
        prefix = "t" + prefix.removeprefix("test")
        prefix = prefix[:maxLength] + "-"
    else:
        prefix = ""

    td = tempfile.TemporaryDirectory(prefix=prefix)
    yield td
    td.cleanup()


@pytest.fixture(scope="session")
def _recyclableMainWindowSession(qapp) -> Iterator[MainWindow]:
    from gitfourchette.appconsts import APP_TESTMODE
    from .util import waitUntilTrue

    # Turn on test mode: Prevent loading/saving prefs; disable multithreaded work queue
    assert APP_TESTMODE

    app = GFApplication.instance()

    # Prepare test git config
    maskedGitConfigPath = Path(app.tempDir.path(), "MaskedGitConfig")
    setUpTestGitConfig(str(maskedGitConfigPath))

    # Prepare app instance
    app.beginSession(bootUi=False)

    # Boot the UI
    assert app.mainWindow is None
    app.bootUi()
    waitUntilTrue(app.mainWindow.isActiveWindow)  # for non-offscreen tests

    # --------------------------------------------------------------------------
    # Test session start

    yield app.mainWindow

    # --------------------------------------------------------------------------
    # Test session teardown

    assert app.mainWindow is not None, "mainWindow vanished after the session"

    # Kill the main window
    app.mainWindow.close()
    app.mainWindow.deleteLater()
    waitUntilTrue(lambda: not app.mainWindow)

    # Clean up the app without destroying it completely.
    # This will reset the temp settings folder.
    app.endSession()


@pytest.fixture
def mainWindow(_recyclableMainWindowSession, request, qtbot: QtBot, caplog: pytest.LogCaptureFixture) -> Iterator[MainWindow]:
    from .util import releaseRepoHandles, waitUntilTrue, tryHideToolTip
    from gitfourchette import qt, settings, trash

    app = GFApplication.instance()
    failCount = request.session.testsfailed

    # Set up masked config
    maskedGitConfigPath = Path(app.tempDir.path(), "MaskedGitConfig")
    setUpTestGitConfig(str(maskedGitConfigPath))

    # Back up clipboard
    clipboardBackup = app.clipboard().text()
    app.clipboard().setText("")  # Note: Wayland blocks QClipboard.clear()
    assert not app.clipboard().text()

    # Make sure no modifier keys were leaked from a previous test
    assert app.keyboardModifiers() == qt.Qt.KeyboardModifier.NoModifier

    # Activate window
    app.mainWindow.activateWindow()
    waitUntilTrue(app.mainWindow.isActiveWindow)  # for non-offscreen tests

    # Back up window size
    currentSize = app.mainWindow.size()

    assert app.mainWindow.tabs.count() == 0
    assert app.mainWindow.isVisible()

    # --------------------------------------------------------------------------
    # Test

    yield app.mainWindow

    # --------------------------------------------------------------------------
    # Teardown

    assert app.mainWindow is not None, "mainWindow vanished after the test"
    assert app.mainWindow.isVisible(), "mainWindow hidden after the test"

    # Windows: Wait until all child processes are gone so they don't get
    # terminated, which would bring down the test suite under xdist.
    if qt.WINDOWS:
        waitUntilTrue(lambda: not app.remainingProcesses())

    # Don't leak tabs
    app.mainWindow.closeAllTabs()

    # Don't leak window size
    if currentSize != app.mainWindow.size():
        app.mainWindow.resize(currentSize)

    # Don't leak clipboard
    app.clipboard().setText(clipboardBackup)

    # Don't leak any modifier keys
    for keyName in ["Shift", "Control", "Alt", "Meta"]:
        qt.QTest.keyRelease(app.mainWindow, getattr(qt.Qt.Key, f"Key_{keyName}"))
    assert app.keyboardModifiers() == qt.Qt.KeyboardModifier.NoModifier

    # Don't leak tooltips
    waitUntilTrue(tryHideToolTip)

    # Don't leak trash files
    trash.Trash.instance().clear()

    # Don't leak prefs
    settings.history.reset()
    settings.history.startups = 1
    settings.history.setDirty()
    if settings.prefs != (cleanPrefs := settings.Prefs()):
        changedPrefs = {k: cleanPrefs.__dict__[k] for k, v in settings.prefs.__dict__.items()
                        if not k.startswith("_") and v != cleanPrefs.__dict__[k]}
        settings.prefs.reset()
        GFApplication.instance().applyPrefs(**changedPrefs)

    testFailed = request.session.testsfailed > failCount

    # Purge leaked windows (that includes unclosed modal dialogs)
    leakedWindows = []
    for window in app.topLevelWindows():
        if window.isVisible() and int(window.winId()) != int(app.mainWindow.winId()):
            leakedWindows.append(f"{window.objectName()} \"{window.title()}\"")
            window.close()
            window.deleteLater()
    window = None  # don't hamper GC

    # Drop exceptions kept after the test: their frames reference repos, whose
    # pack files Windows won't let us delete while pygit2 still has them open
    sys.last_exc = sys.last_type = sys.last_value = sys.last_traceback = None
    for when in ("setup", "call", "teardown"):
        for record in caplog.get_records(when):
            record.exc_info = None  # the formatted traceback stays in record.exc_text

    # Don't let dead widgets linger in memory for too long
    qt.QCoreApplication.sendPostedEvents(None, qt.QEvent.Type.DeferredDelete)
    if qt.WINDOWS:
        releaseRepoHandles()

    # Fail a successful test if it leaked a window or a merge
    if not testFailed:
        if leakedWindows:
            pytest.fail(f"Test leaked {len(leakedWindows)} windows: {'; '.join(leakedWindows)}")

        from gitfourchette.exttools.mergedriver import MergeDriver
        if MergeDriver._ongoingMerges:
            pytest.fail(f"Test leaked {len(MergeDriver._ongoingMerges)} MergeDrivers")


@pytest.fixture(params=["light", "dark"])
def colorTheme(request, mainWindow) -> str:
    """
    Run the test twice: once with the built-in light theme, and once with the
    built-in dark theme. List this fixture before any fixture that builds UI
    (except mainWindow, which this fixture depends on because applyPrefs needs
    it) so that the UI is created with the desired palette already in place.
    """
    from gitfourchette.themes import ThemeName
    from gitfourchette.toolbox import isDarkTheme

    GFApplication.applyPrefs(qtStyle=f"{ThemeName.BuiltIn},{request.param}")
    assert isDarkTheme() == (request.param == "dark")
    return request.param


def pytest_addoption(parser):
    parser.addoption(
        "--gc-stats",
        action="store_true",
        default=False,
        help="print cumulative GC stats at end of run",
    )


def pytest_runtest_setup(item: _pytest.nodes.Node):
    from gitfourchette.qt import WINDOWS

    if (WINDOWS
            and any(item.iter_markers("notParallelizableOnWindows"))
            and os.environ.get("PYTEST_XDIST_WORKER", "")):
        pytest.skip("On Windows, this test cannot be run with pytest-xdist. Retry with 'test.py -1'")


def pytest_sessionfinish(session, exitstatus):
    """
    Print cumulative GC stats at end of run (with -v or --gc-stats)
    """
    # Worker: Save snapshot for controller
    if hasattr(session.config, "workerinput"):
        session.config.workeroutput[_GC_STATS_KEY] = gc.get_stats()
        return

    # Bail if not verbose
    reporter = session.config.pluginmanager.getplugin("terminalreporter")
    if not reporter or (session.config.option.verbose <= 0 and not session.config.option.gc_stats):
        return

    # Controller: Sum up worker stats
    # (without xdist or with -n0, report local stats)
    perWorkerStats = _GC_STATS_PER_WORKER or {"local": gc.get_stats()}

    totals = []
    for gens in perWorkerStats.values():
        for gen, stats in enumerate(gens):
            while len(totals) <= gen:
                totals.append({})

            for name, value in stats.items():
                totals[gen][name] = totals[gen].get(name, 0) + value

    if 0 == sum(t["uncollectable"] for t in totals):
        for t in totals:
            del t["uncollectable"]

    cumuGCTime = sum(counters.get("duration", 0) for counters in totals)
    reporter.write_sep("=", f"cumulative GC stats ({cumuGCTime:.2f}s spent in GC)")
    for gen, stats in enumerate(totals):
        duration = stats.pop("duration", 0)
        pretty = []
        for name, value in stats.items():
            pretty.append(f"{value:11,} {name}")
        reporter.write_line(f"gen {gen}/{gc.get_threshold()[gen]:4} ({duration:.2f}s): {' '.join(pretty)}")


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    """
    Save GC stats per worker
    """
    if stats := node.workeroutput.get(_GC_STATS_KEY):
        workerId = node.workerinput["workerid"]
        _GC_STATS_PER_WORKER[workerId] = stats
