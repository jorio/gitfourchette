# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

"""
PyQt6/PySide6/PyQt5 compatibility layer
"""

# GitFourchette's preferred Qt binding is PyQt6, but you can use another
# binding via the QT_API environment variable. Values recognized by QT_API:
#       pyqt6
#       pyside6
#       pyqt5
# NOTE: PyQt5 support is deprecated and will be removed soon.
# PySide2 is not supported at all.
#
# If you're running unit tests, use the PYTEST_QT_API environment variable instead.
# If you're packaging the app, you may prefer to force a binding via appconsts.py.

import json as _json
import logging as _logging
import os as _os
import sys as _sys
from collections import abc as _collections_abc
from contextlib import suppress as _suppress

from gitfourchette.appconsts import *
from gitfourchette.versiontuple import versiontuple as _versiontuple

_qtBindingOrder = ["pyqt6", "pyside6", "pyqt5"]

QT5 = False
QT6 = False
PYSIDE6 = False
PYQT5 = False
PYQT6 = False
MACOS = False
WINDOWS = False

if APP_FREEZE_QT:  # in frozen apps (PyInstaller, AppImage, Flatpak), target a fixed API
    _qtBindingOrder = [APP_FREEZE_QT]
    _qtBindingBootPref = _qtBindingOrder[0]
else:
    _qtBindingBootPref = _os.environ.get("QT_API", "").lower()

# If QT_API isn't set, see if the app's prefs file specifies a preferred Qt binding
if not _qtBindingBootPref:
    if _sys.platform == "darwin":
        _prefsPath = _os.path.expanduser("~/Library/Preferences")
    else:
        _prefsPath = _os.environ.get("XDG_CONFIG_HOME", _os.path.expanduser("~/.config"))
    _prefsPath = _os.path.join(_prefsPath, APP_SYSTEM_NAME, "prefs.json")
    with _suppress(OSError, ValueError):
        with open(_prefsPath, encoding="utf-8") as _f:
            _jsonPrefs = _json.load(_f)
        _qtBindingBootPref = _jsonPrefs.get("forceQtApi", "").lower()

if _qtBindingBootPref:
    if _qtBindingBootPref not in _qtBindingOrder:
        # Don't touch default binding order if user passed in an unsupported binding name.
        # Pass _qtBindingBootPref on to application code so it can complain.
        logger.warning(f"Unrecognized Qt binding name: '{_qtBindingBootPref}'")
    else:
        # Move preferred binding to front of list
        _qtBindingOrder.remove(_qtBindingBootPref)
        _qtBindingOrder.insert(0, _qtBindingBootPref)

logger.debug(f"Qt binding order is: {_qtBindingOrder}")

QT_BINDING = ""
QT_BINDING_VERSION = ""

def _bail(message: str):
    _sys.stderr.write(message + "\n")
    if QT_BINDING:
        _app = QApplication([])
        QMessageBox.critical(None, APP_DISPLAY_NAME, message)
    _sys.exit(1)

for _tentative in _qtBindingOrder:
    assert _tentative.islower()

    with _suppress(ImportError):
        if _tentative == "pyside6" and not TYPE_CHECKING:
            from PySide6.QtCore import *
            from PySide6.QtWidgets import *
            from PySide6.QtGui import *
            from PySide6.QtNetwork import *
            from PySide6 import __version__ as QT_BINDING_VERSION
            QT_BINDING = "PySide6"
            QT6 = PYSIDE6 = True
        elif _tentative == "pyqt6":
            from PyQt6.QtCore import *
            from PyQt6.QtWidgets import *
            from PyQt6.QtGui import *  # type: ignore[no-redef]
            from PyQt6.QtNetwork import *
            QT_BINDING_VERSION = PYQT_VERSION_STR
            QT_BINDING = "PyQt6"
            QT6 = PYQT6 = True
        elif _tentative == "pyqt5" and not TYPE_CHECKING:
            from PyQt5.QtCore import *
            from PyQt5.QtWidgets import *
            from PyQt5.QtGui import *
            from PyQt5.QtNetwork import *
            QT_BINDING_VERSION = PYQT_VERSION_STR
            QT_BINDING = "PyQt5"
            QT5 = PYQT5 = True
        else:
            logger.warning(f"Unsupported Qt binding {_tentative}")

    if QT_BINDING:
        break  # We've successfully imported a binding, stop looking at candidates
else:
    _bail("No Qt binding found. Please install PyQt6 or PySide6.")

QT_BINDING_VERSION_TUPLE = _versiontuple(QT_BINDING_VERSION)

# -----------------------------------------------------------------------------
# Tweak initial environment variables

# Keep Qt from faking bold face with some variable fonts (see issue #10).
# This looks nicer out of the box in Ubuntu 24.10 and Fedora 41 (KDE spin).
# This is supposedly fixed in Qt 6.7 (https://bugreports.qt.io/browse/QTBUG-112136)
# but I've seen it occur with Qt 6.8 still.
_os.environ["QT_NO_SYNTHESIZED_BOLD"] = "1"

# -----------------------------------------------------------------------------
# Set up platform constants

QT_BINDING_BOOTPREF = _qtBindingBootPref
KERNEL = QSysInfo.kernelType().lower()
MACOS = KERNEL == "darwin"
WINDOWS = KERNEL == "winnt"
FREEDESKTOP = not MACOS and not WINDOWS
FLATPAK = FREEDESKTOP and _os.path.exists("/.flatpak-info")
FLATPAK_ID = _os.environ.get("FLATPAK_ID", "")
# The Flatpak sandbox points XDG_CONFIG_HOME to ~/.var/app/..., but Git users expect ~/.config
FLATPAK_HOST_CONFIG_HOME = _os.path.expanduser("~/.config")
PYINSTALLER_MEIPASS = getattr(_sys, "_MEIPASS", "") if getattr(_sys, "frozen", False) else ""
XDG_RUNTIME_DIR = _os.environ.get("XDG_RUNTIME_DIR", "")
GNOME = "GNOME" in _os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")  # e.g. "ubuntu:GNOME"
KDE = "KDE" in _os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
OFFSCREEN = _os.environ.get("QT_QPA_PLATFORM", "").upper() == "OFFSCREEN"
APPIMAGE = _os.environ.get("APPIMAGE", "")

# KDE's new "Union" style breaks too much of our UI as of 10/2026
ALLOW_KDE_UNION = False

# Capture environment variables that were set on boot.
# These values will not be forwarded explicitly to subprocess environments.
INITIAL_ENVIRONMENT = _os.environ.copy()

# -----------------------------------------------------------------------------
# Try to import optional modules

# Test mode stuff
HAS_QTEST = False
with _suppress(ImportError):
    if PYQT6:
        from PyQt6.QtTest import QAbstractItemModelTester, QTest, QSignalSpy
    elif PYQT5 and not TYPE_CHECKING:
        from PyQt5.QtTest import QAbstractItemModelTester, QTest, QSignalSpy
    elif PYSIDE6 and not TYPE_CHECKING:
        from PySide6.QtTest import QAbstractItemModelTester, QTest, QSignalSpy
    HAS_QTEST = True

# Try to import QtDBus on Linux
HAS_QTDBUS = False
if FREEDESKTOP:
    with _suppress(ImportError):
        if PYQT6:
            from PyQt6.QtDBus import *
        elif PYQT5 and not TYPE_CHECKING:
            from PyQt5.QtDBus import *
        elif PYSIDE6 and not TYPE_CHECKING:
            from PySide6.QtDBus import *
        else:
            raise ImportError("QtDBus")
        HAS_QTDBUS = True

try:
    if PYQT6:
        from PyQt6.QtSvg import QSvgRenderer
    elif PYSIDE6 and not TYPE_CHECKING:
        from PySide6.QtSvg import QSvgRenderer
    elif PYQT5 and not TYPE_CHECKING:
        from PyQt5.QtSvg import QSvgRenderer
    else:
        raise ImportError("QtSvg")
except ImportError:
    _bail(f"{QT_BINDING} was found, but {QT_BINDING}'s bindings for QtSvg are missing.\n\nYour Linux distribution probably provides them as a separate package. Please install it and try again.")

# -----------------------------------------------------------------------------
# Patch some holes and incompatibilities in Qt bindings

# Match PyQt signal/slot names with PySide6
if PYQT5 or PYQT6:
    Signal = pyqtSignal
    SignalInstance = pyqtBoundSignal
    Slot = pyqtSlot

if PYSIDE6 and not TYPE_CHECKING:
    # Unlike PyQt5/6, PySide6's QtWidgets module doesn't export QWIDGETSIZE_MAX
    try:
        _dummy = QWIDGETSIZE_MAX
    except NameError:
        QWIDGETSIZE_MAX = 16777215

if QT5 and not TYPE_CHECKING:
    # Disable "What's this?" in Qt 5 dialog box title bars (Qt 6 sets this off by default.)
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DisableWindowContextHelpButton)

    # .position()->QPointF (instead of .pos()->QPoint, deprecated in Qt 6)
    QMouseEvent.position = lambda _self: QPointF(_self.pos())
    QDropEvent.position = lambda _self: QPointF(_self.pos())  # inherited by QDragEnterEvent, QDragMoveEvent

    # Some of these QFontDatabase functions became static in Qt 6, but they weren't in Qt 5.
    _QFontDatabase_families = QFontDatabase.families
    _QFontDatabase_isFixedPitch = QFontDatabase.isFixedPitch
    _QFontDatabase_isPrivateFamily = QFontDatabase.isPrivateFamily
    QFontDatabase.families = lambda *_args, **_kwargs: _QFontDatabase_families(QFontDatabase(), *_args, **_kwargs)
    QFontDatabase.isFixedPitch = lambda *_args, **_kwargs: _QFontDatabase_isFixedPitch(QFontDatabase(), *_args, **_kwargs)
    QFontDatabase.isPrivateFamily = lambda *_args, **_kwargs: _QFontDatabase_isPrivateFamily(QFontDatabase(), *_args, **_kwargs)

# Return Consolas as default fixed font instead of Courier New on Windows.
if WINDOWS:
    def _QFontDatabase_systemFont_override(type: QFontDatabase.SystemFont):
        font = _QFontDatabase_systemFont(type)
        if type == QFontDatabase.SystemFont.FixedFont:
            font.setFamily("Consolas")
        return font

    _QFontDatabase_systemFont = QFontDatabase.systemFont
    QFontDatabase.systemFont = _QFontDatabase_systemFont_override  # type: ignore[method-assign]

# Qt 6.7 replaces QCheckBox.stateChanged with checkStateChanged.
if not hasattr(QCheckBox, 'checkStateChanged'):
    # Note: this forwards an int, not a real CheckState, but the values are the same.
    QCheckBox.checkStateChanged = QCheckBox.stateChanged

# Qt 6.6 introduces QPalette.accent
if not hasattr(QPalette, 'accent'):
    QPalette.accent = lambda *_args, **_kwargs: QBrush(QColor(0x1da0d3))  # type: ignore[method-assign]

# Qt 6.8 introduces QThread.isMainThread
if not hasattr(QThread, 'isMainThread') and not TYPE_CHECKING:
    def _isMainThread():
        _app = QCoreApplication.instance()
        return (_app is None) or (_app.thread() is QThread.currentThread())
    QThread.isMainThread = _isMainThread

# Pythonic iterator for QTextFragments in a QTextBlock. Use this instead of QTextBlock.__iter__,
# which in PySide6 is an inconvenient QTextBlock::iterator, and in PyQt6 isn't implemented at all.
def _QTextBlock_fragments(block: QTextBlock) -> _collections_abc.Iterator[QTextFragment]:
    iterator = block.begin()  # QTextBlock::iterator
    while not iterator.atEnd():
        fragment = iterator.fragment()
        if fragment.isValid():
            yield iterator.fragment()
        iterator += 1

QTextBlock.fragments = _QTextBlock_fragments  # type: ignore[attr-defined]

# Qt 6.12 starts taking a QPointF in QDragEnterEvent/QDragMoveEvent
if QT_BINDING_VERSION_TUPLE < (6, 12) and not TYPE_CHECKING:
    def _wrapInit(oldInit):
        def newInit(self, *args, **kwargs):
            if args:  # At runtime, ctor may be called without any arguments
                p = args[0]
                p = p.toPoint() if isinstance(p, QPointF) else p
                args = (p, *args[1:])
            oldInit(self, *args, **kwargs)
        return newInit

    QDragEnterEvent.__init__ = _wrapInit(QDragEnterEvent.__init__)
    QDragMoveEvent.__init__ = _wrapInit(QDragMoveEvent.__init__)

# QTextDocument.setDefaultResourceProvider is new in Qt 6.1
# PySide6 doesn't bind it as of 11/2026 (PYSIDE-3518)
QT_RESOURCE_PROVIDER_OK = hasattr(QTextDocument, "setDefaultResourceProvider")

# -----------------------------------------------------------------------------
# Verbose QObject destructors

if APP_VERBOSEDEL:
    def _QObject_dtor(obj: QObject):
        cls = obj.__class__
        if cls.__module__.startswith(QT_BINDING + "."):  # Skip standard Qt objects
            return

        message = f"QObject.__del__ {cls.__name__}"
        app = QApplication.instance()
        if app and app.thread() is not QThread.currentThread():
            message += " !!!DANGER!!! QObject destroyed outside of UI thread!"

        logger.info(message)

    assert not hasattr(QObject, "__del__")
    QObject.__del__ = _QObject_dtor  # type: ignore[attr-defined]
    logger.info("Verbose QObject destructors enabled")


# -----------------------------------------------------------------------------
# Patch environment variables for Mac app bundle
#
# Our Mac app bundle starts with a minimal environment that likely lacks the
# PATH required to run git hooks and external tools properly. For example, no
# paths to homebrew apps, because those are set up in ~/.zprofile. So, get the
# environment from a login shell and merge it into ours.

def _patchMacAppBundleEnvironment():
    envProcess = QProcess(None)
    envProcess.setProgram("/bin/zsh")
    envProcess.setArguments(["-lc", "env -0"])
    envProcess.setProcessChannelMode(QProcess.ProcessChannelMode.ForwardedErrorChannel)
    envProcess.start()
    didFinish = envProcess.waitForFinished()
    if not didFinish:
        logger.warning("Could not merge environment variables")
        return

    envText = envProcess.readAll().data().decode(errors="replace")
    skipKeys = {"", "_", "OLDPWD", "PWD", "SHELL", "SHLVL"}

    for line in envText.split("\0"):
        try:
            k, v = line.split("=", 1)
        except ValueError:
            continue
        if k in skipKeys:
            continue
        if INITIAL_ENVIRONMENT.get(k, None) == v:
            continue
        _os.environ[k] = v
        INITIAL_ENVIRONMENT[k] = v


if MACOS and (PYINSTALLER_MEIPASS or APP_DEBUG):
    _patchMacAppBundleEnvironment()


# -----------------------------------------------------------------------------
# Patch environment variables to ignore the repo that a parent Git process may
# pass down to us. For example, `git gf` passes us GIT_DIR in a linked worktree
# (assuming the config has "alias.gf=!gitfourchette").
#
# Git sets these when it runs a command for a repo: a hook, `git rebase --exec`
# in a worktree, a difftool, etc. We pick each repo ourselves, so these would
# only send git commands, editors and terminals to the wrong repo.
#
# This is `git rev-parse --local-env-vars` minus GIT_CONFIG_PARAMETERS and
# GIT_CONFIG_COUNT, which Git keeps too when it runs a command in another repo
# (sanitize_repo_env), so that `git -c` options still apply.
#
# List last updated with Git 2.56.1 (10/2026). A forward-compat test will fail
# if a new Git version changes these (testRepoEnvironmentVariablesMatchGit).

GIT_REPO_ENVIRONMENT_VARIABLES = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    # "GIT_CONFIG_PARAMETERS" - keep this one!
    # "GIT_CONFIG_COUNT" - keep this one!
    "GIT_OBJECT_DIRECTORY",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
    "GIT_INTERNAL_SUPER_PREFIX",  # Only listed by Git <= 2.39
)

for _var in GIT_REPO_ENVIRONMENT_VARIABLES:
    if _var in _os.environ:
        logger.info(f"Ignoring {_var} from the environment")
        del _os.environ[_var]
        INITIAL_ENVIRONMENT.pop(_var, None)


# -----------------------------------------------------------------------------
# Utility functions

def qAppName() -> str:
    """ User-facing application name. Shorthand for QApplication.applicationDisplayName(). """
    return QApplication.applicationDisplayName()


def qTempDir() -> str:
    """ Path to temporary directory for this session. """
    return QApplication.instance().tempDir.path()  # type: ignore[attr-defined]


def qIsWayland() -> bool:
    """ Return True if the current QPA platform plugin is Wayland.
    (If QApplication isn't created, fall back to XDG_SESSION_TYPE.) """

    if not QGuiApplication.instance():
        return _os.environ.get("XDG_SESSION_TYPE", "").upper() == "WAYLAND"

    return "WAYLAND" in QGuiApplication.platformName().upper()


_nextUserRole = Qt.ItemDataRole.UserRole + 1


def qNewUserRole() -> Qt.ItemDataRole:
    """ Create a new application-wide user ItemDataRole. """
    global _nextUserRole
    _nextUserRole += 1
    return Qt.ItemDataRole(_nextUserRole)
