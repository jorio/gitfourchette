# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

from __future__ import annotations

import gc
import logging
import os
import sys
import warnings
from pathlib import Path
from string import Template
from typing import Any, ClassVar

# Import as few internal modules as possible here to avoid premature initialization
# from cascading imports before the QApplication has booted.
from gitfourchette.localization import *
from gitfourchette.qt import *

if TYPE_CHECKING:
    from gitfourchette.forms.prefsdialog import PrefsDialog
    from gitfourchette.mainwindow import MainWindow
    from gitfourchette.settings import Session
    from gitfourchette.mount.mountmanager import MountManager
    from gitfourchette.sshagent import SshAgent
    from gitfourchette.ipc.ipcprotocol import GFIpcProtocol
    from gitfourchette.ipc.ipcserver import GFIpcServer
    from gitfourchette.ipc.singleinstancesocket import SingleInstanceSocket


class GFApplication(QApplication):
    # Constants
    OptionNamesNewInstance: ClassVar = ["n", "new"]
    "CLI option names to start a new instance of the application."

    # Signals
    restyle = Signal()
    prefsChanged = Signal()
    regainForeground = Signal()
    fileDraggedToDockIcon = Signal(str)
    mouseSideButtonPressed = Signal(bool)

    # Lightweight state
    installedLocale: QLocale | None
    qtbaseTranslator: QTranslator
    tempDir: QTemporaryDir
    platformDefaultStyleName: str

    # Heavyweight state
    mainWindow: MainWindow | None
    initialSession: Session | None
    commandLinePaths: list
    sshAgent: SshAgent | None
    askpassServer: GFIpcServer | None
    singleInstanceSocket: SingleInstanceSocket | None
    mountManager: MountManager | None
    cachedStyleInfo: tuple[str, QPalette] | None

    @classmethod
    def instance(cls) -> GFApplication:
        me = QApplication.instance()
        assert isinstance(me, cls)
        return me

    @classmethod
    def main(cls):  # pragma: no cover
        app = cls(sys.argv)
        app.beginSession()
        returnCode = app.exec()
        sys.exit(returnCode)

    def __init__(self, argv: list[str], barebones=False):
        super().__init__(argv)
        self.setObjectName("GFApplication")

        self.mainWindow = None
        self.initialSession = None
        self.commandLinePaths = []
        self.installedLocale = None
        self.qtbaseTranslator = QTranslator(self)
        self.sshAgent = None
        self.askpassServer = None
        self.singleInstanceSocket = None
        self.restylingGuard = 0
        self.cachedStyleInfo = None

        # Show an error dialog in case of unhandled exceptions.
        # Allow interrupting the application with Ctrl+C.
        if not APP_TESTMODE:
            self.installExceptHook()
            self.installSigintHandler()

        # Don't use app.setOrganizationName because it changes QStandardPaths.
        self.setApplicationName(APP_SYSTEM_NAME)  # used by QStandardPaths
        self.setApplicationDisplayName(APP_DISPLAY_NAME)  # user-friendly name
        self.setApplicationVersion(APP_VERSION)
        self.setDesktopFileName(APP_IDENTIFIER)  # Wayland uses this to resolve window icons

        # Add assets search path
        if PYINSTALLER_MEIPASS:
            # PyInstaller, e.g. GitFourchette.app/Contents/Frameworks
            assetsParentPath = Path(PYINSTALLER_MEIPASS)
        else:
            # Relative to boot script
            assetsParentPath = Path(__file__ or sys.argv[0]).parent
        assetsSearchPath = str(assetsParentPath / "assets")
        QDir.addSearchPath("assets", assetsSearchPath)

        # Windows offscreen test mode: Qt doesn't load any fonts, so all text
        # shows up as placeholder glyphs in the UI, throwing off our assumptions
        # of UI metrics in the tests. Load a font from the system to fix this.
        if APP_TESTMODE and WINDOWS and OFFSCREEN:
            QFontDatabase.addApplicationFont("c:/windows/fonts/segoeui.ttf")

        # Set app icon
        # - Except in macOS app bundles, which automatically use the embedded .icns file
        # - The file extension must be spelled out in some environments (e.g. Windows)
        if not (MACOS and APP_FREEZE_COMMIT):
            self.setWindowIcon(QIcon("assets:icons/gitfourchette.png"))

        # Get system default style & palette before applying further styling
        from gitfourchette.themes import ThemeName
        bootStyleName = self.style().objectName().lower()
        self.platformStandardAccent = self.palette().accent().color()
        if APP_TESTMODE and OFFSCREEN:
            # Don't force-set Qt style at the start of every offscreen test.
            # Don't touch default (Fusion) for pixel-perfect accuracy.
            assert bootStyleName == "fusion"
            self.platformDefaultStyleName = ""
        elif KDE and bootStyleName != "fusion":  # pragma: no cover
            # On KDE, be a good citizen and stick to system-provided theme
            # (unless we don't have anything better than Fusion, e.g. in the
            # AppImage's embedded Qt libraries)
            self.platformDefaultStyleName = bootStyleName
        else:  # pragma: no cover
            # On other platforms, default to a custom theme.
            self.platformDefaultStyleName = ThemeName.BuiltIn

        # KDE's new "Union" style breaks too much of our UI as of 10/2026
        if not ALLOW_KDE_UNION and bootStyleName == "union":  # pragma: no cover
            self.platformDefaultStyleName = ThemeName.BuiltIn

        # Install translators for system language
        # (for command line parser to display localized text)
        self.installTranslators()

        self.createTempDir()

        # ---------------------------------------------------------------------
        # End of barebones initialization
        if barebones:
            return

        # Process command line
        newInstanceOption = QCommandLineOption(self.OptionNamesNewInstance, _("Start a new instance instead of switching to an existing one."))

        parser = QCommandLineParser()
        parser.setApplicationDescription(qAppName() + " - " + _("The comfortable Git UI for Linux."))
        parser.addHelpOption()
        parser.addVersionOption()
        parser.addOption(newInstanceOption)
        parser.addPositionalArgument("repos", _("Repository paths to open on launch."), "[repos...]")
        parser.process(argv)

        # Get initial session tabs
        commandLinePaths = parser.positionalArguments()
        commandLinePaths = [str(Path(p).resolve()) for p in commandLinePaths]
        self.commandLinePaths = commandLinePaths

        # Try to raise existing instance
        if not parser.isSet(newInstanceOption):
            from gitfourchette.ipc.singleinstancesocket import SingleInstanceSocket
            if SingleInstanceSocket.connectToExistingInstance(commandLinePaths):
                sys.exit(0)

        # Schedule cleanup on quit
        self.aboutToQuit.connect(self.endSession)

        from gitfourchette.globalshortcuts import GlobalShortcuts
        from gitfourchette.tasks import TaskBook

        # Prime singletons
        GlobalShortcuts.initialize()
        TaskBook.initialize()

    # -------------------------------------------------------------------------

    def createTempDir(self):
        if FLATPAK and not APP_TESTMODE:  # pragma: no cover
            # Flatpak guarantees that "/run/user/1000/app/org.gitfourchette.gitfourchette" sits on a tmpfs,
            # and "/tmp" actually resolves to "/run/user/1000/app/org.gitfourchette.gitfourchette/tmp".
            # Use the real path instead of "/tmp" (QDir.tempPath() default value)
            # so that we can pass it to external tools outside our sandbox.
            path = Path(XDG_RUNTIME_DIR, "app", FLATPAK_ID)
            assert path.exists(), f"Expected to find Flatpak temp dir at: {path}"
        else:
            path = Path(QDir.tempPath())

        path /= self.applicationName()
        tempDirTemplate = str(path)
        self.tempDir = QTemporaryDir(tempDirTemplate)
        self.tempDir.setAutoRemove(True)

    def installExceptHook(self):
        """
        Show an error dialog in case of unhandled exceptions.
        Note that debuggers may override the exception hook.
        Avoid in test mode (may prevent interrupting the test suite).
        """
        sys.excepthook = self.customExceptHook

    @staticmethod
    def customExceptHook(exctype, value, tb):
        # Run default excepthook first
        sys.__excepthook__(exctype, value, tb)

        from gitfourchette.toolbox import excMessageBox
        excMessageBox(value, printExc=False)

    def installSigintHandler(self):
        """
        Allow interrupting the application via Ctrl+C. Don't call this in test
        mode, otherwise this may prevent interrupting the test suite.
        """
        assert not APP_TESTMODE

        import signal
        signal.signal(signal.SIGINT, self.onSigint)

        # Force Python interpreter to run every now and then so it can run the
        # Ctrl+C signal handler. Without this, the app won't actually die until
        # the window regains focus (https://stackoverflow.com/q/4938723).
        if __debug__:
            timer = QTimer(self)
            timer.start(300)
            timer.timeout.connect(lambda: None)

    def onSigint(self, *_dummy):
        # Deferring the quit to the next event loop gives the application some
        # time to wrap up the session.
        QTimer.singleShot(0, self.quit)
        # TODO: Actually return SIGINT from main

    # -------------------------------------------------------------------------

    def beginSession(self, bootUi=True):
        from gitfourchette.toolbox.messageboxes import NonCriticalOperation
        from gitfourchette import settings
        import pygit2

        # Make sure the temp dir exists
        tempDirPath = Path(self.tempDir.path())
        tempDirPath.mkdir(parents=True, exist_ok=True)

        # In a Flatpak, pygit2's XDG search path resolves to "~/.var/app/org.gitfourchette.gitfourchette/config/git"
        # by default. Users are much more likely to expect "~/.config/git" instead.
        if FLATPAK:
            userXdgGitDir = os.path.join(FLATPAK_HOST_CONFIG_HOME, "git")
            pygit2.settings.search_path[pygit2.enums.ConfigLevel.XDG] = userXdgGitDir

        # Load prefs file
        settings.prefs.reset()
        with NonCriticalOperation("Loading prefs"):
            settings.prefs.load()

        # Load history file
        settings.history.reset()
        with NonCriticalOperation("Loading history"):
            settings.history.load()
            settings.history.startups += 1
            settings.history.setDirty()

        # Set logging level from prefs
        self.dispatchSimplePrefsToStandaloneClasses()

        # Set language from prefs
        self.applyLanguagePref()

        # Load session file
        session = settings.Session()
        self.initialSession = session
        with NonCriticalOperation("Loading session"):
            session.load()
        if self.commandLinePaths:
            session.tabs += self.commandLinePaths
            session.activeTabIndex = len(session.tabs) - 1

        # Boot main window
        if bootUi:
            self.bootUi()

    def endSession(self, clearTempDir=True):
        self.removeEventFilter(self)  # Stop catching events

        from gitfourchette import settings
        from gitfourchette.syntax import LexJobCache
        from gitfourchette.toolbox.iconbank import clearStockIconCache
        if settings.prefs.isDirty():
            settings.prefs.write()
        if settings.history.isDirty():
            settings.history.write()
        self.stopSshAgent()

        self.askpassServer.close()
        self.askpassServer.deleteLater()
        self.askpassServer = None

        assert not self.mountManager.mountedCommits, "mount points remaining"
        self.mountManager.deleteLater()
        self.mountManager = None

        LexJobCache.clear()  # don't cache lexed files across sessions (for unit testing)
        # RemoteLink.clearSessionPassphrases()  # don't cache passphrases across sessions (for unit testing)
        gc.collect()  # clean up Repository file handles (for Windows unit tests)
        if clearTempDir:
            clearStockIconCache()
            self.tempDir.remove()

    def bootUi(self):
        from gitfourchette.mainwindow import MainWindow
        from gitfourchette.toolbox import bquo, iconbank
        from gitfourchette.settings import QtApiNames
        from gitfourchette.forms.donateprompt import DonatePrompt
        from gitfourchette.mount.mountmanager import MountManager
        from gitfourchette.ipc.ipcserver import GFIpcServer
        from gitfourchette.ipc.singleinstancesocket import SingleInstanceSocket

        assert self.mainWindow is None, "already have a MainWindow"
        assert self.initialSession is not None, "initial session should have been prepared before bootUi"

        # Install pixmap resource provider (for img tags in text documents)
        if QT_RESOURCE_PROVIDER_OK:
            QTextDocument.setDefaultResourceProvider(iconbank.stockIconResourceProvider)

        # Initialize mountpoint manager
        self.mountManager = MountManager(self)

        self.applyQtStylePref()
        self.mainWindow = MainWindow()

        # Bind window signals
        self.regainForeground.connect(self.mountManager.checkAliveProcesses)
        self.regainForeground.connect(self.mainWindow.onRegainForeground)
        self.mainWindow.destroyed.connect(self.onMainWindowDestroyed)
        self.mouseSideButtonPressed.connect(self.mainWindow.onMouseSideButtonPressed)
        self.fileDraggedToDockIcon.connect(self.mainWindow.onFileDraggedToDockIcon)
        self.mountManager.mountPointsChanged.connect(self.mainWindow.fillGlobalMenuBar)
        self.mountManager.mountPointsChanged.connect(self.mainWindow.update)  # redraw GraphView
        self.mountManager.statusMessage.connect(self.mainWindow.statusBar2.showMessage)

        # To prevent flashing a window with incorrect dimensions,
        # restore the geometry BEFORE calling show()
        if not GNOME:  # Skip this on GNOME (issue #50)
            self.mainWindow.restoreGeometry(self.initialSession.windowGeometry)
        self.mainWindow.show()

        # Initialize SSH agent
        self.applySshAgentPref()

        self.singleInstanceSocket = SingleInstanceSocket(self.mainWindow)
        self.singleInstanceSocket.restoreSession.connect(self.restoreSessionFromOtherInstance)

        self.askpassServer = GFIpcServer(self, singleShot=False, startNow=False)
        self.askpassServer.clientConnected.connect(self.onAskpassClientConnected)

        # Restore session then consume it
        self.mainWindow.restoreSession(self.initialSession, self.commandLinePaths)
        self.initialSession = None
        self.commandLinePaths = []

        # Warn about incorrect Qt bindings
        if QT_BINDING_BOOTPREF and QT_BINDING_BOOTPREF.lower() != QT_BINDING.lower():  # pragma: no cover
            try:
                QtApiNames(QT_BINDING_BOOTPREF.lower())  # raises ValueError if not recognized
                text = _("Your preferred Qt binding {0} is not available on this machine. Using {1} instead.")
            except ValueError:
                text = _("Your preferred Qt binding {0} is not recognized by {app}. Using {1} instead. (Supported values: {known})")
            text = text.format(bquo(QT_BINDING_BOOTPREF), bquo(QT_BINDING.lower()), app=qAppName(),
                               known=", ".join(e for e in QtApiNames if e))

            QMessageBox.information(self.mainWindow, _("Qt binding unavailable"), text)

        DonatePrompt.onBoot(self.mainWindow)

        self.installEventFilter(self)

    def restoreSessionFromOtherInstance(self, paths: list[str]):
        if not self.mainWindow:
            return

        from gitfourchette import settings
        session = settings.Session(paths, activeTabIndex=len(paths)-1)

        self.mainWindow.raise_()
        self.mainWindow.activateWindow()
        self.mainWindow.restoreSession(session, sloppyPaths=paths)

    def onMainWindowDestroyed(self):
        logger.debug("Main window destroyed")
        self.mainWindow = None
        self.removeEventFilter(self)  # Stop catching events

    # -------------------------------------------------------------------------

    def installTranslators(self, preferredLanguage: str = ""):
        if preferredLanguage:
            locale = QLocale(preferredLanguage)
        elif APP_TESTMODE:
            # Fall back to English in unit tests regardless of the host machine's locale
            # because many unit tests look for pieces of text in dialogs.
            locale = QLocale(QLocale.Language.English)
        else:  # pragma: no cover
            locale = QLocale()  # "Automatic" setting: Get system locale

        # Force English locale for RTL languages. RTL support isn't great for now,
        # and we have no localizations for RTL languages yet anyway.
        if locale.textDirection() != Qt.LayoutDirection.LeftToRight:
            locale = QLocale(QLocale.Language.English)

        # Set default locale
        QLocale.setDefault(locale)
        previousLocale = self.installedLocale
        self.installedLocale = locale

        if previousLocale is not None and locale.name() == previousLocale.name():
            # Previous locale is similar enough to new locale. Don't reload translators.
            return

        # Try to load gettext translator for application strings.
        self._installGettextTranslator(locale)

        # Remove previously installed qtbase translator
        QCoreApplication.removeTranslator(self.qtbaseTranslator)

        # Load qtbase translator
        if not QT5:  # Qt 5 doesn't have QLibraryInfo.path
            qtTranslationsDir = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
            if self.qtbaseTranslator.load(locale, "qtbase", "_", qtTranslationsDir, ".qm"):
                QCoreApplication.installTranslator(self.qtbaseTranslator)

    @staticmethod
    def _installGettextTranslator(locale: QLocale):
        # We'll be resolving the path to an '.mo' file that best matches the given locale.
        moFilePath = ""

        # Match Qt language code with .mo files exported from Weblate.
        # The codes for most languages already match, but Chinese is a notable exception.
        qtLocaleToWeblate = {
            "zh_CN": "zh_Hans",
        }

        languageCode = locale.name()
        languageCode = qtLocaleToWeblate.get(languageCode, languageCode)

        # Look for a territory-specific file first, then fall back to a
        # generic language file (e.g. 'fr_CA' then 'fr').
        try:
            # Qt compatibility caveats:
            # - PyQt5 doesn't have languageToCode
            # - PyQt6 does, but PyQt6<6.9 returns an empty string
            genericLanguageCode = QLocale.languageToCode(locale.language())
            if not genericLanguageCode:  # TODO: Remove once we drop PyQt6<6.9
                raise AttributeError("languageToCode returned empty string")
        except AttributeError:  # TODO: Remove once we drop Qt5 & PyQt6<6.9
            genericLanguageCode = languageCode.split("_")[0]

        for stem in languageCode, genericLanguageCode:
            languageFile = QFile(f"assets:lang/{stem}.mo")
            if languageFile.exists():
                moFilePath = languageFile.fileName()
                break

        # Install translations from the '.mo' file.
        # If we couldn't find a file, this will fall back to American English.
        installGettextTranslator(moFilePath)

    # -------------------------------------------------------------------------

    @classmethod
    def applyPrefs(cls, **kwargs):
        cls.instance()._applyPrefs(kwargs)

    def _applyPrefs(self, prefDiff: dict[str, Any], writeNow=False):
        from gitfourchette.settings import prefs

        # Reset "don't show again" dialogs
        if prefDiff.get("resetDontShowAgain", False):
            prefDiff["resetDontShowAgain"] = False
            prefDiff["dontShowAgain"] = []

        # Invalidate stale per-repo ref sorting settings
        if "refSort" in prefDiff:
            prefDiff["refSortClearTimestamp"] = QDateTime.currentSecsSinceEpoch()

        # Commit changes from prefDiff to the actual prefs
        dirty = False
        realPrefDict = prefs.__dict__
        for key, newValue in prefDiff.items():
            try:
                oldValue = realPrefDict[key]
            except KeyError as ex:
                raise KeyError(f"invalid pref key {key}") from ex

            if oldValue == newValue:  # no-op
                pass

            oldType = type(oldValue)
            newType = type(newValue)
            if oldType != newType:
                raise TypeError(f"{key} type mismatch: expected {oldType}, got {newType}")

            realPrefDict[key] = newValue
            dirty = True

        # Early out if the prefs didn't change
        if not dirty:
            return

        prefs.setDirty()
        if writeNow:
            prefs.write()

        # ---------------------------------------------------------------------
        # Heed new settings in GFApplication

        assert self.mainWindow is not None

        self.dispatchSimplePrefsToStandaloneClasses()

        if "qtStyle" in prefDiff:
            self.applyQtStylePref()

        if "language" in prefDiff:
            self.applyLanguagePref()

        resetSshAgent = "ownSshAgent" in prefDiff
        # Flatpak: If git's sandboxed state changes, we need to recreate
        # ssh-agent to be (non-)sandboxed accordingly
        resetSshAgent |= FLATPAK and "gitPath" in prefDiff
        if resetSshAgent:
            self.applySshAgentPref()

        # ---------------------------------------------------------------------
        # Notify widgets

        changedKeys = set(prefDiff.keys())
        self.prefsChanged.emit()
        self.mainWindow.onApplyPrefs(changedKeys)

    def dispatchSimplePrefsToStandaloneClasses(self):
        from gitfourchette import settings
        from gitfourchette.gitdriver import GitDriver
        from gitfourchette.toolbox.fittedtext import FittedText
        from gitfourchette.toolbox.messageboxes import NonCriticalOperation

        logging.root.setLevel(settings.prefs.verbosity.value)
        GitDriver.setGitPath(settings.prefs.gitPath)
        FittedText.enable = settings.prefs.condensedFonts

        if WINDOWS and not APP_TESTMODE:  # pragma: no cover
            with NonCriticalOperation("Git system-level config search path"):
                self.syncPygit2SystemLevelConfigSearchPath()

    def applyLanguagePref(self):
        from gitfourchette import settings
        from gitfourchette import trtables
        from gitfourchette.tasks.taskbook import TaskBook

        self.installTranslators(settings.prefs.language)

        # Regenerate rosetta stones
        trtables.retranslate(settings.prefs.language)
        TaskBook.retranslate()

    def applyQtStylePref(self, paletteOnly=False):
        self.restylingGuard += 1
        try:
            self._applyQtStylePref(paletteOnly)
        finally:
            self.restylingGuard -= 1
            if self.restylingGuard == 0:
                self.restyle.emit()  # tell other widgets about it

    def _applyQtStylePref(self, paletteOnly=False):
        from gitfourchette import settings
        from gitfourchette.syntax.colorscheme import ColorScheme
        from gitfourchette.toolbox import mixColors, iconbank
        from gitfourchette.toolbox.recolorsvgiconengine import RecolorSvgIconEngine
        from gitfourchette.themes import ThemeColors

        # Work out Qt style engine + palette
        for _styleEngineResolvePass in range(2):
            stylePref = settings.prefs.qtStyle or self.platformDefaultStyleName

            # See if pref references a custom theme
            if customTheme := ThemeColors.resolveTheme(stylePref, self.platformStandardAccent):
                styleEngine = customTheme.bestStyleEngine()
                palette = customTheme.buildPalette()
                # For custom themes, proceed (assume Qt style engine is available)
                break

            # It's not a custom theme, so stylePref is either the name of a
            # Qt style engine or the empty string (= default engine).

            # If pref references a specific style engine, make sure we have it.
            if (stylePref != ""
                    and all(stylePref.lower() != name.lower() for name in QStyleFactory.keys())):  # noqa: SIM118
                # We don't have this engine, so clear pref and try again
                logger.warning(f"Missing Qt style engine '{stylePref}'")
                settings.prefs.qtStyle = ""
                settings.prefs.setDirty()
                continue

            # Proceed with given engine + standard palette
            styleEngine = stylePref
            palette = QPalette()
            break

        # Unit test speedup: don't reset the same style + palette
        styleInfo = (styleEngine, palette)
        if styleInfo == self.cachedStyleInfo:
            return
        self.cachedStyleInfo = styleInfo

        # Set custom palette, or reset standard palette
        self.setPalette(palette)

        # ----------------------------------------------------------------------
        # Build stylesheet

        qssTemplate = Path(QFile("assets:style/base.qss").fileName()).read_text()

        # Palette-dependent styling
        windowColor = self.palette().color(QPalette.ColorRole.Window)
        textColor = self.palette().color(QPalette.ColorRole.Text)
        headerBg = mixColors(windowColor, textColor, .07)
        headerFg = mixColors(windowColor, textColor, .82)
        faintSep = mixColors(windowColor, textColor, .18)

        qss = Template(qssTemplate).substitute({
            "macosOnly": "" if MACOS else "__IGNORE",
            "macosStyleOnly": "" if MACOS and styleEngine.lower() == "macos" else "__IGNORE",
            "headerBg": headerBg.name(),
            "headerFg": headerFg.name(),
            "faintSep": faintSep.name(),
        })

        # Append our own theme, if any (its rules take precedence over the above)
        if customTheme:
            qss += customTheme.buildStyleSheet()

        # ----------------------------------------------------------------------

        # Set Qt style (i.e. what we internally refer to as the style engine)
        if styleEngine and not paletteOnly:
            self.setStyle(styleEngine)

        # Install the stylesheet. It's OK to re-evaluate the same stylesheet if
        # the QSS is identical (needed to react to system palette changes).
        self.setStyleSheet(qss)

        # Qt creates a new QStyle object under the hood when installing a global stylesheet.
        # Restore style object name.
        if not self.style().objectName():
            self.style().setObjectName(f"applicationstyle({stylePref}@{styleEngine})")

        # On macOS, Qt removes icons in all context menus regardless of style.
        # Restore them if our style isn't the macOS native style.
        if MACOS:
            self.setAttribute(Qt.ApplicationAttribute.AA_DontShowIconsInMenus, styleEngine.lower() == "macos")

        # ----------------------------------------------------------------------

        # Force RecolorSvgIconEngine to re-render the icons
        iconbank.clearStockIconCache()
        QPixmapCache.clear()
        RecolorSvgIconEngine.IconColors.refresh()

        # Reset syntax highlighting fallback
        ColorScheme.refreshFallbackScheme()

    def applySshAgentPref(self):
        from gitfourchette import settings
        from gitfourchette.sshagent import SshAgent, WindowsOpenSshError
        from gitfourchette.toolbox import bquo, paragraphs, showWarning

        wantAgent = settings.prefs.ownSshAgent
        sandbox = settings.prefs.isGitSandboxed()

        if not wantAgent:
            self.stopSshAgent()
            return

        if self.sshAgent and sandbox != self.sshAgent.isSandboxed():
            # Sandboxed state of the current agent isn't what we want, restart it
            self.stopSshAgent()

        if self.sshAgent:
            # Already have an agent
            return

        try:
            self.sshAgent = SshAgent(self, sandbox=sandbox)
        except WindowsOpenSshError:
            # Turn our agent off, so that we don't complain every time the app starts
            settings.prefs.ownSshAgent = False
            settings.prefs.setDirty()

            key = bquo("core.sshCommand")
            app = qAppName()
            pwsh = "<pre>Set-Service ssh-agent -StartupType Automatic; Start-Service ssh-agent</pre>"
            message = paragraphs(
                _("In your Git configuration, {key} points to Windows’s built-in OpenSSH. "
                  "It’s incompatible with {app}’s own ssh-agent.", key=key, app=app),
                _("If you want to remember passphrases via {app}’s own ssh-agent, "
                  "please unset {key} from your Git configuration "
                  "(this will use Git Bash’s ssh command instead of Windows’s).", key=key, app=app),
                _("Alternatively, you can use Windows’s ssh-agent service to remember passphrases. "
                  "To do so, open PowerShell as administrator, then run:<br>{pwsh}", pwsh=pwsh),
                _("In the meantime, {app}’s own ssh-agent is now turned off.", app=app))
            showWarning(self.mainWindow, _("SSH agent"), message)
        except Exception as exc:
            message = paragraphs(
                _("Couldn’t start {0} ({1}).", "ssh-agent", str(exc)),
                _("Please make sure OpenSSH is installed on your system."))
            showWarning(self.mainWindow, _("SSH agent"), message)

    def stopSshAgent(self):
        if self.sshAgent:
            self.sshAgent.stopAndWait()
            self.sshAgent.deleteLater()
            self.sshAgent = None

    # -------------------------------------------------------------------------

    def processEventsNoInput(self):
        self.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

    def eventFilter(self, watched, event: QEvent):
        assert self.mainWindow, "eventFilter shouldn't catch events post-mortem"

        eventType = event.type()
        isPress = eventType == QEvent.Type.MouseButtonPress

        if eventType == QEvent.Type.FileOpen:
            # Called if dragging something to dock icon on macOS.
            # Ignore in test mode - the test runner may send a bogus FileOpen before we're ready to process it.
            assert isinstance(event, QFileOpenEvent)
            path = event.file()
            if not APP_TESTMODE:
                self.fileDraggedToDockIcon.emit(path)

        elif eventType == QEvent.Type.ApplicationStateChange:
            # Refresh current RepoWidget when the app regains the active state (foreground)
            if QGuiApplication.applicationState() == Qt.ApplicationState.ApplicationActive:
                QTimer.singleShot(0, self.regainForeground)

        elif isPress or eventType == QEvent.Type.MouseButtonDblClick:
            # As of PyQt6 6.8, QContextMenuEvent sometimes pretends that its event type is a MouseButtonDblClick
            if PYQT6 and not isinstance(event, QMouseEvent):
                logger.warning(f"QContextMenuEvent pretends it's a double click: {event}")
                return False

            # Intercept back/forward mouse clicks
            assert isinstance(event, QMouseEvent)
            button = event.button()
            isBack = button == Qt.MouseButton.BackButton
            isForward = button == Qt.MouseButton.ForwardButton
            if isBack or isForward:
                if isPress:
                    self.mouseSideButtonPressed.emit(isForward)
                # Eat clicks or double-clicks of back and forward mouse buttons
                return True

        elif eventType == QEvent.Type.PaletteChange and watched is self.mainWindow:
            # Recolor some widgets when palette changes (light to dark or vice-versa).
            if not self.restylingGuard:
                # Save new accent color from environment before tweaking palette (e.g. KDE color change)
                self.platformStandardAccent = self.palette().accent().color()
                self.applyQtStylePref(paletteOnly=True)

        elif eventType == QEvent.Type.StatusTip:
            # Eat QStatusTipEvent. The menubar emits those when a menu is hovered;
            # but since we don't use status tips, the status bar is cleared for no reason.
            if APP_DEBUG:
                tip: str = event.tip() # type: ignore[attr-defined] # incomplete stubs
                assert not tip, "assuming QStatusTipEvent is always empty"
            return True

        elif eventType == QEvent.Type.Show and isinstance(watched, QDialog):
            self.installDialogReturnShortcut(watched)

        return False

    # -------------------------------------------------------------------------
    # Utilities

    def openPrefsDialog(self, focusOnPrefKey: str = "") -> PrefsDialog:
        from gitfourchette.forms.prefsdialog import PrefsDialog

        dlg = PrefsDialog(self.mainWindow, focusOnPrefKey)
        dlg.accepted.connect(lambda: self._applyPrefs(dlg.prefDiff, writeNow=True))
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)  # don't leak dialog
        dlg.show()
        return dlg

    @staticmethod
    def installDialogReturnShortcut(dialog: QDialog):
        """
        In KDE, the Return key typically triggers a QDialog's default button
        ("OK") regardless of the widget that has keyboard focus.

        However, in other desktop environments like GNOME or Cinnamon, Return
        triggers the QRadioButton or QCheckBox that has keyboard focus (in
        addition to Space), preventing the QDialog from being accepted.

        This function overrides DE-specific behavior and makes the Return key
        accept the dialog consistently, like in KDE.

        Call this *after* the dialog has been shown to avoid conflicts with any
        shortcuts that the desktop environment may want to install.
        """

        assert dialog.isVisible(), "call QDialog.show() first"

        # Skip dialogs we've already seen.
        attr = "_guard_installDialogReturnShortcut"
        if getattr(dialog, attr, False):
            return
        setattr(dialog, attr, True)

        # Don't tamper with shortcuts in environments where the native behavior
        # is adequate.
        if (KDE or MACOS) and not OFFSCREEN:
            return

        buttonBox = dialog.findChild(QDialogButtonBox)
        if not buttonBox:
            return

        okButton = buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        if not okButton:
            return

        # Don't conflict with any shortcuts that may have been installed
        # by the desktop environment after QDialog.show().
        # For example, KDE installs its own Ctrl+Return shortcut.
        if okButton.findChild(QShortcut):
            return

        from gitfourchette.toolbox.qtutils import makeWidgetShortcut

        # "Return" is the main key, "Enter" is the numpad key.
        makeWidgetShortcut(
            okButton, okButton.click,
            "Ctrl+Return", "Ctrl+Enter",
            "Return", "Enter",
            context=Qt.ShortcutContext.WindowShortcut)

        logger.debug(f"Installed return shortcut on {dialog}")

    def onAskpassClientConnected(self, handshake: GFIpcProtocol.Handshake, socket: QLocalSocket):
        from gitfourchette.forms.askpassdialog import AskpassDialog
        from gitfourchette.ipc.ipcprotocol import GFIpcProtocol

        dialog = AskpassDialog(
            self.mainWindow,
            prompt=" ".join(handshake.args),
            sshAskpassPrompt=handshake.env["SSH_ASKPASS_PROMPT"],
            sshAuthSock=handshake.env["SSH_AUTH_SOCK"],
            sshAgentPid=handshake.env["SSH_AGENT_PID"],
        )

        def forwardResponse(response: GFIpcProtocol.Response):
            # Do NOT respondAndBail here; let git close the socket
            GFIpcProtocol.writeMessage(socket, response)

        dialog.messageForClient.connect(forwardResponse)

        dialog.show()

    @staticmethod
    def syncPygit2SystemLevelConfigSearchPath():
        """
        Sync pygit2's system-level config search path to Git's.

        On Windows, if Git was installed via Scoop, pygit2's search_path[SYSTEM]
        may point to an incorrect location.

        Since the system config file is where "core.autocrlf" is stored in a
        stock install, it's extremely important that pygit2 picks up this file.
        Otherwise, apply_filters may never know about autocrlf, causing hash
        mismatches when reading files from the workdir.
        """

        from gitfourchette.gitdriver import GitDriver
        import pygit2

        # Ask Git which file its system-level values come from.
        # git config may return non-0 if the file doesn't exist, which we can
        # ignore: a missing or empty file gives pygit2 nothing to miss.
        output = GitDriver.runSync("config", "list", "--system", "--show-origin", "--null", strict=False)
        origin = output.split("\0", 1)[0]

        if not origin.startswith("file:"):
            logger.debug("Git didn't name a system config file")
            return

        configPath = Path(origin.removeprefix("file:")).parent.as_posix()

        level = pygit2.enums.ConfigLevel.SYSTEM
        paths = pygit2.settings.search_path[level].split(os.pathsep)
        if paths == [""]:
            paths = []
        if configPath in paths:
            logger.debug("Don't need to patch system config search path")
            return

        paths.insert(0, configPath)
        pygit2.settings.search_path[level] = os.pathsep.join(paths)
        logger.debug("Patched system config search path: " + pygit2.settings.search_path[level])

    def remainingProcesses(self) -> list[QProcess]:
        processes = self.findChildren(QProcess)
        for w in self.topLevelWidgets():
            processes.extend(w.findChildren(QProcess))
        processes = [p for p in processes if p.state() != QProcess.ProcessState.NotRunning]
        if processes:
            warnings.warn(f"{len(processes)} remaining processes")
        return processes
