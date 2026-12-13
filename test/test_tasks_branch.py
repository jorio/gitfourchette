# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

import itertools
import re

import pygit2
import pytest

from gitfourchette import settings
from gitfourchette.forms.checkoutcommitdialog import CheckoutCommitDialog
from gitfourchette.forms.commitdialog import CommitDialog
from gitfourchette.forms.newbranchdialog import NewBranchDialog
from gitfourchette.forms.resetheaddialog import ResetHeadDialog
from gitfourchette.nav import NavLocator
from gitfourchette.sidebar.sidebarmodel import SidebarItem
from gitfourchette.toolbox import QHintButton, shortHash
from . import reposcenario
from .util import *


@pytest.mark.parametrize("method", ["sidebarmenu", "sidebarkey", "sidebardclick", "shortcut"])
@pytest.mark.parametrize("switch", [False, True])
def testNewBranch(tempDir, mainWindow, method, switch):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    sb = rw.sidebar
    repo = rw.repo

    node = sb.findNodeByKind(SidebarItem.LocalBranchesHeader)

    if method == "sidebarmenu":
        menu = sb.makeNodeMenu(node)
        triggerMenuAction(menu, "new branch")
    elif method == "sidebarkey":
        sb.setFocus()
        sb.selectNode(node)
        QTest.keyPress(sb, Qt.Key.Key_Return)
    elif method == "sidebardclick":
        index = sb.nodeToFilterIndex(node)
        rect = sb.visualRect(index)
        QTest.mouseDClick(sb.viewport(), Qt.MouseButton.LeftButton, pos=rect.topLeft())
    elif method == "shortcut":
        QTest.qWait(0)
        QTest.keySequence(rw, "Ctrl+B")
    else:
        raise NotImplementedError(f"unknown method {method}")

    dlg: NewBranchDialog = findQDialog(rw, "new branch")
    dlg.ui.nameEdit.setText("hellobranch")
    assert dlg.ui.switchToBranchCheckBox.isChecked()
    if not switch:
        dlg.ui.switchToBranchCheckBox.setChecked(False)
    dlg.accept()

    assert repo.branches.local['hellobranch'] is not None
    if switch:
        assert repo.head_branch_shorthand == 'hellobranch'
    else:
        assert repo.head_branch_shorthand == 'master'


def testNewBranchNaming(tempDir, mainWindow):
    """Test that spaces in branch names are automatically replaced with dashes"""
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    sb = rw.sidebar
    repo = rw.repo

    node = sb.findNodeByKind(SidebarItem.LocalBranchesHeader)
    menu = sb.makeNodeMenu(node)
    triggerMenuAction(menu, "new branch")

    dlg: NewBranchDialog = findQDialog(rw, "new branch")
    nameEdit = dlg.ui.nameEdit

    nameEdit.setText("hello branch")

    assert nameEdit.text() == "hello-branch"

    dlg.accept()

    assert 'hello-branch' in repo.branches.local


def testNewBranchThenSwitchBlockedByConflicts(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    reposcenario.statelessConflictingChange(wd)

    rw = mainWindow.openRepo(wd)
    sb = rw.sidebar
    repo = rw.repo

    node = sb.findNodeByKind(SidebarItem.LocalBranchesHeader)
    menu = sb.makeNodeMenu(node)
    triggerMenuAction(menu, "new branch")

    dlg: NewBranchDialog = findQDialog(rw, "new branch")
    dlg.ui.nameEdit.setText("hellobranch")
    assert not dlg.ui.switchToBranchCheckBox.isChecked()
    assert not dlg.ui.switchToBranchCheckBox.isEnabled()
    dlg.accept()

    assert repo.branches.local['hellobranch'] is not None
    assert repo.head_branch_shorthand == 'master'


@pytest.mark.parametrize("branchSettings", [("master", "origin/master"), ("no-parent", "origin/no-parent")])
def testSetUpstreamBranch(tempDir, mainWindow, branchSettings: tuple[str, str]):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    repo = rw.repo

    def isUpstreamBold():
        upstreamIndex = rw.sidebar.indexForRef(f"refs/remotes/{upstreamName}")
        upstreamFont: QFont = upstreamIndex.data(Qt.ItemDataRole.FontRole)
        return upstreamFont is not None and upstreamFont.bold()

    branchName, upstreamName = branchSettings
    isCurrentBranch = branchName == "master"
    upstreamMenuRegex = upstreamName.replace('/', '.')

    assert repo.branches.local[branchName].upstream_name == f"refs/remotes/{upstreamName}"

    node = rw.sidebar.findNodeByRef(f"refs/heads/{branchName}")

    toolTip = rw.sidebar.nodeToFilterIndex(node).data(Qt.ItemDataRole.ToolTipRole)
    assert re.search(rf"{branchName}.+local branch", toolTip, re.IGNORECASE)
    assert (branchName == "master") == bool(re.search(r"checked.out", toolTip, re.IGNORECASE))
    assert re.search(rf"upstream.+{upstreamName}", toolTip, re.IGNORECASE)
    assert not isCurrentBranch or isUpstreamBold()

    # Clear tracking reference
    menu = rw.sidebar.makeNodeMenu(node)
    originMasterAction = findMenuAction(menu, rf"upstream branch/{upstreamMenuRegex}")
    stopTrackingAction = findMenuAction(menu, r"upstream branch/stop tracking")
    assert originMasterAction.isChecked()
    stopTrackingAction.trigger()
    assert repo.branches.local[branchName].upstream is None
    assert not isUpstreamBold()

    # Change tracking back to original upstream branch
    menu = rw.sidebar.makeNodeMenu(node)
    originMasterAction = findMenuAction(menu, rf"upstream branch/{upstreamMenuRegex}")
    notTrackingAction = findMenuAction(menu, r"upstream branch/not tracking")
    assert not originMasterAction.isChecked()
    assert notTrackingAction.isChecked()
    originMasterAction.trigger()
    assert repo.branches.local[branchName].upstream == repo.branches.remote[upstreamName]
    assert not isCurrentBranch or isUpstreamBold()

    # Do that again to cover no-op case
    menu = rw.sidebar.makeNodeMenu(node)
    originMasterAction = findMenuAction(menu, rf"upstream branch/{upstreamMenuRegex}")
    assert originMasterAction.isChecked()
    originMasterAction.trigger()
    assert repo.branches.local[branchName].upstream == repo.branches.remote[upstreamName]
    assert not isCurrentBranch or isUpstreamBold()


@pytest.mark.parametrize("method", ["sidebarmenu", "sidebarkey"])
def testRenameBranch(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    shell("git branch folder1/folder2/leaf", wd)
    rw = mainWindow.openRepo(wd)
    repo = rw.repo

    assert 'master' in repo.branches.local
    assert 'no-parent' in repo.branches.local
    assert 'mainbranch' not in repo.branches.local

    node = rw.sidebar.findNodeByRef("refs/heads/master")
    menu = rw.sidebar.makeNodeMenu(node)

    if method == "sidebarmenu":
        triggerMenuAction(menu, "rename")
    elif method == "sidebarkey":
        rw.sidebar.setFocus()
        rw.sidebar.selectNode(node)
        QTest.keyPress(rw.sidebar, Qt.Key.Key_F2)
    else:
        raise NotImplementedError(f"unknown method {method}")

    dlg = findQDialog(rw, "rename.+branch")
    nameEdit: QLineEdit = dlg.findChild(QLineEdit)
    okButton: QPushButton = dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)

    assert okButton
    assert okButton.isEnabled()

    # Branch name must be pre-selected
    assert nameEdit.selectedText() == "master"

    badNames = [
        # Existing refs or folders
        "no-parent",
        "no-parent/nope",
        "folder1/folder2",
        "folder1",
        "folder1/folder2/leaf/nope",
        # Illegal patterns
        "",
        "@",
        "nope.lock", "nope/", "nope.",
        "nope/.nope", "nope//nope", "nope@{nope", "no..pe",
        ".nope", "/nope", "-nope",
        "no~pe", "no^pe", "no:pe", "no[pe", "no?pe", "no*pe", "no\\pe",
        "nul", "nope/nul", "nul/nope", "lpt3", "com2",
    ]
    fixableNames = [
        # Illegal patterns that can be automatically fixed by the input field
        "no pe",
    ]
    for bad in badNames:
        nameEdit.setText(bad)
        assert not okButton.isEnabled(), f"name shouldn't pass validation: {bad}"
        QTest.qWait(1)  # go through ValidatorMultiplexer's tooltip code path for coverage
    for fixable in fixableNames:
        nameEdit.setText(fixable)
        nameEdit.textEdited.emit(fixable)
        assert okButton.isEnabled(), f"name should pass validation: {fixable}"
        QTest.qWait(1)  # go through ValidatorMultiplexer's tooltip code path for coverage

    nameEdit.setText("mainbranch")
    assert okButton.isEnabled()

    dlg.accept()

    assert 'master' not in repo.branches.local
    assert 'mainbranch' in repo.branches.local


def testRenameBranchInFolder(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git branch folder1/folder2/leaf", wd)
    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/heads/folder1/folder2/leaf")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "rename")

    dlg = findQDialog(rw, "rename.+branch")
    nameEdit: QLineEdit = dlg.findChild(QLineEdit)
    okButton: QPushButton = dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)

    assert okButton
    assert okButton.isEnabled()

    # Branch name must be pre-selected
    assert nameEdit.text() == "folder1/folder2/leaf"
    assert nameEdit.selectedText() == "leaf"
    QTest.keyClicks(nameEdit, "feuille")
    assert nameEdit.text() == "folder1/folder2/feuille"

    dlg.accept()
    assert "folder1/folder2/leaf" not in rw.repo.branches.local
    assert "folder1/folder2/feuille" in rw.repo.branches.local


def testRenameBranchIdenticalName(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    repo = rw.repo

    node = rw.sidebar.findNodeByRef("refs/heads/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "rename")

    dlg = findQDialog(rw, "rename.+branch")
    nameEdit: QLineEdit = dlg.findChild(QLineEdit)
    okButton: QPushButton = dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)

    assert nameEdit.text() == "master"
    assert okButton.isEnabled()
    dlg.accept()
    assert 'master' in repo.branches.local


def testRenameBranchKeepsUpstreamStable(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    repo = rw.repo

    node = rw.sidebar.findNodeByRef("refs/heads/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "rename")

    dlg = findQDialog(rw, "rename.+branch")
    dlg.findChild(QLineEdit).setText("master2")
    dlg.accept()
    assert repo.branches.local["master2"].upstream_name == "refs/remotes/origin/master"

    toolTip = rw.sidebar.indexForRef("refs/heads/master2").data(Qt.ItemDataRole.ToolTipRole)
    assert "origin/master" in toolTip


@pytest.mark.parametrize("method", ["sidebarmenu", "sidebarkey"])
@pytest.mark.parametrize("newName", ["newfolder", "folder4", "", "folder1/folder2"])
def testRenameBranchFolder(tempDir, mainWindow, method, newName):
    wd = unpackRepo(tempDir)
    shell("""
        git branch folder1/leaf
        git branch folder1/folder2/leaf
        git branch folder1/folder2/folder3/leaf
        git branch folder1/folder2_donttouchthis/leaf
        git branch folder4/wontclash
    """, wd)
    rw = mainWindow.openRepo(wd)
    repo = rw.repo

    node = rw.sidebar.findNode(lambda n: n.data == "refs/heads/folder1/folder2")
    assert node.kind == SidebarItem.RefFolder

    if method == "sidebarmenu":
        menu = rw.sidebar.makeNodeMenu(node)
        triggerMenuAction(menu, "name")
    elif method == "sidebarkey":
        rw.sidebar.setFocus()
        rw.sidebar.selectNode(node)
        QTest.keyPress(rw.sidebar, Qt.Key.Key_F2)
    else:
        raise NotImplementedError(f"unknown method {method}")

    dlg = findQDialog(rw, "rename.+folder")
    nameEdit: QLineEdit = dlg.findChild(QLineEdit)
    okButton: QPushButton = dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)

    assert okButton
    assert okButton.isEnabled()

    badNames = [
        # Folders with conflicting branch names
        "folder1",
        # Illegal patterns
        "@",
        "nope.lock", "nope/", "nope.",
        "nope/.nope", "nope//nope", "nope@{nope", "no..pe",
        ".nope", "/nope",
        "no~pe", "no^pe", "no:pe", "no[pe", "no?pe", "no*pe", "no\\pe",
        "nul", "nope/nul", "nul/nope", "lpt3", "com2",
    ]
    fixableNames = [
        # Illegal patterns that can be automatically fixed by the input field
        "no pe",
    ]
    for bad in badNames:
        nameEdit.setText(bad)
        assert not okButton.isEnabled(), f"name shouldn't pass validation: {bad}"
        print(bad, "-->", nameEdit.actions()[0].toolTip())
    for fixable in fixableNames:
        nameEdit.setText(fixable)
        assert okButton.isEnabled(), f"name should pass validation: {fixable}"

    nameEdit.setText(newName)
    assert okButton.isEnabled()
    dlg.accept()

    assert f"{newName}/leaf".removeprefix("/") in repo.branches.local
    assert f"{newName}/folder3/leaf".removeprefix("/") in repo.branches.local
    assert "folder1/folder2_donttouchthis/leaf" in repo.branches.local


@pytest.mark.parametrize("method", ["sidebarmenu", "sidebarkey"])
def testDeleteBranch(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    shell("git branch somebranch 6e14752", wd)

    rw = mainWindow.openRepo(wd)
    repo = rw.repo
    node = rw.sidebar.findNodeByRef("refs/heads/somebranch")

    if method == "sidebarmenu":
        menu = rw.sidebar.makeNodeMenu(node)
        triggerMenuAction(menu, "delete")
    elif method == "sidebarkey":
        rw.sidebar.setFocus()
        rw.sidebar.selectNode(node)
        QTest.keyPress(rw.sidebar, Qt.Key.Key_Delete)
    else:
        raise NotImplementedError(f"unknown method {method}")

    qmb = findQMessageBox(rw, "really delete.+branch")
    assert "reachable" not in qmb.text()  # 6e14752 is also on master
    qmb.accept()
    assert "somebranch" not in repo.branches.local


@pytest.mark.parametrize("keptBy", ["", "tag", "worktree", "stash"])
def testDeleteBranchSaysHowManyCommitsBecomeUnreachable(tempDir, mainWindow, keptBy):
    wd = unpackRepo(tempDir)
    shell("""
        git branch topic master
        git switch topic
        git commit --allow-empty -m one
        git commit --allow-empty -m two
        git switch master
    """, wd)

    if keptBy == "tag":  # keep "one" reachable
        shell("git tag keep topic~1", wd)
    elif keptBy == "worktree":  # keep both
        shell(f"git worktree add --detach {tempDir.name}/otherworktree topic", wd)
    elif keptBy == "stash":  # keep neither (treat stashes as transient)
        shell("""
            git switch topic
            echo change >> a/a1.txt
            git stash
            git switch master
        """, wd)
    else:
        assert keptBy == ""

    rw = mainWindow.openRepo(wd)
    triggerMenuAction(rw.sidebar.makeNodeMenu(rw.sidebar.findNodeByRef("refs/heads/topic")), "delete")

    qmb = findQMessageBox(rw, "really delete.+branch")
    if keptBy == "worktree":
        assert "reachable" not in qmb.text()
    elif keptBy == "tag":
        assert re.search(r"\b1 commit\b.+isn.t reachable", qmb.text())
    else:
        assert re.search(r"\b2 commits\b.+aren.t reachable", qmb.text())
    qmb.accept()
    assert "topic" not in rw.repo.branches.local


def testDeleteBranchFolderSaysHowManyCommitsBecomeUnreachable(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("""
        git branch folder/a master
        git switch folder/a
        git commit --allow-empty -m a
        git branch folder/b
        git commit --allow-empty -m a2
        git switch master
    """, wd)

    rw = mainWindow.openRepo(wd)
    node = rw.sidebar.findNode(lambda n: n.data == "refs/heads/folder")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "delete folder")

    # "a" is on both branches: count it once
    acceptQMessageBox(rw, r"really delete.+branch folder.+2 commits\b.+reachable")
    assert "folder/a" not in rw.repo.branches.local


def makeSkewedHistory(tempDir) -> str:
    """
    Make a repo where "feature" ends with 2 commits that are older than
    feature~2 by commit date (like one could produce by reordering commits with
    `git rebase --committer-date-is-author-date`). Here, with a branch "topic"
    at feature~2, `git rev-list --count topic --not feature other` stops too
    early and gives 5 instead of 0.
    """
    wd = initEmptyRepo(tempDir, "skewed", "feature")

    def commit(d: int):
        return f"{jan2000CommitDateEnv(d)} git commit --allow-empty -m {d}"

    shell(f"""
        {"\n".join(commit(i) for i in range(1, 31))}
        git switch -c other feature~5
        {commit(30)}
        git switch feature
        {commit(13)}
        {commit(13)}
    """, wd)

    return wd


@pytest.mark.parametrize("keptBy", ["branch", "worktree"])
def testDeleteBranchIgnoresSkewedCommitDates(tempDir, mainWindow, keptBy):
    wd = makeSkewedHistory(tempDir)
    shell("""
        git branch topic feature~2
        git switch other
    """, wd)  # Only feature reaches topic

    if keptBy == "worktree":
        # Only another worktree's HEAD reaches topic
        shell(f"""
            git worktree add --detach {tempDir.name}/otherworktree feature
            git branch -D feature
        """, wd)
    else:
        assert keptBy == "branch"

    rw = mainWindow.openRepo(wd)
    triggerMenuAction(rw.sidebar.makeNodeMenu(rw.sidebar.findNodeByRef("refs/heads/topic")), "delete")

    qmb = findQMessageBox(rw, "really delete.+branch")
    assert "reachable" not in qmb.text()
    qmb.accept()
    assert "topic" not in rw.repo.branches.local


@pytest.mark.parametrize("commitGraph", [False, True])
def testDeleteBranchCountsLostCommitsDespiteSkewedCommitDates(tempDir, mainWindow, commitGraph):
    wd = makeSkewedHistory(tempDir)

    shell(f"""
        git switch -c topic feature~2
        {jan2000CommitDateEnv(30)} git commit --allow-empty -m lost
        git switch feature
        {"" if commitGraph else "#"}git commit-graph write --reachable
    """, wd)

    rw = mainWindow.openRepo(wd)
    triggerMenuAction(rw.sidebar.makeNodeMenu(rw.sidebar.findNodeByRef("refs/heads/topic")), "delete")

    qmb = findQMessageBox(rw, "really delete.+branch")
    if commitGraph:
        assert re.search(r"\b1 commit\b.+isn.t reachable", qmb.text())
    else:
        assert "reachable" in qmb.text()  # Without a commit-graph, the count may be too high
    qmb.accept()
    assert "topic" not in rw.repo.branches.local


@pytest.mark.parametrize("bIsLost", [False, True])
def testDeleteBranchFolderIgnoresSkewedCommitDates(tempDir, mainWindow, bIsLost):
    wd = makeSkewedHistory(tempDir)
    shell("""
        git branch folder/a feature~2
        git branch folder/b feature~3
        git switch other
    """, wd)  # Only feature reaches a and b

    if bIsLost:
        shell(f"""
            git switch folder/b
            {jan2000CommitDateEnv(30)} git commit --allow-empty -m lost
            git switch other
        """, wd)

    rw = mainWindow.openRepo(wd)
    node = rw.sidebar.findNode(lambda n: n.data == "refs/heads/folder")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "delete folder")

    qmb = findQMessageBox(rw, "really delete.+branch folder")
    assert bIsLost == ("reachable" in qmb.text())
    qmb.accept()
    assert "folder/a" not in rw.repo.branches.local


def testDeleteOrphanBranchSaysItsRootCommitBecomesUnreachable(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("""
        git switch --orphan orphan
        git commit --allow-empty -m root
        git switch master
    """, wd)

    rw = mainWindow.openRepo(wd)
    triggerMenuAction(rw.sidebar.makeNodeMenu(rw.sidebar.findNodeByRef("refs/heads/orphan")), "delete")

    qmb = findQMessageBox(rw, "really delete.+branch")
    assert re.search(r"\b1 commit\b.+isn.t reachable", qmb.text())
    qmb.accept()
    assert "orphan" not in rw.repo.branches.local


@pytest.mark.parametrize("method", ["sidebarmenu", "sidebarkey"])
def testDeleteBranchFolder(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    shell("""
        git branch folder1/leaf
        git branch folder1/folder2/leaf
        git branch folder1/folder2/folder3/leaf
        git branch folder1/folder2_donttouchthis/leaf
        git branch folder4/wontclash
    """, wd)

    rw = mainWindow.openRepo(wd)
    repo = rw.repo
    node = rw.sidebar.findNode(lambda n: n.data == "refs/heads/folder1/folder2")

    if method == "sidebarmenu":
        triggerMenuAction(rw.sidebar.makeNodeMenu(node), "delete folder")
    elif method == "sidebarkey":
        rw.sidebar.setFocus()
        rw.sidebar.selectNode(node)
        QTest.keyPress(rw.sidebar, Qt.Key.Key_Delete)
    else:
        raise NotImplementedError(f"unknown method {method}")

    acceptQMessageBox(rw, "really delete.+branch folder")

    for gone in ["folder1/folder2/leaf", "folder1/folder2/folder3/leaf"]:
        assert gone not in repo.branches.local

    for keep in ["folder1/leaf", "folder1/folder2_donttouchthis/leaf", "folder4/wontclash", "master", "no-parent"]:
        assert keep in repo.branches.local


@pytest.mark.parametrize("method", ["sidebarmenu", "sidebarkey"])
def testDeleteCurrentBranch(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    repo = rw.repo

    assert "master" in repo.branches.local

    node = rw.sidebar.findNodeByRef("refs/heads/master")

    if method == "sidebarmenu":
        menu = rw.sidebar.makeNodeMenu(node)
        triggerMenuAction(menu, "delete")
    elif method == "sidebarkey":
        rw.sidebar.setFocus()
        rw.sidebar.selectNode(node)
        QTest.keyPress(rw.sidebar, Qt.Key.Key_Delete)
    else:
        raise NotImplementedError(f"unknown method {method}")

    acceptQMessageBox(rw, "can.+t delete.+current branch")
    assert "master" in repo.branches.local  # still there


def testDeleteBranchFolderContainingCurrentBranch(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git branch -m master folder1/master", wd)

    rw = mainWindow.openRepo(wd)
    repo = rw.repo
    node = rw.sidebar.findNode(lambda n: n.data == "refs/heads/folder1")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "delete folder")
    acceptQMessageBox(rw, "can.+t delete.+folder.+current branch")
    assert "folder1/master" in repo.branches.local


def testNewBranchTrackingRemoteBranch1(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    repo = rw.repo

    assert "newmaster" not in repo.branches.local

    node = rw.sidebar.findNodeByRef("refs/remotes/origin/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "(start|new).+local branch")

    dlg: NewBranchDialog = findQDialog(rw, "new.+branch")
    assert dlg.ui.upstreamCheckBox.isChecked()  # auto-track upstreams from remote branches
    assert dlg.ui.upstreamComboBox.isEnabled()
    assert dlg.ui.upstreamComboBox.currentText() == "origin/master"

    dlg.ui.nameEdit.setText("newmaster")
    dlg.accept()

    assert repo.branches.local["newmaster"].upstream == repo.branches.remote["origin/master"]


def testNewBranchTrackingRemoteBranch2(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    repo = rw.repo

    node = rw.sidebar.findNodeByRef("refs/remotes/origin/first-merge")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "(start|new).*local branch")

    dlg: NewBranchDialog = findQDialog(rw, "new.+branch")
    assert dlg.ui.nameEdit.text() == "first-merge"
    assert dlg.ui.upstreamCheckBox.isChecked()  # auto-track upstreams from remote branches
    assert dlg.ui.upstreamComboBox.isEnabled()
    assert dlg.ui.upstreamComboBox.currentText() == "origin/first-merge"

    dlg.accept()

    localBranch = repo.branches.local['first-merge']
    assert localBranch
    assert localBranch.upstream_name == "refs/remotes/origin/first-merge"
    assert str(localBranch.target) == "0966a434eb1a025db6b71485ab63a3bfbea520b6"


@pytest.mark.parametrize("method", ["graphstart", "graphcheckout"])
def testNewBranchFromCommit(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    localBranches = rw.repo.branches.local

    assert "first-merge" not in localBranches
    with pytest.raises(KeyError):
        rw.sidebar.findNodeByRef("refs/heads/first-merge")

    oid1 = Oid(hex="0966a434eb1a025db6b71485ab63a3bfbea520b6")
    rw.jump(NavLocator.inCommit(oid1))

    if method == "graphstart":
        triggerContextMenuAction(rw.graphView.viewport(), r"(start|new) branch")
    elif method == "graphcheckout":
        QTest.keyPress(rw.graphView, Qt.Key.Key_Return)
        checkoutDialog: CheckoutCommitDialog = findQDialog(rw, r"check.?out")
        checkoutDialog.ui.createBranchRadioButton.setChecked(True)
        checkoutDialog.accept()
    else:
        raise NotImplementedError("unknown method")

    dlg: NewBranchDialog = findQDialog(rw, "new branch")
    assert dlg.ui.nameEdit.text() == "first-merge"  # nameEdit should be pre-filled with name of a (remote) branch pointing to this commit
    assert dlg.ui.nameEdit.selectedText() == "first-merge"
    assert not dlg.ui.upstreamCheckBox.isChecked()  # don't auto-track upstream from commits
    assert not dlg.ui.upstreamComboBox.isEnabled()
    assert dlg.ui.upstreamComboBox.currentText() == "origin/first-merge"  # do suggest an upstream

    dlg.ui.switchToBranchCheckBox.setChecked(True)
    dlg.accept()

    assert "first-merge" in localBranches
    assert localBranches["first-merge"].target == oid1
    assert localBranches["first-merge"].is_checked_out()
    assert rw.sidebar.findNodeByRef("refs/heads/first-merge")


@pytest.mark.parametrize("method", ["sidebarmenu", "sidebarkey", "graphstart", "graphcheckout"])
def testNewBranchFromDetachedHead(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    oid = Oid(hex="f73b95671f326616d66b2afb3bdfcdbbce110b44")
    shell(f"git checkout {oid}", wd)

    rw = mainWindow.openRepo(wd)
    localBranches = rw.repo.branches.local
    rw.jump(NavLocator.inCommit(oid))

    sidebarNode = rw.sidebar.findNodeByKind(SidebarItem.DetachedHead)

    if method == "sidebarmenu":
        triggerMenuAction(rw.sidebar.makeNodeMenu(sidebarNode), r"(start|new) branch")
    elif method == "sidebarkey":
        rw.sidebar.setFocus()
        rw.sidebar.selectNode(sidebarNode)
        QTest.keyPress(rw.sidebar, Qt.Key.Key_Return)
    elif method == "graphstart":
        triggerContextMenuAction(rw.graphView.viewport(), r"(start|new) branch")
    elif method == "graphcheckout":
        QTest.keyPress(rw.graphView, Qt.Key.Key_Return)
        checkoutDialog: CheckoutCommitDialog = findQDialog(rw, r"check.?out")
        checkoutDialog.ui.createBranchRadioButton.setChecked(True)
        checkoutDialog.accept()
    else:
        raise NotImplementedError("unknown method")

    dlg: NewBranchDialog = findQDialog(rw, "new branch")
    assert not dlg.ui.upstreamCheckBox.isChecked()  # don't auto-track upstream
    assert not dlg.ui.upstreamComboBox.isEnabled()

    dlg.ui.nameEdit.setText("coucou")
    dlg.ui.switchToBranchCheckBox.setChecked(True)
    dlg.accept()

    assert "coucou" in localBranches
    assert localBranches["coucou"].target == oid
    assert localBranches["coucou"].is_checked_out()
    assert rw.sidebar.findNodeByRef("refs/heads/coucou")


@pytest.mark.parametrize("method", ["sidebar", "graphstart", "graphcheckout"])
def testNewBranchFromLocalBranch(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    localBranches = rw.repo.branches.local

    if method == "sidebar":
        node = rw.sidebar.findNodeByRef("refs/heads/no-parent")
        menu = rw.sidebar.makeNodeMenu(node)
        findMenuAction(menu, "new.+branch.+here").trigger()
    elif method == "graphstart":
        rw.jump(NavLocator.inRef("refs/heads/no-parent"))
        triggerContextMenuAction(rw.graphView.viewport(), r"(start|new) branch")
    elif method == "graphcheckout":
        rw.jump(NavLocator.inRef("refs/heads/no-parent"))
        QTest.keyPress(rw.graphView, Qt.Key.Key_Return)
        checkoutDialog: CheckoutCommitDialog = findQDialog(rw, r"check.?out")
        checkoutDialog.ui.createBranchRadioButton.setChecked(True)
        checkoutDialog.accept()
    else:
        raise NotImplementedError("unknown method")

    dlg: NewBranchDialog = findQDialog(rw, "new.+branch")
    assert dlg.ui.nameEdit.text() == "no-parent-2"
    assert dlg.acceptButton.isEnabled()  # "no-parent-2" isn't taken
    assert not dlg.ui.upstreamCheckBox.isChecked()  # don't auto-track upstreams from local branches
    assert not dlg.ui.upstreamComboBox.isEnabled()

    dlg.ui.nameEdit.setText("no-parent")  # try to set a name that's taken
    assert not dlg.acceptButton.isEnabled()  # can't accept because branch name "no-parent" is taken

    dlg.ui.nameEdit.setText("no-parent-2")
    assert dlg.acceptButton.isEnabled()  # "no-parent-2" isn't taken
    dlg.accept()

    assert "no-parent-2" in localBranches
    assert localBranches["no-parent-2"].target == localBranches["no-parent"].target
    assert rw.sidebar.findNodeByRef("refs/heads/no-parent-2")


def testNewBranchFromLocalBranchInFolder(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git branch folder1/folder2/leaf", wd)

    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/heads/folder1/folder2/leaf")
    menu = rw.sidebar.makeNodeMenu(node)
    findMenuAction(menu, "new.+branch.+here").trigger()

    dlg: NewBranchDialog = findQDialog(rw, "new.+branch")
    assert dlg.ui.nameEdit.text() == "folder1/folder2/leaf-2"
    assert dlg.ui.nameEdit.selectedText() == "leaf-2"

    dlg.accept()
    localBranches = rw.repo.branches.local
    assert localBranches["folder1/folder2/leaf"].target == localBranches["folder1/folder2/leaf-2"].target


@pytest.mark.parametrize("method", ["sidebarmenu", "sidebarkey", "graphmenu", "graphkey"])
def testSwitchBranch(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    localBranches = rw.repo.branches.local

    def getActiveBranchTooltipText():
        node = rw.sidebar.findNodeByRef(rw.repo.head_branch_fullname)
        index = rw.sidebar.nodeToFilterIndex(node)
        tip = index.data(Qt.ItemDataRole.ToolTipRole)
        assert re.search(r"(current|checked.out) branch", tip, re.IGNORECASE)
        return tip

    # make sure initial branch state is correct
    assert localBranches['master'].is_checked_out()
    assert not localBranches['no-parent'].is_checked_out()
    assert os.path.isfile(f"{wd}/master.txt")
    assert os.path.isfile(f"{wd}/c/c1.txt")
    assert "master" in getActiveBranchTooltipText()
    assert "no-parent" not in getActiveBranchTooltipText()

    if method == "sidebarmenu":
        node = rw.sidebar.findNodeByRef("refs/heads/no-parent")
        menu = rw.sidebar.makeNodeMenu(node)
        triggerMenuAction(menu, "switch to")
        acceptQMessageBox(rw, "switch to")
    elif method == "sidebarkey":
        rw.sidebar.setFocus()
        rw.sidebar.selectAnyRef("refs/heads/no-parent")
        QTest.keyPress(rw.sidebar, Qt.Key.Key_Return)
        acceptQMessageBox(rw, "switch to")
    elif method in ["graphmenu", "graphkey"]:
        rw.jump(NavLocator.inRef("refs/heads/no-parent"))
        if method == "graphmenu":
            triggerContextMenuAction(rw.graphView.viewport(), "check out")
        else:
            rw.graphView.setFocus()
            QTest.keyPress(rw.graphView, Qt.Key.Key_Return)
        checkoutDialog: CheckoutCommitDialog = findQDialog(rw, "check.?out")
        assert checkoutDialog.ui.switchRadioButton.isChecked()
        checkoutDialog.accept()
    else:
        raise NotImplementedError(f"unknown method {method}")

    assert not localBranches['master'].is_checked_out()
    assert localBranches['no-parent'].is_checked_out()
    assert not os.path.isfile(f"{wd}/master.txt")  # this file doesn't exist on the no-parent branch
    assert os.path.isfile(f"{wd}/c/c1.txt")

    # Active branch change should be reflected in sidebar UI
    assert "master" not in getActiveBranchTooltipText()
    assert "no-parent" in getActiveBranchTooltipText()


def testSwitchToCurrentBranch(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    rw.sidebar.setFocus()
    rw.sidebar.selectAnyRef("refs/heads/master")
    QTest.keyPress(rw.sidebar, Qt.Key.Key_Return)
    acceptQMessageBox(rw, "already checked.out")


def testSwitchBranchPickedInCheckoutDialog(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("""
        git branch pick1 no-parent
        git branch pick2 no-parent
    """, wd)
    rw = mainWindow.openRepo(wd)

    rw.jump(NavLocator.inRef("refs/heads/no-parent"))
    triggerContextMenuAction(rw.graphView.viewport(), "check.?out")
    checkoutDialog: CheckoutCommitDialog = findQDialog(rw, "check.?out")
    assert checkoutDialog.ui.switchRadioButton.isChecked()
    combo = checkoutDialog.ui.switchComboBox
    combo.setCurrentIndex(combo.findText("pick2"))
    checkoutDialog.accept()

    assert rw.repo.head_branch_shorthand == "pick2"


@pytest.mark.parametrize("method", ["direct", "checkoutdialog"])
def testResetHeadToCommit(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)

    oid1 = Oid(hex="0966a434eb1a025db6b71485ab63a3bfbea520b6")

    assert rw.repo.head.target != oid1  # make sure we're not starting from this commit
    assert rw.repo.branches.local['master'].target != oid1

    rw.jump(NavLocator.inCommit(oid1))

    if method == "direct":
        triggerContextMenuAction(rw.graphView.viewport(), "reset.+here")
    elif method == "checkoutdialog":
        triggerContextMenuAction(rw.graphView.viewport(), "check.?out")
        checkoutDialog: CheckoutCommitDialog = findQDialog(rw, "check.?out")
        checkoutDialog.ui.resetHeadRadioButton.setChecked(True)
        checkoutDialog.accept()
    else:
        raise NotImplementedError(f"unknown method {method}")

    dlg = findQDialog(rw, "reset.+master.+to.+0966a4", t=ResetHeadDialog)
    dlg.modeButtons[ResetMode.HARD].click()
    dlg.accept()

    assert rw.repo.head.target == oid1
    assert rw.repo.branches.local['master'].target == oid1


def testResetHeadToBranchFromSidebar(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)
    sb = rw.sidebar

    node = sb.findNode(lambda n: n.data == "refs/heads/master")
    menu = sb.makeNodeMenu(node)
    assert not findMenuAction(menu, "reset.+master.+to here").isEnabled()

    for ref in ["refs/heads/no-parent", "refs/remotes/origin/master"]:
        oid = rw.repo.references[ref].peel(Commit).id
        node = sb.findNode(lambda n, r=ref: n.data == r)
        menu = sb.makeNodeMenu(node)
        triggerMenuAction(menu, "reset.+master.+to here")

        dlg = findQDialog(rw, "reset.+master.+to.+" + id7(oid), t=ResetHeadDialog)
        dlg.modeButtons[ResetMode.HARD].click()
        dlg.accept()
        assert rw.repo.head.target == oid
        assert rw.repo.branches.local['master'].target == oid


def testResetDetachedHead(tempDir, mainWindow):
    oid1 = Oid(hex="0966a434eb1a025db6b71485ab63a3bfbea520b6")

    wd = unpackRepo(tempDir)
    shell("git checkout --detach", wd)
    rw = mainWindow.openRepo(wd)

    rw.jump(NavLocator.inCommit(oid1))
    triggerContextMenuAction(rw.graphView.viewport(), "reset.+here")
    dlg = findQDialog(rw, "reset.+HEAD.+to.+0966a4", t=ResetHeadDialog)
    dlg.modeButtons[ResetMode.HARD].click()
    dlg.accept()

    assert rw.repo.head.target == oid1


def testResetHeadKeepsUncommittedChanges(tempDir, mainWindow):
    oid1 = Oid(hex="0966a434eb1a025db6b71485ab63a3bfbea520b6")

    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/master.txt", "uncommitted change")  # same in HEAD and oid1
    shell("git add master.txt", wd)
    rw = mainWindow.openRepo(wd)

    rw.jump(NavLocator.inCommit(oid1))
    triggerContextMenuAction(rw.graphView.viewport(), "reset.+here")
    dlg: ResetHeadDialog = findQDialog(rw, "reset.+master.+to.+0966a4", t=ResetHeadDialog)
    assert not dlg.ui.keepCheckBox.isEnabled()
    dlg.modeButtons[ResetMode.HARD].click()
    assert dlg.ui.keepCheckBox.isEnabled()
    assert dlg.ui.keepCheckBox.isChecked()
    dlg.accept()

    assert rw.repo.head.target == oid1
    assert readFile(f"{wd}/master.txt") == b"uncommitted change"
    assert rw.repo.status() == {"master.txt": FileStatus.WT_MODIFIED}  # unstaged; other files match oid1


def testResetHeadKeepRefusesIfChangesAreInTheWay(tempDir, mainWindow):
    oid1 = Oid(hex="0966a434eb1a025db6b71485ab63a3bfbea520b6")

    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/a/a1.txt", "uncommitted change")  # differs between HEAD and oid1
    rw = mainWindow.openRepo(wd)
    headId = rw.repo.head.target

    rw.jump(NavLocator.inCommit(oid1))
    triggerContextMenuAction(rw.graphView.viewport(), "reset.+here")
    dlg: ResetHeadDialog = findQDialog(rw, "reset.+master.+to.+0966a4", t=ResetHeadDialog)
    dlg.modeButtons[ResetMode.HARD].click()
    dlg.accept()
    acceptQMessageBox(rw, "a1.txt")

    assert rw.repo.head.target == headId
    assert readFile(f"{wd}/a/a1.txt") == b"uncommitted change"

    # Without "keep", a hard reset wipes the change
    triggerContextMenuAction(rw.graphView.viewport(), "reset.+here")
    dlg = findQDialog(rw, "reset.+master.+to.+0966a4", t=ResetHeadDialog)
    dlg.modeButtons[ResetMode.HARD].click()
    dlg.ui.keepCheckBox.setChecked(False)
    dlg.accept()

    assert rw.repo.head.target == oid1
    assert readFile(f"{wd}/a/a1.txt") != b"uncommitted change"


def testResetHeadKeepRefusesIfUntrackedFileIsInTheWay(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git rm -q master.txt && git commit -q -m 'remove master.txt'", wd)
    writeFile(f"{wd}/master.txt", "untracked")
    rw = mainWindow.openRepo(wd)
    headId = rw.repo.head.target
    parentId = rw.repo.head_commit.parent_ids[0]

    rw.jump(NavLocator.inCommit(parentId))
    triggerContextMenuAction(rw.graphView.viewport(), "reset.+here")
    dlg: ResetHeadDialog = findQDialog(rw, "reset.+master.+to.+" + id7(parentId), t=ResetHeadDialog)
    dlg.modeButtons[ResetMode.HARD].click()
    dlg.accept()
    acceptQMessageBox(rw, "master.txt")

    assert rw.repo.head.target == headId
    assert readFile(f"{wd}/master.txt") == b"untracked"


def testResetHeadRecurseSubmodules(tempDir, mainWindow):
    wd = unpackRepo(tempDir, "submoroot")
    uncommittedPath = f"{wd}/submosub/subhello.txt"
    uncommittedContents = "uncommitted change in submodule"
    writeFile(uncommittedPath, uncommittedContents)
    rw = mainWindow.openRepo(wd)

    rootId1 = Oid(hex="76f07b5767ec7a1a5acbc8777ebc29e317795093")
    rootId2 = Oid(hex="401dde0371830c00869fabeac7debd27b1abe709")
    subId1 = Oid(hex="db85fb4ffb94ad4e2ea1d3a6881dc5ec1cfbce92")
    subId2 = Oid(hex="6c138ceb12d6fc505ebe9015dcc48a0616e1de23")

    assert rw.repo.head.target == rootId1  # make sure we're not starting from this commit
    assert rw.repo.submodules["submosub"].head_id == subId1
    assert uncommittedContents == readFile(uncommittedPath).decode("utf-8")

    rw.jump(NavLocator.inCommit(rootId2))
    triggerContextMenuAction(rw.graphView.viewport(), "reset.+here")

    dlg: ResetHeadDialog = findQDialog(rw, "reset.+master.+to.+" + id7(rootId2))
    dlg.modeButtons[ResetMode.HARD].click()
    dlg.ui.keepCheckBox.setChecked(False)
    assert dlg.ui.recurseCheckBox.isVisible()
    dlg.ui.recurseCheckBox.setChecked(True)
    dlg.accept()

    assert rw.repo.head.target == rootId2
    assert rw.repo.submodules["submosub"].head_id == subId2
    assert uncommittedContents != readFile(uncommittedPath).decode("utf-8")


def testSwitchBranchBlockedByConflicts(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    reposcenario.statelessConflictingChange(wd)

    rw = mainWindow.openRepo(wd)
    assert rw.repo.any_conflicts
    assert rw.mergeBanner.isVisible()
    assert "fix the conflicts" in rw.mergeBanner.label.text().lower()
    assert "reset index" in rw.mergeBanner.buttons[-1].text().lower()

    node = rw.sidebar.findNodeByRef("refs/heads/no-parent")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "switch to")
    acceptQMessageBox(rw, "fix merge conflicts before performing this action")


def testSwitchBranchWorkdirConflicts(tempDir, mainWindow):
    wd = unpackRepo(tempDir)

    writeFile(f"{wd}/c/c1.txt", "la menuiserie et toute la clique")

    rw = mainWindow.openRepo(wd)
    localBranches = rw.repo.branches.local

    assert not localBranches['no-parent'].is_checked_out()
    assert localBranches['master'].is_checked_out()

    node = rw.sidebar.findNodeByRef("refs/heads/no-parent")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "switch to")
    acceptQMessageBox(rw, "switch to.+no-parent")

    acceptQMessageBox(rw, "your local changes to the following files would be overwritten by checkout")

    assert not localBranches['no-parent'].is_checked_out()  # still not checked out
    assert localBranches['master'].is_checked_out()


def testRecallCommit(tempDir, mainWindow):
    lostId = Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b")
    wd = unpackRepo(tempDir)
    shell("""
        git remote remove origin
        git switch no-parent
        git branch -D master
    """, wd)
    rw = mainWindow.openRepo(wd)
    assert "master" not in rw.repoModel.refs
    assert lostId not in rw.repoModel.refsAt
    triggerMenuAction(mainWindow.menuBar(), "repo/lost commit")
    dlg = findQDialog(rw, "lost commit")
    qle: QLineEdit = dlg.findChild(QLineEdit)
    qle.setText(str(lostId)[:7])  # must work even with partial hash
    dlg.accept()
    assert lostId in rw.repoModel.refsAt
    assert rw.navLocator.commit == lostId


def testFastForwardCurrentBranch(tempDir, mainWindow):
    targetCommit = Oid(hex="49322bb17d3acc9146f98c97d078513228bbf3c0")

    wd = unpackRepo(tempDir)
    shell("""
        git switch no-parent
        git branch no-parent -u origin/master
    """, wd)
    rw = mainWindow.openRepo(wd)
    assert rw.repo.branches["origin/master"].target == targetCommit
    assert rw.repo.branches["no-parent"].target != targetCommit

    # This file doesn't exist on no-parent initally
    assert not os.path.exists(f"{wd}/a/a1")

    node = rw.sidebar.findNodeByRef("refs/heads/no-parent")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "fast.forward")

    # Make sure fastforward actually worked
    assert rw.repo.head_branch_shorthand == "no-parent"
    assert rw.repo.head_commit_id == targetCommit
    assert os.path.exists(f"{wd}/a/a1")  # should have checked out new file

    # UI should jump to new commit
    assert rw.navLocator.commit == targetCommit


def testFastForwardOtherBranch(tempDir, mainWindow):
    targetCommit = Oid(hex="49322bb17d3acc9146f98c97d078513228bbf3c0")

    wd = unpackRepo(tempDir)
    shell("""
        git switch no-parent
        git branch no-parent-ffwd
        git branch no-parent-ffwd -u origin/master
    """, wd)
    rw = mainWindow.openRepo(wd)
    assert rw.repo.branches["origin/master"].target == targetCommit
    assert rw.repo.branches["no-parent"].target != targetCommit

    node = rw.sidebar.findNodeByRef("refs/heads/no-parent-ffwd")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "fast.forward")

    # Make sure fastforward actually worked
    assert rw.repo.branches["no-parent-ffwd"].target == targetCommit

    # Make sure we're still on no-parent unaffected
    assert rw.repo.head_branch_shorthand == "no-parent"
    assert "c1\n" == readTextFile(f"{wd}/c/c1.txt")
    assert not os.path.exists(f"{wd}/a/a1")
    assert not os.path.exists(f"{wd}/master.txt")

    # UI should jump to new commit
    assert rw.navLocator.commit == targetCommit


@pytest.mark.parametrize("branch", ["master", "no-parent"])
def testFastForwardNotNecessary(tempDir, mainWindow, branch):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef(f"refs/heads/{branch}")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "fast.forward")

    acceptQMessageBox(rw, "(is ahead of)|(already up.to.date)")


def testFastForwardDivergent(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("""
        git switch no-parent
        git branch no-parent -u origin/first-merge
    """, wd)
    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/heads/no-parent")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "fast.forward")
    acceptQMessageBox(rw, "can.+t fast.forward.+branches are divergent")


def testMergeUpToDate(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/remotes/origin/first-merge")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "merge")
    acceptQMessageBox(rw, "already up.to.date")


@pytest.mark.parametrize("method", ["sidebar", "checkout"])
def testMergeFastForward(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    shell("git switch no-parent", wd)
    rw = mainWindow.openRepo(wd)

    assert rw.repo.head.target != rw.repo.branches.local['master'].target

    node = rw.sidebar.findNodeByRef("refs/heads/master")
    rw.sidebar.setCurrentIndex(rw.sidebar.nodeToFilterIndex(node))

    if method == "sidebar":
        menu = rw.sidebar.makeNodeMenu(node)
        triggerMenuAction(menu, "merge")
    elif method == "checkout":
        triggerContextMenuAction(rw.graphView.viewport(), "check.?out")
        checkoutDialog: CheckoutCommitDialog = findQDialog(rw, "check.?out")
        checkoutDialog.ui.mergeRadioButton.click()
        checkoutDialog.accept()
    else:
        raise NotImplementedError()

    qmb = findQMessageBox(rw, "can .*fast.forward")

    # Clicking the help button should not close the message box
    helpButton = next(b for b in qmb.buttons() if isinstance(b, QHintButton))
    helpButton.click()
    assert qmb.isVisible()

    # Accept fast-forwarding
    qmb.accept()

    assert rw.repo.head.target == rw.repo.branches.local['master'].target


def testFastForwardPossibleCreateMergeCommitAnyway(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git switch no-parent", wd)
    rw = mainWindow.openRepo(wd)

    assert rw.repo.head.target != rw.repo.branches.local['master'].target

    node = rw.sidebar.findNodeByRef("refs/heads/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "merge")

    qmb = findQMessageBox(rw, "can .*fast.forward")
    mergeCommitButton = next(b for b in qmb.buttons() if b.text().lower() == "create merge commit")
    mergeCommitButton.click()

    assert rw.mergeBanner.isVisibleTo(rw)
    assert rw.repo.state() == RepositoryState.MERGE
    assert rw.repo.status() == {
        "a/a1": FileStatus.INDEX_NEW,
        "a/a1.txt": FileStatus.INDEX_NEW,
        "a/a2.txt": FileStatus.INDEX_NEW,
        "b/b1.txt": FileStatus.INDEX_NEW,
        "b/b2.txt": FileStatus.INDEX_NEW,
        "c/c1.txt": FileStatus.INDEX_MODIFIED,
        "master.txt": FileStatus.INDEX_NEW,
    }
    assert re.search(r"all conflicts fixed", rw.mergeBanner.label.text(), re.IGNORECASE)

    # Check prepared merge message
    rw.diffArea.commitButton.click()
    commitDialog: CommitDialog = findQDialog(rw, "commit")
    assert re.match(r"merge.+master.+into.+no-parent", commitDialog.ui.summaryEditor.text(), re.IGNORECASE)
    commitDialog.reject()


def testAbortMergeRefusesIntentToAddFile(tempDir, mainWindow):
    """
    Git won't reset an intent-to-add file ("not uptodate"), like a file with
    staged and unstaged changes, so say so before the prompt.
    """
    wd = unpackRepo(tempDir, "testrepoformerging")
    shell("""
        git merge --no-ff --no-commit pep8-fixes
        echo new > newfile.txt
        git add -N newfile.txt
    """, wd)

    rw = mainWindow.openRepo(wd)
    findWidgetWithText(rw.mergeBanner.buttons, "abort").click()
    acceptQMessageBox(rw, "cannot abort.+merge.+because a file contains both staged and unstaged")
    assert rw.repo.state() == RepositoryState.MERGE


def testAbortMergeListsBothPathsOfStagedRename(tempDir, mainWindow):
    """
    Aborting a merge resets a staged rename: the new path goes away and the
    old path comes back, so the prompt must list both.
    """
    wd = unpackRepo(tempDir, "testrepoformerging")
    shell("""
        git merge --no-ff --no-commit pep8-fixes
        git mv hello.txt renamed.txt
    """, wd)

    rw = mainWindow.openRepo(wd)
    findWidgetWithText(rw.mergeBanner.buttons, "abort").click()
    acceptQMessageBox(rw, r"abort.+merge.+3 files.+\nhello.txt\nrenamed.txt")
    assert rw.repo.state() == RepositoryState.NONE
    assert os.path.exists(f"{wd}/hello.txt")
    assert not os.path.exists(f"{wd}/renamed.txt")


def testAbortMergeCanceledShowsChangesItFound(tempDir, mainWindow):
    """
    Aborting a merge runs git status to list the files it will reset.
    If the user cancels, GF must still show the changes that git status saw.
    """
    wd = unpackRepo(tempDir, "testrepoformerging")
    shell("git merge --no-ff --no-commit pep8-fixes", wd)
    rw = mainWindow.openRepo(wd)
    assert qlvGetRowData(rw.dirtyFiles) == []

    writeFile(f"{wd}/hello.txt", "changed behind GF's back\n")  # No refresh

    findWidgetWithText(rw.mergeBanner.buttons, "abort").click()
    rejectQMessageBox(rw, "abort.+merge")
    assert rw.repo.state() == RepositoryState.MERGE

    rw.jump(NavLocator.inUnstaged("hello.txt"), check=True)
    assert qlvGetRowData(rw.dirtyFiles) == ["hello.txt"]


@pytest.mark.parametrize("interfere", ["no", "mixed", "unstage"])
def testAbortMerge(tempDir, mainWindow, interfere):
    wd = unpackRepo(tempDir, "testrepoformerging")

    rw = mainWindow.openRepo(wd)
    assert rw.repo.state() == RepositoryState.NONE

    # Initiate merge of pep8-fixes into master
    node = rw.sidebar.findNodeByRef("refs/heads/pep8-fixes")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "merge into.+master")
    acceptQMessageBox(rw, "pep8-fixes.+into.+master.+may cause conflicts")
    assert rw.mergeBanner.isVisible()
    assert rw.repo.state() == RepositoryState.MERGE
    assert rw.repo.status() == {"bye.txt": FileStatus.INDEX_NEW}
    assert re.search(r"all conflicts fixed", rw.mergeBanner.label.text(), re.IGNORECASE)
    assert re.search(r"abort", rw.mergeBanner.buttons[-1].text(), re.IGNORECASE)
    assert rw.repoModel.prefs.draftCommitMessage.startswith("Merge branch 'pep8-fixes'")
    assert rw.repoModel.prefs.isDirty()

    if interfere == "mixed":
        # Try to abort the merge with a partially-staged file
        writeFile(f"{wd}/bye.txt", "unstaged change")
        rw.refreshRepo()
        rw.mergeBanner.buttons[-1].click()
        acceptQMessageBox(rw, "cannot abort.+merge.+because a file contains both staged and unstaged")
        # Undo the partial stage before we try again
        shell("git checkout bye.txt", wd)
        assert readTextFile(f"{wd}/bye.txt").strip() == "bye world"
        rw.refreshRepo()
    elif interfere == "unstage":
        shell("git reset bye.txt", wd)
        rw.refreshRepo()
    else:
        assert interfere == "no"

    # Abort the merge
    rw.mergeBanner.buttons[-1].click()
    acceptQMessageBox(rw, "abort.+merge")
    assert not rw.mergeBanner.isVisible()
    assert rw.repo.state() == RepositoryState.NONE
    assert not rw.repoModel.prefs.draftCommitMessage

    if interfere == "unstage":
        assert rw.repo.status() == {"bye.txt": FileStatus.WT_NEW}
        assert readTextFile(f"{wd}/bye.txt").strip() == "bye world"
    else:
        assert rw.repo.status() == {}


def testMergeConcludedByCommit(tempDir, mainWindow):
    wd = unpackRepo(tempDir, "testrepoformerging")
    rw = mainWindow.openRepo(wd)
    node = rw.sidebar.findNodeByRef("refs/heads/pep8-fixes")

    # Initiate merge of pep8-fixes into master
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "merge into.+master")
    acceptQMessageBox(rw, "pep8-fixes.+into.+master.+may cause conflicts")
    assert rw.mergeBanner.isVisibleTo(rw)
    assert rw.repo.state() == RepositoryState.MERGE
    assert rw.repo.status() == {"bye.txt": FileStatus.INDEX_NEW}
    assert re.search(r"all conflicts fixed", rw.mergeBanner.label.text(), re.IGNORECASE)

    # Commit to conclude the merge
    rw.diffArea.commitButton.click()
    commitDialog: CommitDialog = rw.findChild(CommitDialog)
    assert commitDialog.ui.infoText.isVisible()
    assert re.search(r"conclude the merge", commitDialog.ui.infoText.text(), re.IGNORECASE)
    commitDialog.ui.summaryEditor.setText("yup")
    commitDialog.accept()
    assert not rw.mergeBanner.isVisible()
    assert rw.repo.state() == RepositoryState.NONE
    assert rw.repo.status() == {}


def testMergeCausesConflicts(tempDir, mainWindow):
    wd = unpackRepo(tempDir, "testrepoformerging")
    rw = mainWindow.openRepo(wd)
    conflictUI = rw.conflictView.ui
    node = rw.sidebar.findNodeByRef("refs/heads/branch-conflicts")

    # Initiate merge of branch-conflicts into master
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "merge into.+master")
    acceptQMessageBox(rw, "branch-conflicts.+into.+master.+may cause conflicts")
    assert rw.mergeBanner.isVisible()
    assert rw.repo.state() == RepositoryState.MERGE
    assert rw.repo.status() == {".gitignore": FileStatus.CONFLICTED}
    assert re.search(r"conflicts need fixing", rw.mergeBanner.label.text(), re.IGNORECASE)

    # Shouldn't be able to commit
    rw.diffArea.commitButton.click()
    acceptQMessageBox(rw, "fix.+conflicts before")

    # Shouldn't be able to merge again
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "merge into.+master")
    acceptQMessageBox(rw, "merging is not possible.+fix the conflicts")

    rw.jump(NavLocator.inUnstaged(".gitignore"))
    assert rw.navLocator.isSimilarEnoughTo(NavLocator.inUnstaged(".gitignore"))
    assert rw.conflictView.isVisible()

    assert conflictUI.oursButton.isVisible()
    assert conflictUI.theirsButton.isVisible()
    assert conflictUI.mergeButton.isVisible()

    conflictUI.oursButton.click()
    acceptQMessageBox(rw, "keep our")
    assert not rw.conflictView.isVisible()
    assert re.search(r"all conflicts fixed", rw.mergeBanner.label.text(), re.IGNORECASE)

    rw.diffArea.commitButton.click()
    acceptQMessageBox(rw, "empty commit")
    commitDialog: CommitDialog = findQDialog(rw, "commit")
    preparedMessage = commitDialog.getFullMessage()
    # TODO: Why is there no "into 'master'" with vanilla git here?
    assert "Merge branch 'branch-conflicts'\n" == commitDialog.getFullMessage()
    assert "Conflicts" not in preparedMessage
    assert "#" not in preparedMessage

    commitDialog.accept()
    assert rw.repo.state() == RepositoryState.NONE


def testMergeDeniedDueToConflictingFileInWorktree(tempDir, mainWindow):
    wd = unpackRepo(tempDir, "testrepoformerging")

    writeFile(f"{wd}/bye.txt", "yikes")

    rw = mainWindow.openRepo(wd)
    node = rw.sidebar.findNodeByRef("refs/heads/i18n")

    # Initiate merge of 'i18n' into 'master'
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "merge into.+master")
    acceptQMessageBox(rw, "i18n.+into.+master.+may cause conflicts")

    acceptQMessageBox(rw, "untracked working tree files would be overwritten by merge")
    assert rw.repo.state() != RepositoryState.MERGE


def testMergeNonTipCommit(tempDir, mainWindow):
    wd = unpackRepo(tempDir, "testrepoformerging")

    shell("""
        git switch ff-branch
        git commit --allow-empty -m 'moving tip beyond e97b4cf'
        git switch master
    """, wd)

    rw = mainWindow.openRepo(wd)
    rw.jump(NavLocator.inCommit(Oid(hex="e97b4cfd5db0fb4ebabf4f203979ca4e5d1c7c87"), "welcome.txt"), check=True)
    triggerContextMenuAction(rw.graphView.viewport(), "merge into.+master")

    qmb = findQMessageBox(rw, "master.+can simply be fast-forwarded to.+e97b4c")
    mergeCommitButton = next(b for b in qmb.buttons() if findTextInWidget(b, "create merge commit"))
    mergeCommitButton.click()

    assert findTextInWidget(rw.mergeBanner.label, "merging.+e97b4cf")
    assert findTextInWidget(rw.mergeBanner.label, "all conflicts fixed")

    rw.diffArea.commitButton.click()
    findQDialog(rw, "commit").accept()
    # The short hash is unambiguous here, so git puts it in the message as is
    assert rw.repo.head_commit_message.startswith("Merge commit 'e97b4cf'")


@pytest.mark.parametrize(["theirRef", "decoy"], [
    ("refs/heads/side", "git tag side master"),
    ("refs/remotes/origin/side", "git branch origin/side master"),
    # git reads a 40-hex name as a hash (here, of master~1) before trying refs
    ("refs/heads/ce112d052bcf42442aa8563f1e2b7a8aabbf4d17", "git update-ref refs/heads/ce112d052bcf42442aa8563f1e2b7a8aabbf4d17 side"),
])
def testMergeRefWithAmbiguousShorthand(tempDir, mainWindow, theirRef, decoy):
    wd = unpackRepo(tempDir)
    shell(f"""
        git switch -c side
        git commit --allow-empty -m 'side tip'
        git update-ref refs/remotes/origin/side side
        git switch master
        {decoy}
    """, wd)

    rw = mainWindow.openRepo(wd)
    theirTip = rw.repo.references[theirRef].target
    assert theirTip != rw.repo.head_commit_id

    node = rw.sidebar.findNodeByRef(theirRef)
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "merge into.+master")
    acceptQMessageBox(rw, "can .*fast.forward")
    assert rw.repo.head_commit_id == theirTip


@pytest.mark.parametrize("method", ["newbranch", "checkout", "restore"])
def testCommitHashShadowedByBranchName(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    oid = Oid(hex="ce112d052bcf42442aa8563f1e2b7a8aabbf4d17")  # master~1
    shell(f"git update-ref refs/heads/{oid} master", wd)  # Named like oid, points elsewhere

    rw = mainWindow.openRepo(wd)
    rw.jump(NavLocator.inCommit(oid))
    if method == "newbranch":
        triggerContextMenuAction(rw.graphView.viewport(), "new branch")
        dlg: NewBranchDialog = findQDialog(rw, "new branch")
        dlg.ui.nameEdit.setText("newbranch")
        dlg.ui.switchToBranchCheckBox.setChecked(False)
        dlg.accept()
        assert rw.repo.branches.local["newbranch"].target == oid
    elif method == "checkout":
        triggerContextMenuAction(rw.graphView.viewport(), "check out")
        dlg: CheckoutCommitDialog = findQDialog(rw, "check out")
        dlg.ui.detachHeadRadioButton.setChecked(True)
        dlg.accept()
        assert rw.repo.head_is_detached
        assert rw.repo.head_commit_id == oid
    else:  # oid renames c/c2.txt to c/c2-2.txt, which master deletes
        rw.jump(NavLocator.inCommit(oid, "c/c2-2.txt"), check=True)
        triggerContextMenuAction(rw.committedFiles.viewport(), "restore.+revision/as of.+commit")
        acceptQMessageBox(rw, "do you want to restore.+c2-2.txt")
        assert os.path.isfile(f"{wd}/c/c2-2.txt")


@pytest.mark.parametrize("decoy", ["branch", "blob"])
def testMergeCommitWithAmbiguousShortHash(tempDir, mainWindow, decoy):
    wd = unpackRepo(tempDir)
    shell("""
        git switch -c side
        git commit --allow-empty -m 'commit to merge'
        git commit --allow-empty -m 'side tip'
        git switch master
    """, wd)

    rw = mainWindow.openRepo(wd)
    theirCommit = rw.repo.revparse_single("side~1").id

    if decoy == "branch":
        # git merges a ref named like the short hash instead of the commit
        shell(f"git branch {shortHash(theirCommit)} side", wd)
    elif decoy == "blob":
        # git refuses a short hash that also starts a blob's hash
        settings.prefs.shortHashChars = 4
        prefix = shortHash(theirCommit)
        # Generate a blob whose hash collides with the prefix
        blobs = (f"{i}".encode() for i in itertools.count())
        collidingBlob = next(b for b in blobs if str(pygit2.hash(b)).startswith(prefix))
        rw.repo.create_blob(collidingBlob)
    else:
        raise NotImplementedError(f"unknown decoy {decoy}")

    rw.refreshRepo()

    rw.jump(NavLocator.inCommit(theirCommit), check=True)
    triggerContextMenuAction(rw.graphView.viewport(), "merge into.+master")
    acceptQMessageBox(rw, "can .*fast.forward")
    assert rw.repo.head_commit_id == theirCommit


@pytest.mark.parametrize("method", ["switchbranch", "newbranch", "checkout"])
def testMightLoseDetachedHead(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)

    shell("""
        git switch --detach HEAD
        git commit --allow-empty -m 'lost commit'
    """, wd)

    rw = mainWindow.openRepo(wd)
    looseOid = rw.repo.head_commit_id

    assert rw.repo.head_is_detached
    assert looseOid in rw.repoModel.graph.commitRows

    if method == "switchbranch":
        node = rw.sidebar.findNodeByRef("refs/heads/master")
        triggerMenuAction(rw.sidebar.makeNodeMenu(node), "switch to")
        acceptQMessageBox(rw, "switch to")
        acceptQMessageBox(rw, "lose track of the detached HEAD")
    elif method == "newbranch":
        oid = Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b")
        rw.jump(NavLocator.inCommit(oid))
        triggerContextMenuAction(rw.graphView.viewport(), "new branch")
        findQDialog(rw, "new branch").accept()
        acceptQMessageBox(rw, "lose track of the detached HEAD")
    elif method == "checkout":
        oid = Oid(hex="ce112d052bcf42442aa8563f1e2b7a8aabbf4d17")
        rw.jump(NavLocator.inCommit(oid))
        triggerContextMenuAction(rw.graphView.viewport(), "check out")
        findQDialog(rw, "check out").accept()
        acceptQMessageBox(rw, "lose track of the detached HEAD")
    else:
        raise NotImplementedError(f"unknown method {method}")

    assert looseOid not in rw.repoModel.graph.commitRows


@pytest.mark.parametrize("keptBy", ["branchBeyondLoadedCommits", "customRef"])
def testNoLostCommitWarningWhenARefKeepsDetachedHead(tempDir, mainWindow, keptBy):
    wd = unpackRepo(tempDir)
    if keptBy == "branchBeyondLoadedCommits":
        GFApplication.applyPrefs(maxCommits=5)
        shell("git switch --detach $(git rev-list master | tail -1)", wd)  # Oldest commit
    else:
        assert keptBy == "customRef"
        shell("git switch --detach master\ngit commit --allow-empty -m 'kept'", wd)
        shell("git update-ref refs/custom/keep HEAD", wd)

    rw = mainWindow.openRepo(wd)
    if keptBy == "branchBeyondLoadedCommits":
        assert rw.repo.head_commit_id not in rw.repoModel.graph.commitRows

    node = rw.sidebar.findNodeByRef("refs/heads/master")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "switch to")
    acceptQMessageBox(rw, "switch to")  # No "lose track" warning follows
    assert rw.repo.head_branch_shorthand == "master"


@pytest.mark.parametrize("stashIndex", [0, 1])
def testLostCommitWarningIgnoresStashes(tempDir, mainWindow, stashIndex):
    """
    Stashes are temporary, so they don't keep a detached HEAD. Without this,
    only the latest stash would keep it, since older ones aren't refs.
    """
    wd = unpackRepo(tempDir)
    shell("""
        git switch --detach master
        git commit --allow-empty -m 'lost commit'
        echo change >> a/a1.txt
        git stash
    """, wd)  # The stash's parent is HEAD

    if stashIndex == 1:
        # Push that stash down to stash@{1}, then go back to the lost commit
        shell("""
            git switch --detach master
            echo change >> a/a2.txt
            git stash
            git switch --detach stash@{1}^
        """, wd)
    else:
        assert stashIndex == 0

    rw = mainWindow.openRepo(wd)
    node = rw.sidebar.findNodeByRef("refs/heads/master")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "switch to")
    acceptQMessageBox(rw, "switch to")
    acceptQMessageBox(rw, "lose track of the detached HEAD")
    assert rw.repo.head_branch_shorthand == "master"


def testLostCommitWarningIgnoresOtherWorktreesHead(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("""
        git switch --detach master
        git commit --allow-empty -m 'lost commit'
        git worktree add --detach ../otherworktree HEAD
    """, wd)  # Like git checkout, only count this worktree's refs

    rw = mainWindow.openRepo(wd)
    node = rw.sidebar.findNodeByRef("refs/heads/master")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "switch to")
    acceptQMessageBox(rw, "switch to")
    acceptQMessageBox(rw, "lose track of the detached HEAD")
    assert rw.repo.head_branch_shorthand == "master"


@pytest.mark.parametrize("keptBy", ["target", "otherbranch", "olderstash"])
def testLostCommitWarningIgnoresSkewedCommitDates(tempDir, mainWindow, keptBy):
    wd = makeSkewedHistory(tempDir)

    if keptBy == "olderstash":
        # Only an older stash (stash@{1}) still reaches feature's tip
        shell("""
            git switch --detach feature
            echo change > a.txt
            git stash -u
            git switch other
            echo change > b.txt
            git stash -u
            git switch --detach feature~2
            git branch -D feature
        """, wd)
    else:
        shell("git switch --detach feature~2", wd)  # Only feature reaches HEAD

    rw = mainWindow.openRepo(wd)

    if keptBy == "olderstash":
        tip = rw.repo.revparse_single("stash@{1}^").id
        rw.jump(NavLocator.inCommit(tip))
        triggerContextMenuAction(rw.graphView.viewport(), "check out")
        dlg: CheckoutCommitDialog = findQDialog(rw, "check out")
        dlg.ui.detachHeadRadioButton.setChecked(True)
        dlg.accept()  # No "lose track" warning follows
        assert rw.repo.head_commit_id == tip
    else:
        if keptBy == "target":
            target = "feature"
        else:
            assert keptBy == "otherbranch"
            target = "other"
        node = rw.sidebar.findNodeByRef(f"refs/heads/{target}")
        triggerMenuAction(rw.sidebar.makeNodeMenu(node), "switch to")
        acceptQMessageBox(rw, "switch to")  # No "lose track" warning follows
        assert rw.repo.head_branch_shorthand == target


@pytest.mark.parametrize("numLost", [1, 2, 3])
@pytest.mark.parametrize("method", ["switchbranch", "checkout"])
def testLostCommitWarningCountsCommits(tempDir, mainWindow, method, numLost):
    wd = unpackRepo(tempDir)
    shell("git switch --detach master", wd)
    for i in range(numLost):
        shell(f"git commit --allow-empty -m 'lost commit {i}'", wd)

    rw = mainWindow.openRepo(wd)
    if method == "switchbranch":
        node = rw.sidebar.findNodeByRef("refs/heads/master")
        triggerMenuAction(rw.sidebar.makeNodeMenu(node), "switch to")
        acceptQMessageBox(rw, "switch to")
        intro = r"switch to \W*master\W*"  # Quoted branch name
    elif method == "checkout":
        oid = Oid(hex="ce112d052bcf42442aa8563f1e2b7a8aabbf4d17")
        rw.jump(NavLocator.inCommit(oid))
        triggerContextMenuAction(rw.graphView.viewport(), "check out")
        dlg: CheckoutCommitDialog = findQDialog(rw, "check out")
        dlg.ui.detachHeadRadioButton.setChecked(True)
        dlg.accept()
        intro = "check out .?ce112d0.?"
    else:
        raise NotImplementedError(f"unsupported method {method}")
    if numLost == 1:
        lost = "detached HEAD .?[0-9a-f]+.? because it isn.t reachable"
    else:
        more = "1 more commit" if numLost == 2 else f"{numLost - 1} more commits"
        lost = f"detached HEAD .?[0-9a-f]+.? and {more} that aren.t reachable"
    acceptQMessageBox(rw, f"if you {intro}, you might lose track of the {lost}")


def testCreateBranchOnDetachedHead(tempDir, mainWindow):
    wd = unpackRepo(tempDir)

    shell("""
        git switch --detach HEAD
        git commit --allow-empty -m 'lost commit'
    """, wd)

    rw = mainWindow.openRepo(wd)
    looseOid = rw.repo.head_commit_id
    assert rw.repo.head_is_detached

    rw.jump(NavLocator.inCommit(looseOid))
    triggerContextMenuAction(rw.graphView.viewport(), "new branch")
    dlg: NewBranchDialog = findQDialog(rw, "new branch")
    dlg.ui.nameEdit.setText("hellobranch")
    assert dlg.ui.switchToBranchCheckBox.isChecked()
    dlg.accept()

    # Create the branch without complaining about losing detached HEAD
    assert "hellobranch" in rw.repo.branches.local


def testRefreshLibgit2IndexAfterTaskAffectsHead(tempDir, mainWindow):
    # Make sure that libgit2's index is properly refreshed after HEAD changes.
    # In this example, SwitchBranch will modify HEAD; then, CherrypickCommit's prereqs should pass.

    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/SomeNewFile.txt", "hello untracked file")

    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/heads/no-parent")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "switch to.+no-parent")
    acceptQMessageBox(rw, "do you want to switch to.+no-parent")

    cherrypickOid = Oid(hex="f73b95671f326616d66b2afb3bdfcdbbce110b44")
    rw.jump(NavLocator.inCommit(cherrypickOid, "a/a1"), check=True)
    triggerContextMenuAction(rw.graphView.viewport(), "cherry.?pick")
    acceptQMessageBox(rw, "do you want to apply.+changes.+f73b956")
