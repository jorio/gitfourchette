# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

import itertools
import math
import warnings
from collections.abc import Callable
from pathlib import Path

from gitfourchette.qt import *

QModelIndex_default = QModelIndex()
QPoint_zero = QPoint()

ShortcutKeys = QKeySequence | QKeySequence.StandardKey | Qt.Key | str
MultiShortcut = list[QKeySequence]

SupportedImageSuffixes = {'.' + fmt.data().decode('ascii', errors='replace')
                          for fmt in QImageReader.supportedImageFormats()}


def openFolder(path: str):
    assert Path(path).is_dir(), f"not a directory: {path}"
    QDesktopServices.openUrl(QUrl.fromLocalFile(path))


def showInFolder(pathStr: str):
    """
    Select a path in the file manager.
    """
    path = Path(pathStr)
    assert path.is_absolute()

    # Test mode: Ensure we're airgapped so we don't actually start the host's file manager
    if APP_TESTMODE:
        assert QProcess.__name__ == "MockQProcess"
        if HAS_QTDBUS:
            assert QDBusInterface.__name__ == "MockQDBusInterface"

    # macOS: Show in Finder
    if MACOS and 0 == QProcess.execute("/usr/bin/open", ["-R", str(path)]):
        return

    # Windows: Select in explorer.exe (comma at end of "/SELECT," isn't a typo)
    if WINDOWS and QProcess.startDetached("explorer", ["/SELECT,", str(path)]):
        return

    # DBus: FileManager1
    # https://www.freedesktop.org/wiki/Specifications/file-manager-interface
    # TODO: Investigate "StartupId" arg (currently ""). Forward DESKTOP_STARTUP_ID? I haven't seen any DE set it.
    if FREEDESKTOP and HAS_QTDBUS:
        iface = QDBusInterface("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1")
        try:
            if iface.isValid():
                # PyQt5/6 needs the array of strings to be spelled out explicitly.
                # PySide6 could take list[str], but use the same implementation for consistency.
                uris = QDBusArgument()
                uris.beginArray(QMetaType.Type.QString if PYQT5 else QMetaType.Type.QString.value)  # type: ignore[call-overload]  # inaccurate stubs?
                uris.add(str(path)) if not PYSIDE6 else uris.appendVariant(str(path))  # type: ignore[attr-defined]  # ignore PySide6-specific call
                uris.endArray()
                reply = iface.call("ShowItems", uris, "")
                if reply and reply.type() != QDBusMessage.MessageType.ReplyMessage:
                    warnings.warn(reply.errorMessage())
                return
        finally:
            iface.deleteLater()

    # Fallback: Open folder (not file!) via desktop services
    openFolder(str(path if path.is_dir() else path.parent))


def isImageFormatSupported(filename: str):
    """
    Guesses whether an image is in a supported format from its filename.
    This is for when QImageReader.imageFormat(path) doesn't cut it (e.g. if the file doesn't exist on disk).
    """
    ext = Path(filename).suffix.lower()
    return ext in SupportedImageSuffixes


def qCursorSupportsHighDPR(widget: QWidget) -> bool:
    # Don't bother with hi-res cursors on low-DPI display
    if widget.devicePixelRatio() <= 1.0:
        return False

    # macOS & Windows are fine
    if not FREEDESKTOP:
        return True

    # X11 can't do it at all
    if not qIsWayland():
        return False

    # As a precaution, disable hi-res cursors on Wayland for all non-KDE
    # environments, for now. GNOME<=43 handles them poorly and we still have
    # users on those old versions (see issue #143). TODO: Revisit in a few years
    return KDE


def setFontFeature(font: QFont, fourCC: str, value: int = 1):
    try:
        font.setFeature(QFont.Tag(fourCC), value)
    except AttributeError:
        # Mitigation for pre-Qt 6.7 bindings
        pass
    return font


def adjustedWidgetFontSize(widget: QWidget, relativeSize: int = 100):
    return round(widget.font().pointSize() * relativeSize / 100.0)


def tweakWidgetFont(
        widget: QWidget,
        relativeSize: int = 100,
        bold: bool = False,
        tabularNumbers: bool = False
):
    font: QFont = widget.font()
    if relativeSize != 100:
        font.setPointSize(round(font.pointSize() * relativeSize / 100.0))
    if bold:
        font.setBold(bold)
    if tabularNumbers:
        setFontFeature(font, "tnum")
    widget.setFont(font)
    return font


def formatWidgetText(widget: QAbstractButton | QLabel, *args, **kwargs):
    text = widget.text()
    text = text.format(*args, **kwargs)
    widget.setText(text)
    return text


def formatWidgetTooltip(widget: QWidget, forceWrap=False, *args, **kwargs):
    text = widget.toolTip()
    text = text.format(*args, **kwargs)
    if forceWrap:
        text = "<html>" + text
    widget.setToolTip(text)
    return text


def enforceComboBoxMaxVisibleItems(comboBox: QComboBox, maxItems=0):
    """
    Some styles, in particular Fusion and macOS, ignore QComboBox.maxVisibleItems
    (see https://doc.qt.io/qt-6/qcombobox.html#maxVisibleItems-prop).

    This is an issue because if the popup spans the entire height the screen,
    Fusion doesn't account for taskbars, permanent menubars, etc.
    So, the first/last items may remain off-screen.

    This function enforces maxVisibleItems on a QComboBox if the style is bad.
    """

    if maxItems > 0:
        comboBox.setMaxVisibleItems(maxItems)

    isBadStyle = comboBox.style().styleHint(QStyle.StyleHint.SH_ComboBox_Popup, QStyleOptionComboBox())
    if not isBadStyle:
        return

    # QStyleSheetStyle::styleHint() (qstylesheetstyle.cpp)
    comboBox.setStyleSheet(comboBox.styleSheet() + "\nQComboBox { combobox-popup: 0; }")

    listView = comboBox.view()
    assert isinstance(listView, QListView)
    listView.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)


def reevaluateStyleSheet(widget: QWidget):
    qss = widget.styleSheet()
    if not qss:
        qss = "/* dummy */"
    widget.setStyleSheet(qss)


def toggleQssProperty(widget: QWidget, name: str, value: bool):
    if value == bool(widget.property(name)):
        return

    widget.setProperty(name, "true" if value else None)

    # Reset stylesheet to percolate property change
    reevaluateStyleSheet(widget)


def isDarkTheme(palette: QPalette | None = None):
    if palette is None:
        palette = QApplication.palette()
    themeBG = palette.color(QPalette.ColorRole.Base)  # standard theme background color
    themeFG = palette.color(QPalette.ColorRole.Text)  # standard theme foreground color
    return themeBG.lightness() < themeFG.lightness()


def mutedTextColorHex(alpha=.5) -> str:
    mutedColor = QApplication.palette().windowText().color()
    mutedColor.setAlphaF(alpha)
    return mutedColor.name(QColor.NameFormat.HexArgb)


def mutedToolTipColorHex() -> str:
    mutedColor = QApplication.palette().toolTipText().color()
    mutedColor.setAlphaF(.6)
    return mutedColor.name(QColor.NameFormat.HexArgb)


def appendShortcutToToolTipText(tip: str, shortcut: ShortcutKeys, singleLine=True):
    if not isinstance(shortcut, QKeySequence):
        shortcut = QKeySequence(shortcut)

    hint = shortcut.toString(QKeySequence.SequenceFormat.NativeText)
    hint = f"<span style='color: {mutedToolTipColorHex()}'> &nbsp;{hint}</span>"
    prefix = ""
    if singleLine:
        prefix = "<p style='white-space: pre'>"
    return f"{prefix}{tip} {hint}"


def appendShortcutToToolTip(widget: QWidget, shortcut: ShortcutKeys, singleLine=True):
    tip = widget.toolTip()
    tip = appendShortcutToToolTipText(tip, shortcut, singleLine)
    widget.setToolTip(tip)
    return tip


def itemViewBestIndexOnSelectionChanged(
        itemView: QAbstractItemView,
        justSelected: QItemSelection
) -> QModelIndex:
    """
    Return the "best" still-selected index in a QAbstractItemView after a change
    in its selection.
    Meant to be called from an overridden QAbstractItemView.selectionChanged().
    """

    # Try to return an index inside those that were just selected.
    try:
        return justSelected.indexes()[0]
    except IndexError:
        pass

    # If we've deselected indexes (e.g. with shift/ctrl) without selecting new
    # ones, then 'selected' might be empty here. But this doesn't necessarily
    # mean that the selection is empty. Find an index that is still selected.
    current = itemView.currentIndex()

    selectedIndexes = itemView.selectedIndexes()
    if not current.isValid() or not selectedIndexes:
        return QModelIndex_default

    # currentIndex may be outside the selection.
    # Find the selected index that is closest to current.
    return min(selectedIndexes, key=lambda index: abs(index.row() - current.row()))


def assetsPath(assetFileName: str) -> Path:
    """
    Get a pathlib.Path object to a file in Qt's assets directory ("assets:").
    """
    return Path(QFile("assets:" + assetFileName).fileName())


class DisableWidgetUpdatesContext:
    def __init__(self, widget: QWidget):
        self.widget = widget

    def __enter__(self):
        self.widget.setUpdatesEnabled(False)

    def __exit__(self, excType, excValue, excTraceback):
        self.widget.setUpdatesEnabled(True)

    @staticmethod
    def methodDecorator(func: Callable) -> Callable:
        def wrapper(*args, **kwargs) -> Callable:
            widget: QWidget = args[0]
            with DisableWidgetUpdatesContext(widget):
                return func(*args, **kwargs)
        return wrapper


class QScrollBackupContext:
    def __init__(self, *items: QAbstractScrollArea | QScrollBar):
        self.scrollBars: list[QScrollBar] = []
        self.values: list[int] = []

        for o in items:
            if isinstance(o, QAbstractScrollArea):
                self.scrollBars.append(o.horizontalScrollBar())
                self.scrollBars.append(o.verticalScrollBar())
            else:
                assert isinstance(o, QScrollBar)
                self.scrollBars.append(o)

    def __enter__(self):
        self.values = [o.value() for o in self.scrollBars]

    def __exit__(self, exc_type, exc_val, exc_tb):
        for o, v in zip(self.scrollBars, self.values, strict=True):
            o.setValue(v)


class CallbackAccumulator(QTimer):
    _attrName = "__CallbackAccumulatorDeferredMethods"

    def __init__(self, parent: QObject, callback: Callable, delay: int = 0):
        super().__init__(parent)
        self.setObjectName("CallbackAccumulator")
        self.setSingleShot(True)
        self.setInterval(delay)
        self.timeout.connect(callback)

    @classmethod
    def deferredMethod(cls, delay: int = 0):
        assert not callable(delay), "did you forget parentheses in '@deferredMethod()'?"

        def decorator(method: Callable):
            def wrapper(parent: QObject):
                try:
                    timers = getattr(parent, cls._attrName)
                except AttributeError:
                    timers = {}
                    setattr(parent, cls._attrName, timers)

                methodKey = id(method)
                try:
                    timer = timers[methodKey]
                except KeyError:
                    timer = cls(parent, lambda: method(parent), delay)
                    timers[methodKey] = timer

                timer.start()

            return wrapper

        return decorator

    @classmethod
    def stopDeferredMethods(cls, parent: QObject):
        try:
            timers = getattr(parent, cls._attrName)
        except AttributeError:
            return

        for timer in timers.values():
            timer.stop()
            timer.deleteLater()
        timers.clear()
        delattr(parent, cls._attrName)


def makeInternalLink(urlAuthority: str, urlPath: str = "", urlFragment: str = "", **urlQueryItems) -> str:
    url = QUrl()
    url.setScheme(APP_URL_SCHEME)
    url.setAuthority(urlAuthority)

    if urlPath:
        if not urlPath.startswith("/"):
            urlPath = "/" + urlPath
        url.setPath(urlPath)

    if urlFragment:
        url.setFragment(urlFragment)

    query = QUrlQuery()
    for k, v in urlQueryItems.items():
        query.addQueryItem(k, v)
    if query:
        url.setQuery(query)

    return url.toString()


def makeMultiShortcut(*args: str | QKeySequence.StandardKey | Qt.Key | QKeySequence) -> MultiShortcut:
    shortcuts: list[QKeySequence] = []

    for alt in args:
        if isinstance(alt, QKeySequence.StandardKey):
            shortcuts.extend(QKeySequence.keyBindings(alt))
        elif isinstance(alt, (str, Qt.Key)):
            shortcuts.append(QKeySequence(alt))
        else:
            assert isinstance(alt, QKeySequence)
            shortcuts.append(alt)

    # Ensure no duplicates (stable order since Python 3.7+)
    shortcuts = list(dict.fromkeys(shortcuts))

    return shortcuts


def makeWidgetShortcut(
        parent: QWidget,
        callback: Callable | SignalInstance,
        *keys: ShortcutKeys,
        context: Qt.ShortcutContext = Qt.ShortcutContext.WidgetShortcut,
) -> QShortcut:
    assert keys, "no shortcut keys given"
    shortcut = QShortcut(parent)
    if QT5:  # Only one key per shortcut in Qt 5
        shortcut.setKey(keys[0])
    else:
        shortcut.setKeys(keys)
    shortcut.setContext(context)
    shortcut.activated.connect(callback)

    if APP_DEBUG:
        shortcut.activatedAmbiguously.connect(lambda: warnings.warn(f"Ambiguous shortcut {keys}: {callback}"))

    return shortcut


def lerp(v1, v2, c=.5, cmin=0.0, cmax=1.0):
    p = (c-cmin) / (cmax-cmin)
    p = max(p, 0)
    p = min(p, 1)
    v = v2*p + v1*(1-p)
    return v


def mixColors(c1: QColor, c2: QColor, ratio=.5, rmin=0.0, rmax=1.0):
    return QColor.fromRgbF(
        lerp(c1.redF(),   c2.redF(),   ratio, rmin, rmax),
        lerp(c1.greenF(), c2.greenF(), ratio, rmin, rmax),
        lerp(c1.blueF(),  c2.blueF(),  ratio, rmin, rmax),
        lerp(c1.alphaF(), c2.alphaF(), ratio, rmin, rmax))


def relativeLuminance(color: QColor) -> float:
    """Relative luminance per WCAG 2.2"""
    # https://www.w3.org/TR/WCAG21/relative-luminance.html
    def srgbToLinear(x: float):
        return x/12.92 if x <= .04045 else math.pow((x+.055)/ 1.055, 2.4)
    r = .2126 * srgbToLinear(color.redF())
    g = .7152 * srgbToLinear(color.greenF())
    b = .0722 * srgbToLinear(color.blueF())
    return r + g + b


def findParentWidget(o: QObject) -> QWidget:
    p = o.parent()
    while p:
        if isinstance(p, QWidget):
            return p
        p = p.parent()
    raise ValueError(f"No parent widget found for {o!r}")


def setTabOrder(*args: QWidget):
    """
    Qt 6.6 introduces QWidget::setTabOrder(std::initializer_list<QWidget *> widgets)
    but neither PySide6 nor PyQt6 expose it yet.
    """
    for widget1, widget2 in itertools.pairwise(args):
        QWidget.setTabOrder(widget1, widget2)


def packDialog(dialog: QDialog, widthHint=550, lockHeight=False):
    dialog.layout().activate()
    dialog.adjustSize()

    if widthHint:
        dialog.resize(max(widthHint, dialog.width()), dialog.height())

    if lockHeight:
        dialog.setFixedHeight(dialog.height())


def writeTemporaryFile(
        data: bytes | str,
        prefix: str = "",
        suffix: str = ".tmp",
        parent: QObject | None = None,
) -> QTemporaryFile:
    """
    Write a temporary file to the application's temporary directory. The file is
    deleted when GC collects the QTemporaryFile. To prevent premature deletion,
    either pass a parent so the file survives until the parent is destroyed, or
    keep track of the returned QTemporaryFile object.
    """
    if isinstance(data, str):
        data = data.encode("utf-8")
    if prefix:
        prefix += "-"
    template = Path(qTempDir(), f"{prefix}XXXXXX{suffix}")
    f = QTemporaryFile(str(template), parent)
    f.open()
    f.write(data)
    f.close()
    return f


class DocumentLinks:
    """
    Bundle of ad-hoc links bound to callback functions.
    """

    UrlAuthority = "adhoc"

    def __init__(self):
        self.callbacks = {}

    def new(self, callback: Callable[[], None]) -> str:
        key = QUuid.createUuid().toString(QUuid.StringFormat.WithoutBraces)
        self.callbacks[key] = callback
        return makeInternalLink(self.UrlAuthority, urlFragment=key)

    def processLink(self, url: QUrl | str) -> bool:
        # Convert to QUrl so we can extract elements from it
        if isinstance(url, str):
            url = QUrl(url)

        # Let something else process this link if it's not for us
        if url.scheme() != APP_URL_SCHEME or url.authority() != self.UrlAuthority:
            return False

        key = url.fragment()
        callback = self.callbacks[key]
        callback()
        return True
