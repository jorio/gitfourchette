# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

import os.path

from gitfourchette.blameview.blamewindow import BlameWindow
from gitfourchette.forms.ignorepatterndialog import IgnorePatternDialog
from gitfourchette.forms.searchbar import SearchBar
from gitfourchette.globalshortcuts import GlobalShortcuts
from gitfourchette.nav import NavLocator, NavContext
from gitfourchette.settings import FileListClick
from gitfourchette.trash import Trash

from .util import *
from . import reposcenario


@contextmanager
def MockShowInFolderContext(monkeypatch, forceQDesktopServices: bool = False):
    """
    Mock QProcess, QDBusInterface and QDesktopServices to test showInFolder or
    QDesktopServices.openUrl.

    Yield a function returning a tuple[bool, str].
    bool: whether we got the path from QDesktopServices.
    str: the path.
    """
    result = []

    class MockQProcess:
        @classmethod
        def execute(cls, *a):
            result.append(a[1][-1])
            return 0
        @classmethod
        def startDetached(cls, *a): return 0 == cls.execute(*a)

    class MockQDBusInterface:
        def __init__(self, *a): pass
        def call(self, *a): result.append(a[1][0][0])
        def isValid(self): return True
        def deleteLater(self): pass

    # Must mock QDBusArgument because the bindings can't extract values from it (?)
    class MockQDBusArgument(list):
        def beginArray(self, t): self.append([])
        def add(self, v): self[-1].append(v)
        def endArray(self): pass
        appendVariant = add  # PySide6 compat

    from gitfourchette.toolbox import qtutils
    monkeypatch.setattr(qtutils, "QProcess", MockQProcess)
    if qtutils.HAS_QTDBUS:
        monkeypatch.setattr(qtutils, "QDBusInterface", MockQDBusInterface)
        monkeypatch.setattr(qtutils, "QDBusArgument", MockQDBusArgument)

    if forceQDesktopServices:
        monkeypatch.setattr(qtutils, "MACOS", False)
        monkeypatch.setattr(qtutils, "WINDOWS", False)
        monkeypatch.setattr(qtutils, "HAS_QTDBUS", False)

    with MockDesktopServicesContext() as services:  # Fallback
        def getResult():
            if result:
                return False, result[0]
            else:
                return True, services.lastUrlAsLocalFile()

        yield getResult


def testParentlessCommitFileList(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)

    oid = Oid(hex="42e4e7c5e507e113ebbb7801b16b52cf867b7ce1")
    rw.jump(NavLocator.inCommit(oid, "c/c1.txt"), check=True)
    assert qlvGetRowData(rw.committedFiles) == ["c/c1.txt"]


@pytest.mark.parametrize(
    "commit,side,path,outPath,result",
    [
        ("1203b03", "as of", "c/c2.txt", "c2@1203b03.txt", "c2\nc2\n"),
        ("1203b03", "before", "c/c2.txt", "c2@bab66b4.txt", "c2\n"),
        ("c9ed7bf", "as of", "c/c2-2.txt", None, "file.+deleted by.+commit"),
        ("f7c2153", "as of", "master.txt", "[+x]master@f7c2153.txt", "now executable\n"),
        ("f7c2153", "before", "master.txt", "master@c9ed7bf.txt", "On master\nOn master\n"),
    ])
def testSaveFileRevision(tempDir, mainWindow, commit, side, path, outPath, result):
    if WINDOWS and commit == "f7c2153":
        pytest.skip("skipping file mode tests on Windows")

    wd = unpackRepo(tempDir)
    shell("""
        chmod +x master.txt
        echo 'now executable' > master.txt
        git commit -am 'make master.txt executable'
    """, wd)

    rw = mainWindow.openRepo(wd)

    oid = rw.repo[commit].peel(Commit).id
    rw.jump(NavLocator.inCommit(oid, path), check=True)

    triggerContextMenuAction(rw.committedFiles.viewport(), f"save.+copy/{side}.+commit")

    if outPath is None:
        acceptQMessageBox(rw, result)
        return

    acceptQFileDialog(rw, "save.+revision as", tempDir.name, useSuggestedName=True)

    executable = outPath.startswith("[+x]")
    outPath = outPath.removeprefix("[+x]")

    assert readTextFile(f"{tempDir.name}/{outPath}") == result

    mode = Path(f"{tempDir.name}/{outPath}").lstat().st_mode
    assert bool(mode & 0o100) == executable


@pytest.mark.parametrize(
    "commit,side,path,result,dirty",
    [
        ("bab66b4", "as of", "c/c1.txt", "c1\nc1\n", ""),
        ("bab66b4", "before", "c/c1.txt", "c1\n", ""),
        ("42e4e7c", "before", "c/c1.txt", "[DEL]", ""),  # delete file
        ("c9ed7bf", "before", "c/c2-2.txt", "c2\nc2\n", ""),  # undo deletion
        ("c9ed7bf", "as of", "c/c2-2.txt", "[NOP]", ""),  # no-op
        ("d2c634a", "as of", "[+x]master.txt", "now executable\n", ""),  # executable flag
        ("d2c634a", "as of", "my_symlink", "a1\n", ""),
        ("bab66b4", "as of", "c/c1.txt", "c1\nc1\n", "unstaged"),  # uncommitted changes go to the trash
        ("bab66b4", "before", "c/c1.txt", "c1\n", "unstaged"),
        ("42e4e7c", "before", "c/c1.txt", "[DEL]", "unstaged"),
        ("bab66b4", "before", "c/c1.txt", "c1\n", "staged"),  # kept in the index, so nothing is lost
    ])
def testRestoreRevisionAtCommit(tempDir, mainWindow, commit, side, path, result, dirty):
    executable = path.startswith("[+x]")
    path = path.removeprefix("[+x]")
    if WINDOWS and (executable or path == "my_symlink"):
        pytest.skip("no file modes or symlinks on Windows")

    wd = unpackRepo(tempDir)
    shell("""
        echo 'different' > c/c1.txt
        echo 'now executable' > master.txt
        chmod +x master.txt
        ln -s a/a1 my_symlink
        git add .
        git commit -m 'edit c1.txt, +x master.txt, add symlink'

        chmod -x master.txt
        ln -sf b/b1.txt my_symlink
        git add .
        git commit -m '-x master.txt, change symlink'
    """, wd)

    pathObj = Path(wd, path)
    if dirty:
        pathObj.write_text("uncommitted change\n")
    if dirty == "staged":
        shell(f"git add {path}", wd)

    rw = mainWindow.openRepo(wd)

    oid = rw.repo[commit].peel(Commit).id
    loc = NavLocator.inCommit(oid, path)
    rw.jump(loc, check=True)

    # Make sure parent directories of c/c*.txt are recreated
    if result not in ["[NOP]", "[DEL]"] and not dirty:
        shutil.rmtree(Path(wd, "c"))

    triggerContextMenuAction(rw.committedFiles.viewport(), f"restore/{side}.+commit")
    if result == "[NOP]":
        acceptQMessageBox(rw, "working copy.+already matches.+revision")
        return

    qmb = findQMessageBox(rw, "restore")
    assert ("uncommitted changes" in qmb.text()) == (dirty == "unstaged")
    qmb.accept()

    # Only changes that exist in the working copy alone go to the trash
    trash = Trash.instance()
    trash.refreshFiles()
    if dirty == "unstaged":
        assert len(trash.trashFiles) == 1
        assert trash.trashFiles[0].name.endswith("---c1.txt")
        assert trash.trashFiles[0].read_text(encoding="utf-8") == "uncommitted change\n"
    else:
        assert trash.trashFiles == []
    if dirty == "staged":
        assert rw.repo.index[path].id == pygit2.hash(b"uncommitted change\n")

    # Make sure we've jumped to the file in the workdir
    assert NavLocator.inUnstaged(path).isSimilarEnoughTo(rw.navLocator)

    if result == "[DEL]":
        assert not pathObj.exists()
        return

    assert pathObj.read_text(encoding="utf-8") == result  # text mode: CRLF on Windows reads as LF
    mode = pathObj.stat().st_mode
    assert bool(mode & 0o100) == executable


@pytest.mark.parametrize("hideWith", ["showUntrackedFiles", "exclude"])
def testRestoreRevisionBacksUpHiddenUntrackedFile(tempDir, mainWindow, hideWith):
    wd = unpackRepo(tempDir)
    shell("git rm -q c/c1.txt && git commit -qm 'delete c1'", wd)
    if hideWith == "showUntrackedFiles":
        shell("git config status.showUntrackedFiles no", wd)
    else:
        writeFile(f"{wd}/.git/info/exclude", "c1.txt\n")  # ignored
    writeFile(f"{wd}/c/c1.txt", "untracked\n")

    rw = mainWindow.openRepo(wd)
    oid = rw.repo["bab66b4"].peel(Commit).id
    rw.jump(NavLocator.inCommit(oid, "c/c1.txt"), check=True)
    triggerContextMenuAction(rw.committedFiles.viewport(), "restore/as of.+commit")
    acceptQMessageBox(rw, "restore.+uncommitted changes")
    assert readTextFile(f"{wd}/c/c1.txt") == "c1\nc1\n"

    trash = Trash.instance()
    trash.refreshFiles()
    assert len(trash.trashFiles) == 1
    assert trash.trashFiles[0].read_text(encoding="utf-8") == "untracked\n"


def testRestoreRevisionBacksUpFolderInTheWay(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git rm -q c/c1.txt && git commit -qm 'delete c1'", wd)
    Path(wd, "c", "c1.txt").mkdir(parents=True)
    writeFile(f"{wd}/c/c1.txt/untracked.txt", "untracked\n")

    rw = mainWindow.openRepo(wd)
    oid = rw.repo["bab66b4"].peel(Commit).id
    rw.jump(NavLocator.inCommit(oid, "c/c1.txt"), check=True)
    triggerContextMenuAction(rw.committedFiles.viewport(), "restore/as of.+commit")
    acceptQMessageBox(rw, "restore.+uncommitted changes")
    assert readTextFile(f"{wd}/c/c1.txt") == "c1\nc1\n"

    trash = Trash.instance()
    trash.refreshFiles()
    assert len(trash.trashFiles) == 1
    assert trash.trashFiles[0].read_text(encoding="utf-8") == "untracked\n"


@pytest.mark.skipif(WINDOWS, reason="':' isn't allowed in Windows file names")
def testRestoreRevisionBacksUpFileNamedLikePathspecMagic(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    # As a pathspec, ":/x" would mean "x at the top level"
    Path(wd, ":").mkdir()
    writeFile(f"{wd}/:/x", "v1\n")
    shell("git add -A && git commit -qm v1", wd)
    writeFile(f"{wd}/:/x", "uncommitted change\n")

    rw = mainWindow.openRepo(wd)
    rw.jump(NavLocator.inCommit(rw.repo.head_commit_id, ":/x"), check=True)
    triggerContextMenuAction(rw.committedFiles.viewport(), "restore/as of.+commit")
    acceptQMessageBox(rw, "restore.+uncommitted changes")
    assert readTextFile(f"{wd}/:/x") == "v1\n"

    trash = Trash.instance()
    trash.refreshFiles()
    assert len(trash.trashFiles) == 1
    assert trash.trashFiles[0].read_text(encoding="utf-8") == "uncommitted change\n"


def testRestoreRevisionCanceledShowsChangesItFound(tempDir, mainWindow):
    """
    Restoring a file runs git status to see if it has uncommitted changes.
    If the user cancels, GF must still show the changes that git status saw.
    """
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    assert qlvGetRowData(rw.dirtyFiles) == []

    writeFile(f"{wd}/master.txt", "changed behind GF's back\n")  # No refresh

    oid = Oid(hex="58be4659bb571194ed4562d04b359d26216f526e")
    rw.jump(NavLocator.inCommit(oid, "master.txt"), check=True)
    triggerContextMenuAction(rw.committedFiles.viewport(), "restore/as of.+commit")
    rejectQMessageBox(rw, "restore.+uncommitted changes")
    assert readTextFile(f"{wd}/master.txt") == "changed behind GF's back\n"
    assert rw.repoModel.numUncommittedChanges == 1

    rw.jump(NavLocator.inUnstaged("master.txt"), check=True)
    assert qlvGetRowData(rw.dirtyFiles) == ["master.txt"]


def testRevertCommittedFile(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)

    oid = Oid(hex="58be4659bb571194ed4562d04b359d26216f526e")
    loc = NavLocator.inCommit(oid, "master.txt")
    rw.jump(loc, check=True)

    assert b"On master\nOn master\n" == readFile(f"{wd}/master.txt")

    triggerContextMenuAction(rw.committedFiles.viewport(), "revert")
    acceptQMessageBox(rw, "revert.+patch")
    assert rw.navLocator.isSimilarEnoughTo(NavLocator.inUnstaged("master.txt"))

    # Make sure revert actually worked
    assert "On master\n" == readTextFile(f"{wd}/master.txt")


def testRevertDeletedFile(tempDir, mainWindow):
    path = "a/a1"
    contents = "a1\n"

    wd = unpackRepo(tempDir)
    shell(f"git rm {path} && git commit -m'test delete'", wd)

    rw = mainWindow.openRepo(wd)
    assert not Path(wd, path).exists()
    rw.jump(NavLocator.inCommit(rw.repo.head_commit_id, path), check=True)
    triggerContextMenuAction(rw.committedFiles.viewport(), "revert")
    acceptQMessageBox(rw, "revert.+patch")
    assert NavLocator.inUnstaged(path).isSimilarEnoughTo(rw.navLocator)
    assert readTextFile(f"{wd}/{path}") == contents


def testRevertRenamedFile(tempDir, mainWindow):
    path1 = "a/a1"
    path2 = "newname"
    contents = "a1\n"

    wd = unpackRepo(tempDir)
    shell(f"git mv {path1} {path2} && git commit -m'test rename'", wd)

    rw = mainWindow.openRepo(wd)
    assert not Path(wd, path1).exists()
    assert Path(wd, path2).exists()
    rw.jump(NavLocator.inCommit(rw.repo.head_commit_id, path2), check=True)
    triggerContextMenuAction(rw.committedFiles.viewport(), "revert")
    acceptQMessageBox(rw, "revert.+patch")
    assert NavLocator.inUnstaged(path1).isSimilarEnoughTo(rw.navLocator)
    assert readTextFile(f"{wd}/{path1}") == contents


@requiresFileModes
def testRevertModeChangedFile(tempDir, mainWindow):
    path = "a/a1"

    wd = unpackRepo(tempDir)
    shell(f"chmod 777 {path} && git commit -am'test chmod'", wd)

    rw = mainWindow.openRepo(wd)
    assert fileHasUserExecutableBit(f"{wd}/{path}")
    rw.jump(NavLocator.inCommit(rw.repo.head_commit_id, path), check=True)
    triggerContextMenuAction(rw.committedFiles.viewport(), "revert")
    acceptQMessageBox(rw, "revert.+patch")
    assert NavLocator.inUnstaged(path).isSimilarEnoughTo(rw.navLocator)
    assert not fileHasUserExecutableBit(f"{wd}/{path}")


def testCannotRevertCommittedFileIfNowDeleted(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    assert not Path(wd, "c/c2.txt").exists()

    commitId = Oid(hex="1203b03dc816ccbb67773f28b3c19318654b0bc8")
    rw.jump(NavLocator.inCommit(commitId, "c/c2.txt"), check=True)

    triggerContextMenuAction(rw.committedFiles.viewport(), "revert")
    rejectQMessageBox(rw, r"c2\.txt: no such file or directory")
    assert not os.path.exists(f"{wd}/c/c2.txt")


@pytest.mark.parametrize("context", [NavContext.UNSTAGED, NavContext.STAGED])
def testRefreshKeepsMultiFileSelection(tempDir, mainWindow, context):
    wd = unpackRepo(tempDir)
    N = 10
    for i in range(N):
        writeFile(f"{wd}/UNSTAGED{i}", f"dirty{i}")
        writeFile(f"{wd}/STAGED{i}", f"staged{i}")
    shell("git add STAGED*", wd)

    rw = mainWindow.openRepo(wd)
    fl = rw.diffArea.fileListByContext(context)
    fl.selectAll()
    rw.refreshRepo()
    assert list(fl.selectedPaths()) == [f"{context.name}{i}" for i in range(N)]


def testSearchFileList(tempDir, mainWindow):
    oid = Oid(hex="83834a7afdaa1a1260568567f6ad90020389f664")

    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    fileList = rw.committedFiles
    searchBar = fileList.searchBar

    rw.jump(NavLocator.inCommit(oid))
    assert fileList.isVisible()
    fileList.setFocus()
    QTest.keySequence(fileList, QKeySequence.StandardKey.Find)

    assert searchBar.isVisible()
    searchBar.lineEdit.setText(".txt")
    QTest.qWait(0)
    assert not searchBar.isRed()

    # Match main window Edit → Find Next/Previous (F3 on non-macOS; StandardKey on macOS).
    keyNext = GlobalShortcuts.findNext[0]
    keyPrev = GlobalShortcuts.findPrevious[0]

    assert qlvGetSelection(fileList) == ["a/a1.txt"]
    QTest.keySequence(searchBar, keyNext)
    assert qlvGetSelection(fileList) == ["a/a2.txt"]
    QTest.keySequence(searchBar, keyNext)
    assert qlvGetSelection(fileList) == ["master.txt"]
    QTest.keySequence(searchBar, keyNext)
    assert qlvGetSelection(fileList) == ["a/a1.txt"]  # wrap around
    QTest.keySequence(searchBar, keyPrev)
    assert qlvGetSelection(fileList) == ["master.txt"]

    searchBar.lineEdit.setText("a2")
    QTest.qWait(0)
    assert qlvGetSelection(fileList) == ["a/a2.txt"]

    searchBar.lineEdit.setText("bogus")
    QTest.qWait(0)
    assert searchBar.isRed()

    for nextOrPrev in [keyNext, keyPrev]:
        QTest.keySequence(searchBar, nextOrPrev)
        if SearchBar.MacToolTipQuirks:  # macOS tooltip quirks
            QTest.qWait(0)

        dismissToolTip("no results")
        assert searchBar.isRed()

    fileList.setFocus()
    QTest.keyClick(fileList, Qt.Key.Key_Escape)
    assert not searchBar.isVisible()


def testHoldingCtrlInFileListSearchWontExtendSelection(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/001.txt", "hello1")
    writeFile(f"{wd}/002.txt", "hello2")
    writeFile(f"{wd}/003.txt", "hello3")

    rw = mainWindow.openRepo(wd)
    fileList = rw.dirtyFiles
    searchBar = fileList.searchBar
    assert list(fileList.selectedPaths()) == ["001.txt"]

    searchBar.popUp()
    searchBar.lineEdit.setFocus()

    # Press Ctrl+V to paste in "003" and hold Ctrl for a little while
    QApplication.clipboard().setText("003")
    QTest.keyPress(searchBar.lineEdit, Qt.Key.Key_Control)
    QTest.keyClick(searchBar.lineEdit, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)

    # Wait for search results to come in (still holding down Ctrl)
    QTest.qWait(0)
    assert searchBar.rawSearchTerm == "003"
    assert searchBar.provider.isGoodAndNonEmpty()

    # Let go of Ctrl
    assert QGuiApplication.keyboardModifiers() == Qt.KeyboardModifier.ControlModifier, "ctrl should still be held"
    QTest.keyRelease(searchBar.lineEdit, Qt.Key.Key_Control)

    # Only a single item must be selected
    assert list(fileList.selectedPaths()) == ["003.txt"]


def testSearchFileListElidedTerm(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/aaaafirst", "first")
    writeFile(f"{wd}/WWWWWWWWWWWWWWWWWWWWWWW_elided_WWWWWWWWWWWWWWWWWWWWWWW", "hello")

    mainWindow.resize(800, 600)
    rw = mainWindow.openRepo(wd)

    assert "W_elided_W" not in rw.navLocator.path

    rw.dirtyFiles.setFocus()
    QTest.keySequence(rw, QKeySequence.StandardKey.Find)
    assert rw.dirtyFiles.searchBar.isVisible()
    rw.dirtyFiles.searchBar.lineEdit.setText("elided")
    QTest.qWait(0)  # give search bar time to fire the search signal

    assert "W_elided_W" in rw.navLocator.path


def testSearchEmptyFileList(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git commit --allow-empty -m'EMPTY COMMIT'", wd)

    rw = mainWindow.openRepo(wd)
    fileList = rw.committedFiles
    searchBar = fileList.searchBar

    rw.jump(NavLocator.inCommit(rw.repo.head_commit_id), check=True)
    assert fileList.isVisible()
    assert not qlvGetRowData(fileList)
    fileList.setFocus()
    QTest.keySequence(rw, QKeySequence.StandardKey.Find)

    assert searchBar.isVisible()
    searchBar.lineEdit.setText("blah.txt")
    QTest.qWait(0)
    assert searchBar.isRed()

    keyNext = GlobalShortcuts.findNext[0]
    keyPrev = GlobalShortcuts.findPrevious[0]
    for nextOrPrev in [keyNext, keyPrev]:
        QTest.keySequence(searchBar, nextOrPrev)
        if SearchBar.MacToolTipQuirks:  # macOS tooltip quirks
            QTest.qWait(0)
        dismissToolTip("no results")
        assert searchBar.isRed()


def testReevaluateFileListSearchTermAcrossCommits(tempDir, mainWindow):
    needle = "2.txt"

    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    fileList = rw.committedFiles
    searchBar = fileList.searchBar

    # Go to head commit and start a file search
    rw.jump(NavLocator.inRef("HEAD"))
    assert fileList.isVisible()
    fileList.setFocus()
    QTest.keySequence(rw, QKeySequence.StandardKey.Find)
    assert searchBar.isVisible()
    searchBar.lineEdit.setText(needle)
    QTest.qWait(0)

    # Walk through all the commits in the graph while the search bar is still open.
    # This forces the search bar to reevaluate its search term.
    hits = 0
    for _i in range(rw.graphView.currentIndex().row(), rw.graphView.model().rowCount()):
        assert searchBar.isVisible()
        assert searchBar.lineEdit.text() == needle

        fileNames = qlvGetRowData(fileList)
        anyHighlighted = any(needle in f for f in fileNames)
        hits += [0, 1][anyHighlighted]

        # After reevaluation, the 'red' property must be updated
        assert searchBar.isRed() == (not anyHighlighted)

        # Search term reevaluation must not touch the current selection.
        assert fileList.currentIndex().row() == 0

        # Move to next commit
        rw.graphView.setFocus()
        QTest.keyClick(rw.graphView, Qt.Key.Key_Down)
        QTest.qWait(0)

    assert hits > 0, "bad test! filename needle not found in any of the commits!"


def testOpenRevisionsInExternalEditor(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("""
        echo 'staged in workdir' > a/a1
        git add a/a1
        echo 'modified in workdir' > a/a1
    """, wd)

    rw = mainWindow.openRepo(wd)
    rw.jump(NavLocator.inCommit(Oid(hex="49322bb17d3acc9146f98c97d078513228bbf3c0"), "a/a1"), check=True)

    scratchPath = f"{tempDir.name}/external editor scratch file.txt"
    editorCommand = getShimCommand("editor.py", scratchPath)
    GFApplication.applyPrefs(externalEditor=editorCommand)

    def getRevisionPath():
        return readTextFile(scratchPath, wait=True, unlink=True).strip()

    # Now open the file in our shim
    # Workdir revision
    triggerContextMenuAction(rw.committedFiles.viewport(), r"open.+in editor.py/current")
    revisionPath = getRevisionPath()
    assert Path(wd, "a/a1").samefile(revisionPath)

    # New revision
    triggerContextMenuAction(rw.committedFiles.viewport(), r"open.+in editor.py/before.+commit")
    acceptQMessageBox(rw, "file did.?n.t exist")

    # Old revision
    triggerContextMenuAction(rw.committedFiles.viewport(), r"open.+in editor.py/as of.+commit")
    revisionPath = getRevisionPath()
    assert "a1@49322bb" in revisionPath
    assert readTextFile(revisionPath).strip() == "a1"

    # HEAD revision (of a file with workdir modifications)
    rw.jump(NavLocator.inUnstaged("a/a1"), check=True)
    triggerContextMenuAction(rw.dirtyFiles.viewport(), "edit head version in.+editor.py")
    revisionPath = getRevisionPath()
    assert readTextFile(revisionPath).strip() == "a1"


def testOpenFileInExternalDiffTool(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    rw.jump(NavLocator.inCommit(Oid(hex="7f822839a2fe9760f386cbbbcb3f92c5fe81def7"), "b/b2.txt"), check=True)

    scratchPath = f"{tempDir.name}/external editor scratch file.txt"
    editorCommand = getShimCommand("editor.py", scratchPath, "$L", "$R")

    GFApplication.applyPrefs(externalDiff=editorCommand)
    triggerContextMenuAction(rw.committedFiles.viewport(), "open diff in editor.py")
    scratchText = readFile(scratchPath, wait=True, unlink=True).decode("utf-8")
    assert "[OLD]b2@59706a1.txt" in scratchText
    assert "[NEW]b2@7f82283.txt" in scratchText


# Cover all FileList subclasses (unstaged, staged, committed)
@pytest.mark.parametrize("locator", [
    NavLocator.inUnstaged("a/a1.txt"),
    NavLocator.inStaged("a/a1.txt"),
    NavLocator.inCommit(Oid(hex="c070ad8c08840c8116da865b2d65593a6bb9cd2a"), "a/a1.txt"),
])
def testOpenFileInQDesktopServices(tempDir, mainWindow, locator):
    wd = unpackRepo(tempDir)
    reposcenario.fileWithStagedAndUnstagedChanges(wd)

    rw = mainWindow.openRepo(wd)
    rw.jump(locator, check=True)
    fileList = rw.diffArea.fileListByContext(locator.context)
    pattern = "edit in external editor" if locator.context.isWorkdir() else "open file in/working copy"

    with MockDesktopServicesContext() as services:
        triggerContextMenuAction(fileList.viewport(), pattern)

        url = services.urls[-1]
        assert url.isLocalFile()
        assert Path(url.toLocalFile()) == Path(wd, "a/a1.txt")


@pytest.mark.parametrize("osCanEdit", [True, False])
@pytest.mark.parametrize("name", [
    "build.bat",
    ".bat",
    "setup.sh",
    pytest.param("profile.terminal", marks=pytest.mark.skipif(not MACOS, reason="macOS only")),
])
def testDontOpenRunnableFileInQDesktopServices(tempDir, mainWindow, monkeypatch, name, osCanEdit):
    from gitfourchette.exttools import toolprocess

    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/{name}", "echo hello")
    if not name.endswith(".terminal"):  # Terminal runs .terminal files without the exec bit
        os.chmod(f"{wd}/{name}", 0o755)  # Windows goes by the extension instead

    edited = []
    monkeypatch.setattr(toolprocess, "editInSystemTextEditor", lambda path: edited.append(path) or osCanEdit)

    rw = mainWindow.openRepo(wd)
    rw.jump(NavLocator.inUnstaged(name), check=True)

    blockedMessage = r"is an executable file.+please set an editor"

    with MockDesktopServicesContext() as services:
        triggerContextMenuAction(rw.dirtyFiles.viewport(), "edit in external editor")
        assert not services.urls
        assert [Path(p) for p in edited] == [Path(wd, name)]
        if osCanEdit:
            with pytest.raises(KeyError):
                findQMessageBox(rw, blockedMessage)
        else:
            rejectQMessageBox(rw, blockedMessage)


@pytest.mark.parametrize(["name", "ext"], [
    ("build.bat", ".bat"),
    ("BUILD.BAT", ".bat"),
    (".bat", ".bat"),
    ("evil.bat ", ".bat"),
    ("evil.bat.", ".bat"),
    ("notes.bat.txt", ".txt"),
    ("evil.txt.bat", ".bat"),
    ("archive.tar.gz", ".gz"),
    ("Makefile", ""),
])
def testWindowsExtension(name, ext):
    from gitfourchette.exttools.toolprocess import windowsExtension
    assert windowsExtension(name) == ext


@requiresFlatpak
def testEditFileInMissingFlatpak(tempDir, mainWindow):
    GFApplication.applyPrefs(externalDiff="flatpak run org.gitfourchette.BogusEditorName $L $R")

    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    rw.jump(NavLocator.inCommit(Oid(hex="7f822839a2fe9760f386cbbbcb3f92c5fe81def7"), "b/b2.txt"), check=True)

    triggerContextMenuAction(rw.committedFiles.viewport(), "open diff in org.gitfourchette.BogusEditorName")
    qmb = waitForQMessageBox(rw, "couldn.t start flatpak .*org.gitfourchette.BogusEditorName")
    qmb.accept()


def testFileListToolTip(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    reposcenario.fileWithStagedAndUnstagedChanges(wd)
    writeFile(f"{wd}/newexe", "okay\n")
    os.chmod(f"{wd}/newexe", 0o777)
    rw = mainWindow.openRepo(wd)

    def search(pattern):
        return re.search(pattern, tip, re.I)

    assert NavLocator.inUnstaged("a/a1.txt").isSimilarEnoughTo(rw.navLocator)
    tip = rw.dirtyFiles.currentIndex().data(Qt.ItemDataRole.ToolTipRole)
    assert search(r"name:.+a/a1.txt")
    assert search(r"status:.+modified")
    assert search(r"blob hash:.+2051170.+5ccdb87")

    # look at staged counterpart of current index
    tip = rw.stagedFiles.model().index(0, 0).data(Qt.ItemDataRole.ToolTipRole)
    assert search(r"name:.+a/a1.txt")
    assert search(r"status:.+modified")
    assert search(r"also has.+staged.+changes")
    assert search(r"blob hash:.+15fae9e.+2051170")
    assert search(r"size:.+17 bytes")

    # Look at newexe's tooltip before loading the patch
    tip = rw.dirtyFiles.model().index(1, 0).data(Qt.ItemDataRole.ToolTipRole)
    assert search(r"name:.+newexe")
    assert search(r"status:.+untracked")
    assert search(r"file mode:.+executable") or WINDOWS  # skip mode on windows

    # Load newexe's patch. This will enrich the delta and the tooltip will be more up to date.
    rw.jump(NavLocator.inUnstaged("newexe"), check=True)
    tip = rw.dirtyFiles.currentIndex().data(Qt.ItemDataRole.ToolTipRole)
    assert search(r"name:.+newexe")
    assert search(r"status:.+untracked")
    assert search(r"file mode:.+executable") or WINDOWS  # skip mode on windows
    assert search(r"blob hash:.+0000000.+dcf02b2")  # hash resolved after loading the patch

    rw.jump(NavLocator.inCommit(Oid(hex="ce112d052bcf42442aa8563f1e2b7a8aabbf4d17"), "c/c2-2.txt"), check=True)
    tip = rw.committedFiles.currentIndex().data(Qt.ItemDataRole.ToolTipRole)
    assert search(r"old name:.+c/c2.txt")
    assert search(r"new name:.+c/c2-2.txt")
    assert search(r"status:.+renamed")
    assert search(r"similarity:")

    # Look at file size/blob ID in a committed file without loading the patch in DiffView
    rw.jump(NavLocator.inCommit(Oid(hex="83834a7afdaa1a1260568567f6ad90020389f664"), "a/a1.txt"), check=True)
    tip = rw.committedFiles.model().index(1, 0).data(Qt.ItemDataRole.ToolTipRole)  # a/a2.txt, not the current file
    assert search(r"blob hash:.+0000000.+9653611")
    assert search(r"size:.+6 bytes")


def testFileListToolTipConflict(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    reposcenario.statelessConflictingChange(wd)
    rw = mainWindow.openRepo(wd)

    def search(pattern):
        return re.search(pattern, tip, re.I)

    assert NavLocator.inUnstaged("a/a1.txt").isSimilarEnoughTo(rw.navLocator)
    tip = rw.dirtyFiles.currentIndex().data(Qt.ItemDataRole.ToolTipRole)

    assert search(r"merge conflict")
    assert search(r"modified by both")
    assert not search(r"blob hash")


def testFileListCopyPath(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)

    # Copy no paths
    rw.dirtyFiles.setFocus()
    QTest.keySequence(rw.committedFiles, "Ctrl+C")
    clipped = QApplication.clipboard().text()
    assert not clipped

    # Prepare multiple changed paths
    Path(wd, "a/a1").unlink()
    writeFile(f"{wd}/a/new", "unstaged change")
    writeFile(f"{wd}/master.txt", "unstaged change")
    rw.refreshRepo()

    # Copy multiple paths in unstaged files
    rw.dirtyFiles.setFocus()
    rw.dirtyFiles.selectAll()
    QTest.keySequence(rw.committedFiles, "Ctrl+C")
    clipped = QApplication.clipboard().text()
    lines = clipped.strip().splitlines()
    for line, relPath in zip(lines, ["a/a1", "a/new", "master.txt"], strict=True):
        assert Path(wd, relPath).resolve() == Path(line).resolve()

    # Copy single path in a commit
    rw.jump(NavLocator.inCommit(Oid(hex="ce112d052bcf42442aa8563f1e2b7a8aabbf4d17"), "c/c2-2.txt"), check=True)
    rw.committedFiles.setFocus()
    QTest.keySequence(rw.committedFiles, "Ctrl+C")
    clipped = QApplication.clipboard().text()
    assert Path(wd, "c/c2-2.txt").resolve() == Path(clipped).resolve()


def testFileListChangePathDisplayStyle(tempDir, mainWindow):
    wd = unpackRepo(tempDir)

    # For coverage: cover all rendering paths in FileListDelegate
    writeFile(f"{wd}/hello/there/file.txt", "hello")
    writeFile(f"{wd}/hello/world/ridiculously_long_file_name_that_will_be_elided.txt", "hello")
    writeFile(f"{wd}/ridiculously_long_file_name_that_will_be_elided.txt", "hello")
    writeFile(f"{wd}/ridiculously_long_directory_name_that_will_be_elided/another_ridiculously_long_directory_name_that_will_be_elided/file.txt", "hello")
    writeFile(f"{wd}/ridiculously_long_directory_name_that_will_be_elided/ridiculously_long_file_name_that_will_be_elided.txt", "hello")
    writeFile(f"{wd}/ridiculously_long_directory_name_that_will_be_elided/file.txt", "hello")

    mainWindow.resize(800, 600)
    rw = mainWindow.openRepo(wd)

    rw.jump(NavLocator.inUnstaged("hello/there/file.txt"), check=True)

    fileList = rw.dirtyFiles
    fileList.setFocus()
    assert "hello/there/file.txt" == qlvGetRowData(fileList)[0]

    elideRight = Qt.TextElideMode.ElideRight
    elideMiddle = Qt.TextElideMode.ElideMiddle

    for caption, (expectedDisplay, expectedElideMode) in {
        "name only": ("file.txt", elideMiddle),
        "full": ("hello/there/file.txt", elideMiddle),
        "abbreviate directories": ("h/t/file.txt", elideMiddle),
        "name first": ("file.txt\0 hello/there", elideRight),
    }.items():
        triggerContextMenuAction(fileList.viewport(), f"path display style/{caption}")
        fileList.viewport().update()
        assert expectedDisplay == qlvGetRowData(fileList)[0]
        assert expectedElideMode == fileList.textElideMode()


@pytest.mark.parametrize("forceQDesktopServices", [False, True])
def testFileListShowInFolder(tempDir, mainWindow, monkeypatch, forceQDesktopServices):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)

    rw.jump(NavLocator.inCommit(Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b"), "c/c2-2.txt"), check=True)
    assert ["c/c2-2.txt"] == qlvGetRowData(rw.committedFiles)
    triggerContextMenuAction(rw.committedFiles.viewport(), "open folder")
    rejectQMessageBox(rw, "file doesn.t exist at this path anymore")

    rw.jump(NavLocator.inCommit(Oid(hex="f73b95671f326616d66b2afb3bdfcdbbce110b44"), "a/a1"), check=True)
    assert ["a/a1"] == qlvGetRowData(rw.committedFiles)

    with MockShowInFolderContext(monkeypatch, forceQDesktopServices) as getPath:
        triggerContextMenuAction(rw.committedFiles.viewport(), "open folder")

        fromDesktopServices, path = getPath()

        if fromDesktopServices:
            assert Path(wd, "a").samefile(path)
        else:
            assert not forceQDesktopServices
            assert Path(wd, "a/a1").samefile(path)


@pytest.mark.parametrize("clickType", ["middle", "double"])
def testSpecialClickToStageFile(tempDir, mainWindow, clickType):
    wd = unpackRepo(tempDir)
    reposcenario.fileWithStagedAndUnstagedChanges(wd)
    rw = mainWindow.openRepo(wd)

    from gitfourchette import settings

    initialStatus = rw.repo.status()
    assert initialStatus == {'a/a1.txt': FileStatus.INDEX_MODIFIED | FileStatus.WT_MODIFIED}

    # Special-clicking has no effect as long as the setting is off (by default)
    assert initialStatus == rw.repo.status()

    # Enable special-click to stage
    setattr(settings.prefs, f"{clickType}ClickFileList", FileListClick.Stage)

    clickPos = QPoint(2, 2)

    # Unstage file by special-clicking
    mouseSpecialClick(rw.stagedFiles.viewport(), clickType, clickPos)
    assert rw.repo.status() == {'a/a1.txt': FileStatus.WT_MODIFIED}

    # Stage file by special-clicking
    mouseSpecialClick(rw.dirtyFiles.viewport(), clickType, clickPos)
    assert rw.repo.status() == {'a/a1.txt': FileStatus.INDEX_MODIFIED}

    # For coverage: attempt a special click in a past commit, this should be a no-op
    triggerMenuAction(mainWindow.menuBar(), "view/go to head commit")
    assert rw.committedFiles.isVisible()
    mouseSpecialClick(rw.committedFiles.viewport(), clickType, clickPos)
    assert rw.repo.status() == {'a/a1.txt': FileStatus.INDEX_MODIFIED}


@pytest.mark.parametrize("click", ["middle", "double"])
@pytest.mark.parametrize("action", [v for v in FileListClick if v != FileListClick.Stage])
def testFileListSpecialClickActions(tempDir, mainWindow, click, action, monkeypatch):
    scratchPath = f"{tempDir.name}/external diff tool scratch file.txt"
    editorCommand = getShimCommand("editor.py", scratchPath, "$L", "$R")

    GFApplication.applyPrefs(externalDiff=editorCommand, **{f"{click}ClickFileList": action})

    wd = unpackRepo(tempDir)
    reposcenario.fileWithStagedAndUnstagedChanges(wd)
    rw = mainWindow.openRepo(wd)

    clickPos = QPoint(2, 2)
    selectedPath = Path(wd, "a/a1.txt")

    # Unstage file by special-clicking
    with MockShowInFolderContext(monkeypatch) as getPath:
        mouseSpecialClick(rw.stagedFiles.viewport(), click, clickPos)

    if action == FileListClick.Nothing:
        pass
    elif action == FileListClick.Blame:
        blameWindow = findWindow(r"Blame.+a\/a1\.txt", BlameWindow)
        blameWindow.close()
    elif action == FileListClick.Edit:
        fromDesktopServices, path = getPath()
        assert fromDesktopServices
        assert selectedPath.samefile(path)
    elif action == FileListClick.DiffTool:
        paths = readTextFile(scratchPath, wait=True).strip().splitlines()
        assert paths[0].endswith("[HEAD]a1@c9ed7bf.txt")
        assert paths[1].endswith("[STAGED]a1.txt")
        Path(paths[0]).unlink()
        Path(paths[1]).unlink()
    elif action == FileListClick.Folder:
        fromDesktopServices, path = getPath()
        if fromDesktopServices:
            assert selectedPath.parent.samefile(path)
        else:
            assert selectedPath.samefile(path)
    else:
        raise NotImplementedError(f"unknown action {action}")


def testGrayOutStageButtonsAfterDiscardingOnlyFile(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/SomeNewFile.txt", "hi")
    rw = mainWindow.openRepo(wd)

    assert NavLocator.inUnstaged("SomeNewFile.txt").isSimilarEnoughTo(rw.navLocator)
    assert rw.diffArea.stageButton.isEnabled()
    assert rw.diffArea.discardButton.isEnabled()
    assert not rw.diffArea.unstageButton.isEnabled()

    rw.diffArea.discardButton.click()
    acceptQMessageBox(rw, "discard")

    assert not rw.diffArea.stageButton.isEnabled()
    assert not rw.diffArea.discardButton.isEnabled()
    assert not rw.diffArea.unstageButton.isEnabled()


@pytest.mark.parametrize("saveTo", [".gitignore", ".git/info/exclude"])
def testIgnorePattern(tempDir, mainWindow, saveTo):
    relPath = "a/SomeNewFile.txt"

    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/.AAA_First", "hi")
    writeFile(f"{wd}/zzz_Last", "hi")
    writeFile(f"{wd}/{relPath}", "hi")

    rw = mainWindow.openRepo(wd)
    rw.jump(NavLocator.inUnstaged(relPath), check=True)
    assert not Path(wd, ".gitignore").exists()
    assert ".gitignore" not in qlvGetRowData(rw.dirtyFiles)
    assert relPath in qlvGetRowData(rw.dirtyFiles)

    triggerContextMenuAction(rw.dirtyFiles.viewport(), "ignore")

    dlg = findQDialog(rw, "ignore", t=IgnorePatternDialog)
    assert dlg.excludePath == ".gitignore"
    qcbSetIndex(dlg.ui.fileEdit, saveTo)
    dlg.accept()

    # Dialog must not leak
    QTest.qWait(0)
    assert rw.findChild(IgnorePatternDialog) is None

    # File must be gone
    assert relPath not in qlvGetRowData(rw.dirtyFiles)
    assert rw.navLocator.path != relPath

    if saveTo == ".gitignore":
        assert ".gitignore" in qlvGetRowData(rw.dirtyFiles)
        assert NavLocator.inUnstaged(".gitignore").isSimilarEnoughTo(rw.navLocator)
    else:
        assert ".gitignore" not in qlvGetRowData(rw.dirtyFiles)


def testIgnorePatternBadEncodingInExistingGitignore(tempDir, mainWindow):
    # Comment would cause error if decoded as UTF-8
    # While we're here, CRLF + no linebreak at end
    trickyData = "zzz*\r\n#Galápagos™".encode("cp1252")

    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/.gitignore", trickyData)
    writeFile(f"{wd}/.AAA_First", "hi")
    writeFile(f"{wd}/zzz_Last", "hi")
    writeFile(f"{wd}/ignórame", "hi")

    rw = mainWindow.openRepo(wd)
    assert set(qlvGetRowData(rw.dirtyFiles)) == {".AAA_First", ".gitignore", "ignórame"}

    rw.jump(NavLocator.inUnstaged("ignórame"), check=True)
    triggerContextMenuAction(rw.dirtyFiles.viewport(), "ignore")
    findQDialog(rw, "ignore", t=IgnorePatternDialog).accept()

    # Our new pattern must be applied and the existing pattern should still work
    assert set(qlvGetRowData(rw.dirtyFiles)) == {".AAA_First", ".gitignore"}


@pytest.mark.parametrize(["userPattern", "isValid"], [
    ("a/SomeNewFile.txt", True),
    ("SomeNewFile.txt", True),
    ("*SomeNewFile*", True),
    ("*.txt", True),
    ("a", True),
    ("b", False),
    ("", False),
])
def testIgnorePatternValidation(tempDir, mainWindow, userPattern, isValid):
    relPath = "a/SomeNewFile.txt"

    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/{relPath}", "hi")

    rw = mainWindow.openRepo(wd)
    rw.jump(NavLocator.inUnstaged(relPath), check=True)
    triggerContextMenuAction(rw.dirtyFiles.viewport(), "ignore")

    dlg: IgnorePatternDialog = rw.findChild(IgnorePatternDialog)
    dlg.ui.patternEdit.setEditText(userPattern)

    QTest.qWait(0)
    validatorNotification: QAction = dlg.findChild(QAction, "ValidatorMultiplexerLineEditAction")
    assert isValid == (not validatorNotification.isVisible())
    dlg.accept()

    assert isValid == (relPath not in qlvGetRowData(rw.dirtyFiles))


def testConfirmBatchOperationManyFilesSelected(tempDir, mainWindow):
    scratchPath = f"{tempDir.name}/external editor scratch file.txt"
    editorCommand = getShimCommand("editor.py", scratchPath, "$L", "$R")
    GFApplication.applyPrefs(externalDiff=editorCommand)

    wd = unpackRepo(tempDir)

    # For coverage of different failure paths:
    # - delete a file
    # - create a bunch of new files
    Path(wd, "a/a1").unlink()
    for i in range(10):
        writeFile(f"{wd}/batch{i}.txt", f"hello{i}")

    # Include one change that will work
    writeFile(f"{wd}/master.txt", "this one will work")

    rw = mainWindow.openRepo(wd)
    rw.diffArea.dirtyFiles.selectAll()
    triggerContextMenuAction(rw.diffArea.dirtyFiles.viewport(), "open.+editor.py")

    # Accept
    acceptQMessageBox(rw, "really open.+12 files.+in editor.py")

    # Dismiss errors
    acceptQMessageBox(rw, "can.t open external diff tool on a deleted file.+"
                          "can.t open external diff tool on a new file")

    # Make sure we've been able to open the diff tool on master.txt,
    # despite errors on the other files
    assert "master.txt" in readTextFile(scratchPath, wait=True)


def testFileListNaturalSort(tempDir, mainWindow):
    names = [
        "a1",
        "a1z",
        "a2",
        "a10",
        "a10z1z",
        "a10z10",
        "a15",
        "a100",
    ]

    wd = unpackRepo(tempDir)
    for name in names:
        writeFile(f"{wd}/{name}", name)

    rw = mainWindow.openRepo(wd)
    assert qlvGetRowData(rw.dirtyFiles) == names


def testUnstageRenamedFile(tempDir, mainWindow):
    wd = unpackRepo(tempDir)

    shell("""
        echo 'content' > a.txt
        git add a.txt
        git commit -m'initial'
        git mv a.txt b.txt
    """, wd)

    rw = mainWindow.openRepo(wd)

    staged = qlvGetRowData(rw.stagedFiles)
    assert staged == ["b.txt"]

    rw.diffArea.stagedFiles.selectAll()
    triggerContextMenuAction(rw.diffArea.stagedFiles.viewport(), "unstage")

    status = rw.repo.status()
    assert status['a.txt'] == FileStatus.WT_DELETED
    assert status['b.txt'] == FileStatus.WT_NEW


def testCantStageMixedSelection(tempDir, mainWindow):
    wd = unpackRepo(tempDir, "submoroot")

    shell("""
        echo 'content' > hello.txt
        git -C ./submosub reset --hard 6c138ce
    """, wd)

    rw = mainWindow.openRepo(wd)

    rw.dirtyFiles.selectAll()
    menu = summonContextMenu(rw.dirtyFiles.viewport())
    assert findMenuAction(menu, "can.t stage this selection in bulk")
    menu.close()

    shell("git add hello.txt submosub", wd)
    rw.refreshRepo()

    rw.stagedFiles.selectAll()
    menu = summonContextMenu(rw.stagedFiles.viewport())
    assert findMenuAction(menu, "can.t unstage this selection in bulk")
    menu.close()
