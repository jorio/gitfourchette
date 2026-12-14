# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

"""
Remote access tests.

Note: these tests don't actually access the network.
We use a bare repository on the local filesystem as a "remote server".
"""

import os.path
import re
import shlex
import warnings

import pytest

from gitfourchette.forms.clonedialog import CloneDialog
from gitfourchette.forms.deletetagdialog import DeleteTagDialog
from gitfourchette.forms.newbranchdialog import NewBranchDialog
from gitfourchette.forms.newtagdialog import NewTagDialog
from gitfourchette.forms.pushdialog import PushDialog
from gitfourchette.forms.remotedialog import RemoteDialog
from gitfourchette.gitdriver import GitDriver
from gitfourchette.mainwindow import NoRepoWidgetError
from gitfourchette.nav import NavLocator
from gitfourchette.sidebar.sidebarmodel import SidebarItem
from gitfourchette.tasks.nettasks import AutoFetchRemotes
from . import reposcenario
from .util import *


def testCloneRepoWithSubmodules(tempDir, mainWindow):
    wd = unpackRepo(tempDir, renameTo="unpacked-repo")
    reposcenario.submodule(wd, True)  # spice it up with a submodule
    bare = makeBareCopy(wd, addAsRemote="", preFetch=False)
    target = str(Path(f"{tempDir.name}", "the-clone").resolve())

    with pytest.raises(NoRepoWidgetError):
        mainWindow.currentRepoWidget()  # no repo opened yet

    # Bring up clone dialog
    triggerMenuAction(mainWindow.menuBar(), "file/clone")
    cloneDialog: CloneDialog = findQDialog(mainWindow, "clone")
    waitUntilTrue(cloneDialog.isActiveWindow)
    assert not cloneDialog.ui.pathEdit.text()  # path initially empty
    assert -1 == cloneDialog.ui.urlEdit.currentIndex()
    assert not cloneDialog.ui.urlEdit.lineEdit().text()  # URL initially empty
    assert not cloneDialog.cloneButton.isEnabled()  # disallow cloning without an URL
    assert cloneDialog.ui.recurseSubmodulesCheckBox.isChecked()

    # Set URL in clone dialog
    cloneDialog.ui.urlEdit.setEditText(bare)
    QTest.qWait(0)
    assert "unpacked-repo-bare" in cloneDialog.ui.pathEdit.text()  # autofilled after entering URL
    assert cloneDialog.ui.protocolButton.isHidden()  # protocol swap button shouldn't be visible for file URLs

    # Test expanduser on manual path entry + whitespace stripping
    cloneDialog.ui.pathEdit.setFocus()
    cloneDialog.ui.pathEdit.setText("   ~/thisshouldwork   ")
    assert cloneDialog.path == str(Path("~/thisshouldwork").expanduser())

    # Disallow cloning to non-empty directory
    cloneDialog.ui.pathEdit.setText(tempDir.name)
    QTest.qWait(0)
    assert not cloneDialog.cloneButton.isEnabled()
    assert re.search(r"isn.t empty", QToolTip.text(), re.IGNORECASE)

    # Disallow cloning to empty path
    cloneDialog.ui.pathEdit.setText("")
    QTest.qWait(0)
    assert not cloneDialog.cloneButton.isEnabled()
    assert re.search(r"enter.+absolute path", QToolTip.text(), re.IGNORECASE)

    # Disallow cloning to file path
    cloneDialog.ui.pathEdit.setText(f"{wd}/master.txt")
    QTest.qWait(0)
    assert not cloneDialog.cloneButton.isEnabled()
    assert re.search(r"file at this path", QToolTip.text(), re.IGNORECASE)

    # Set target path in clone dialog
    cloneDialog.ui.browseButton.click()
    acceptQFileDialog(cloneDialog, "clone repository into", target)
    assert cloneDialog.ui.pathEdit.text() == target

    # Play with key file picker
    assert not cloneDialog.ui.keyFilePicker.checkBox.isChecked()
    cloneDialog.ui.keyFilePicker.checkBox.click()
    findQDialog(cloneDialog, "key file", QFileDialog).reject()
    assert not cloneDialog.ui.keyFilePicker.checkBox.isChecked()

    # Fire ze missiles
    assert cloneDialog.cloneButton.isEnabled()
    cloneDialog.cloneButton.click()
    del cloneDialog

    # Get RepoWidget for cloned repo
    rw = mainWindow.currentRepoWidget()

    # Check that the cloned repo's state looks OK
    clonedRepo = rw.repo
    assert os.path.samefile(clonedRepo.workdir, target)
    assert "submoname" in clonedRepo.listall_submodules_dict()

    # Look at some commit within the repo
    oid = Oid(hex="bab66b48f836ed950c99134ef666436fb07a09a0")
    rw.jump(NavLocator.inCommit(oid, "c/c1.txt"), check=True)

    # Bring up clone dialog again and check that the URL was added to the history
    triggerMenuAction(mainWindow.menuBar(), "file/clone")
    cloneDialog: CloneDialog = findQDialog(mainWindow, "clone")
    waitUntilTrue(cloneDialog.isActiveWindow)
    urlEdit = cloneDialog.ui.urlEdit
    assert urlEdit.currentText() == ""
    assert 0 <= urlEdit.findText("clear", Qt.MatchFlag.MatchContains)
    assert 0 <= urlEdit.findText(bare)
    # Select past URL
    urlEdit.setCurrentIndex(urlEdit.findText(bare))
    assert urlEdit.currentText() == bare
    # Clear clone history (must emit 'activated' for this one)
    urlEdit.activated.emit(urlEdit.findText("clear", Qt.MatchFlag.MatchContains))
    assert urlEdit.count() == 1
    cloneDialog.reject()


def testFetchNewRemoteBranches(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="localfs", preFetch=False)
    rw = mainWindow.openRepo(wd)

    assert "localfs/master" not in rw.repo.branches.remote
    assert all(n.data.startswith("refs/remotes/origin/") for n in rw.sidebar.walk() if n.kind == SidebarItem.RemoteBranch)

    node = rw.sidebar.findNode(lambda n: n.kind == SidebarItem.Remote and n.data == "localfs")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "fetch")

    assert "localfs/master" in rw.repo.branches.remote
    assert any(n.data.startswith("refs/remotes/localfs/") for n in rw.sidebar.walk() if n.kind == SidebarItem.RemoteBranch)


@pytest.mark.parametrize("method", ["sidebarmenu", "sidebarkey"])
def testDeleteRemoteBranch(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)
    rw = mainWindow.openRepo(wd)

    assert "localfs/no-parent" in rw.repo.branches.remote

    node = rw.sidebar.findNodeByRef("refs/remotes/localfs/no-parent")

    if method == "sidebarmenu":
        menu = rw.sidebar.makeNodeMenu(node)
        triggerMenuAction(menu, "delete")
    elif method == "sidebarkey":
        rw.sidebar.setFocus()
        rw.sidebar.selectNode(node)
        QTest.keyPress(rw.sidebar, Qt.Key.Key_Delete)
    else:
        raise NotImplementedError(f"unknown method {method}")

    acceptQMessageBox(rw, "really delete.+from.+remote repository")

    assert "localfs/no-parent" not in rw.repo.branches.remote
    with pytest.raises(KeyError):
        rw.sidebar.findNodeByRef("refs/remotes/localfs/no-parent")


def testDeleteRemoteBranchShadowedByTag(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)
    shell("git tag no-parent master", barePath)  # The remote has a tag named like the branch
    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/remotes/localfs/no-parent")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "delete")
    acceptQMessageBox(rw, "really delete.+from.+remote repository")

    assert "localfs/no-parent" not in rw.repo.branches.remote
    with RepoContext(barePath) as bareRepo:
        assert "refs/heads/no-parent" not in bareRepo.references
        assert "refs/tags/no-parent" in bareRepo.references


@pytest.mark.parametrize("method", ["sidebarmenu", "sidebarkey"])
def testRenameRemoteBranch(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)
    bareCopy = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)

    with RepoContext(bareCopy) as bareRepo:
        bareBranch = bareRepo.branches.local["no-parent"]
        unknownCommitId = bareRepo.create_commit(
            "refs/heads/no-parent",
            TEST_SIGNATURE,
            TEST_SIGNATURE,
            "new commit on remote that local copy doesn't have yet",
            bareRepo.head_tree.id, # bareBranch.peel(Tree).id,
            [bareBranch.peel(Commit).id])

    rw = mainWindow.openRepo(wd)

    assert "localfs/no-parent" in rw.repo.branches.remote
    assert rw.repo.branches.local["no-parent"].upstream_name == "refs/remotes/localfs/no-parent"

    node = rw.sidebar.findNodeByRef("refs/remotes/localfs/no-parent")
    if method == "sidebarmenu":
        menu = rw.sidebar.makeNodeMenu(node)
        triggerMenuAction(menu, "rename")
    elif method == "sidebarkey":
        rw.sidebar.setFocus()
        rw.sidebar.selectNode(node)
        QTest.keyPress(rw.sidebar, Qt.Key.Key_F2)
    else:
        raise NotImplementedError(f"unknown method {method}")

    dlg = findQDialog(rw, "rename")
    dlg.findChild(QLineEdit).setText("new-name")
    dlg.accept()

    assert "localfs/no-parent" not in rw.repo.branches.remote
    assert "localfs/new-name" in rw.repo.branches.remote
    with pytest.raises(KeyError):
        rw.sidebar.findNodeByRef("refs/remotes/localfs/no-parent")
    rw.sidebar.findNodeByRef("refs/remotes/localfs/new-name")

    assert rw.repo.branches.local["no-parent"].upstream_name == "refs/remotes/localfs/new-name"

    assert rw.repo.branches.remote["localfs/new-name"].target == unknownCommitId


def testRenameRemoteBranchShadowedByLocalBranch(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)
    shell("git branch localfs/new-name master", wd)  # A local branch named like the renamed remote branch
    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/remotes/localfs/no-parent")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "rename")
    dlg = findQDialog(rw, "rename")
    dlg.findChild(QLineEdit).setText("new-name")
    dlg.accept()

    assert rw.repo.branches.local["no-parent"].upstream_name == "refs/remotes/localfs/new-name"


@pytest.mark.parametrize("method", ["sidebar", "toolbar"])
def testFetchRemote(tempDir, mainWindow, method):
    wd = unpackRepo(tempDir)

    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)

    # Make some modifications to the bare repository that serves as a remote.
    # We're going to create a new branch and delete another.
    # The client must pick up on those modifications once it fetches the remote.
    shell("""
        git branch new-remote-branch
        git branch -d no-parent
    """, barePath)

    rw = mainWindow.openRepo(wd)

    # We only know about master and no-parent in the remote for now
    assert {"localfs/master", "localfs/no-parent"} == {
        x for x in rw.repo.branches.remote if x.startswith("localfs/") and x != "localfs/HEAD"}

    # Fetch the remote
    if method == "sidebar":
        node = rw.sidebar.findNode(lambda n: n.kind == SidebarItem.Remote and n.data == "localfs")
        menu = rw.sidebar.makeNodeMenu(node)
        triggerMenuAction(menu, "fetch")
    elif method == "toolbar":
        findChildWithText(mainWindow.mainToolBar, "fetch", QToolButton).click()
    else:
        raise NotImplementedError(f"Unsupported method {method}")

    # We must see that no-parent is gone and that new-remote-branch appeared
    assert {"localfs/master", "localfs/new-remote-branch"} == {
        x for x in rw.repo.branches.remote if x.startswith("localfs/") and x != "localfs/HEAD"}

    if GitDriver.supportsFetchPorcelain():
        assert findTextInWidget(mainWindow.statusBar2, "fetch complete")
        assert findTextInWidget(mainWindow.statusBar2, "localfs/new-remote-branch.+created")
        assert findTextInWidget(mainWindow.statusBar2, "localfs/no-parent.+deleted")
    else:
        warnings.warn("git too old")


def testFetchRemoteBranch(tempDir, mainWindow):
    oldHead = Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b")
    newHead = Oid(hex="6e1475206e57110fcef4b92320436c1e9872a322")

    wd = unpackRepo(tempDir)

    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)

    # Modify the master branch in the bare repository that serves as a remote.
    # The client must pick up on this modification once it fetches the remote branch.
    with RepoContext(barePath) as bareRepo:
        assert bareRepo.is_bare
        assert bareRepo.head.target == oldHead
        bareRepo.reset(newHead, ResetMode.SOFT)  # can't reset hard in bare repos, whatever...
        assert bareRepo.head.target == newHead

    rw = mainWindow.openRepo(wd)

    # We still think the remote's master branch is on the old head for now
    assert rw.repo.branches.remote["localfs/master"].target == oldHead

    # Fetch the remote branch
    node = rw.sidebar.findNodeByRef("refs/remotes/localfs/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "fetch")

    # Skip status bar test if vanilla git is pre-2.41 - we don't parse non-porcelain output
    if GitDriver.supportsFetchPorcelain():
        assert re.search(
            fr"localfs/master.+{str(oldHead)[:7]}.+{str(newHead)[:7]}",
            mainWindow.statusBar().currentMessage(),
            re.IGNORECASE)

    # The position of the remote's master branch should be up to date now
    assert rw.repo.branches.remote["localfs/master"].target == newHead

    if GitDriver.supportsFetchPorcelain():
        assert findTextInWidget(mainWindow.statusBar2, "fetch complete")
        assert findTextInWidget(mainWindow.statusBar2, f"localfs/master.+{id7(oldHead)}.+{id7(newHead)}")
    else:
        warnings.warn("git too old")


@pytest.mark.parametrize("scenario", ["slashInRemoteName", "renamingRefspec"])
def testPullUsesGitsUpstreamMapping(tempDir, mainWindow, scenario):
    # Git knows which remote and remote ref an upstream comes from; GF must not guess from the name
    wd = unpackRepo(tempDir)
    barePath = makeBareCopy(wd, addAsRemote="", preFetch=False, barePath=f"{tempDir.name}/bare.git")
    if scenario == "slashInRemoteName":
        remoteName, remoteRef, trackingRef = "my/fork", "refs/heads/master", "refs/remotes/my/fork/master"
        shell(f"git remote add my/fork {shlex.quote(barePath)}", wd)
    else:
        remoteName, remoteRef, trackingRef = "localfs", "refs/pull/7/head", "refs/remotes/localfs/pr/7"
        shell(f"""
            git remote add localfs {shlex.quote(barePath)}
            git config --add remote.localfs.fetch +refs/pull/*/head:refs/remotes/localfs/pr/*
        """, wd)
        shell("git update-ref refs/pull/7/head master", barePath)
    # Set the upstream in the config: "git branch -u" would map pr/7 back to refs/heads/pr/7
    shell(f"""
        git fetch {shlex.quote(remoteName)}
        git config branch.master.remote {remoteName}
        git config branch.master.merge {remoteRef}
        git commit --allow-empty -m 'only on the remote'
        git push {shlex.quote(barePath)} HEAD:{remoteRef}
        git reset --hard HEAD~1
        git update-ref {trackingRef} HEAD
    """, wd)  # Pushing to the remote's URL moved the tracking ref too, so move it back
    rw = mainWindow.openRepo(wd)
    oldHead = rw.repo.head_commit_id

    triggerMenuAction(rw.sidebar.makeNodeMenu(rw.sidebar.findNodeByRef("refs/heads/master")), "pull")

    newHead = rw.repo.references[trackingRef].target
    assert newHead != oldHead
    assert rw.repo.head_commit_id == newHead


def testFetchTrackedRemoteBranchWithRenamingRefspec(tempDir, mainWindow):
    # localfs/pr/7 comes from refs/pull/7/head; master tracks it, so Git knows that
    wd = unpackRepo(tempDir)
    barePath = makeBareCopy(wd, addAsRemote="", preFetch=False, barePath=f"{tempDir.name}/bare.git")
    shell("git update-ref refs/pull/7/head master", barePath)
    shell(f"""
        git remote add localfs {shlex.quote(barePath)}
        git config --add remote.localfs.fetch +refs/pull/*/head:refs/remotes/localfs/pr/*
        git fetch localfs
        git config branch.master.remote localfs
        git config branch.master.merge refs/pull/7/head
        git commit --allow-empty -m 'only on the remote'
        git push {shlex.quote(barePath)} HEAD:refs/pull/7/head
        git reset --hard HEAD~1
        git update-ref refs/remotes/localfs/pr/7 HEAD
    """, wd)  # Pushing to the remote's URL moved the tracking ref too, so move it back
    rw = mainWindow.openRepo(wd)
    oldTarget = rw.repo.references["refs/remotes/localfs/pr/7"].target

    node = rw.sidebar.findNodeByRef("refs/remotes/localfs/pr/7")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "fetch")

    assert rw.repo.references["refs/remotes/localfs/pr/7"].target != oldTarget


def testPullFromDeletedLocalUpstream(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("""
        git branch tmpup master
        git branch --track feat tmpup
        git switch feat
        git branch -D tmpup
    """, wd)
    rw = mainWindow.openRepo(wd)

    triggerMenuAction(rw.sidebar.makeNodeMenu(rw.sidebar.findNodeByRef("refs/heads/feat")), "pull")
    acceptQMessageBox(rw, "isn.t tracking an upstream")


@pytest.mark.parametrize("method", ["pull", "fetch"])
def testUpstreamDeletedOnRemoteAndPruned(tempDir, mainWindow, method):
    # E.g. the branch of a merged pull request, deleted on the server, then "git fetch --prune"
    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="localfs", preFetch=True, barePath=f"{tempDir.name}/bare.git")
    shell("""
        git push localfs master:gone
        git fetch localfs
        git branch --track feat localfs/gone
        git switch feat
        git push localfs --delete gone
        git fetch --prune localfs
    """, wd)
    rw = mainWindow.openRepo(wd)

    menu = rw.sidebar.makeNodeMenu(rw.sidebar.findNodeByRef("refs/heads/feat"))
    triggerMenuAction(menu, method)
    acceptQMessageBox(rw, "localfs/gone.+disappeared from the remote")


def testPullFetchesMissingRemoteTrackingRef(tempDir, mainWindow):
    """
    The upstream's remote-tracking ref is missing locally, but the branch still
    exists on the server: Pull fetches it, like git pull.
    """
    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="localfs", preFetch=True, barePath=f"{tempDir.name}/bare.git")
    shell("""
        git branch --track feat localfs/master
        git switch feat
        git reset --hard HEAD~1
        git update-ref -d refs/remotes/localfs/master
    """, wd)
    rw = mainWindow.openRepo(wd)

    menu = rw.sidebar.makeNodeMenu(rw.sidebar.findNodeByRef("refs/heads/feat"))
    triggerMenuAction(menu, "pull")

    upstreamTarget = rw.repo.references["refs/remotes/localfs/master"].target
    assert rw.repo.head_commit_id == upstreamTarget


def testPullFromLocalUpstream(tempDir, mainWindow):
    # Like git pull with branch.feat.remote = ".": nothing to fetch, then fast-forward
    wd = unpackRepo(tempDir)
    shell("""
        git branch --track feat master
        git switch feat
        git reset --hard HEAD~1
    """, wd)
    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/heads/feat")
    menu = rw.sidebar.makeNodeMenu(node)
    assert not findMenuAction(menu, "fetch").isEnabled()
    triggerMenuAction(menu, "pull")

    assert rw.repo.head_commit_id == rw.repo.references["refs/heads/master"].target


def testPullFromRemoteTrackingRefOfLocalRemote(tempDir, mainWindow):
    """
    A hand-written config can name remote "." with a remote-tracking ref as
    the merge ref. Like git pull, Pull has nothing to fetch then.
    """
    wd = unpackRepo(tempDir)
    shell("""
        git remote set-url origin /nonexistent
        git switch -q --no-track -c feat origin/master
        git config branch.feat.remote .
        git config branch.feat.merge refs/remotes/origin/master
        git reset -q --hard HEAD~1
    """, wd)  # Fetching from origin would fail
    rw = mainWindow.openRepo(wd)

    triggerMenuAction(rw.sidebar.makeNodeMenu(rw.sidebar.findNodeByRef("refs/heads/feat")), "pull")

    assert rw.repo.head_commit_id == rw.repo.references["refs/remotes/origin/master"].target


def testFetchRemoteBranchShadowedByTag(tempDir, mainWindow):
    oldHead = Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b")
    newHead = Oid(hex="6e1475206e57110fcef4b92320436c1e9872a322")
    wd = unpackRepo(tempDir)
    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)
    shell(f"""
        git update-ref refs/heads/master {newHead}
        git tag master {oldHead}
    """, barePath)  # The remote has a tag named like the branch
    rw = mainWindow.openRepo(wd)
    assert rw.repo.branches.remote["localfs/master"].target == oldHead

    node = rw.sidebar.findNodeByRef("refs/remotes/localfs/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "fetch")

    assert rw.repo.branches.remote["localfs/master"].target == newHead


def testFetchUpstreamThatNoRefTracks(tempDir, mainWindow):
    """
    After "git clone --single-branch", the config of another branch can name
    an upstream that no fetch refspec maps to a local ref. Fetching it only
    updates FETCH_HEAD, so there's no upstream to show new commits on:
    Fetch is disabled for that branch.
    """
    wd = unpackRepo(tempDir)
    shell("""
        git config remote.origin.fetch +refs/heads/master:refs/remotes/origin/master
        git config branch.no-parent.remote origin
        git config branch.no-parent.merge refs/heads/no-parent
    """, wd)
    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/heads/no-parent")
    menu = rw.sidebar.makeNodeMenu(node)
    assert not findMenuAction(menu, "fetch").isEnabled()


@pytest.mark.parametrize("pull", [False, True])
def testFetchRemoteBranchVanishes(tempDir, mainWindow, pull):
    oldHead = Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b")
    wd = unpackRepo(tempDir)

    # Modify the master branch in the bare repository that serves as a remote.
    # The client must pick up on this modification once it fetches the remote branch.
    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)
    shell("git branch -m master switcheroo", barePath)

    rw = mainWindow.openRepo(wd)

    # We still think the remote's master branch is on the old head for now
    assert rw.sidebar.findNodeByRef("refs/remotes/localfs/master")
    assert rw.repo.branches.remote["localfs/master"].target == oldHead

    if not pull:
        # Fetch the remote branch
        node = rw.sidebar.findNodeByRef("refs/remotes/localfs/master")
        menu = rw.sidebar.makeNodeMenu(node)
        triggerMenuAction(menu, "fetch")
    else:
        # Pull the remote branch
        node = rw.sidebar.findNodeByRef("refs/heads/master")
        menu = rw.sidebar.makeNodeMenu(node)
        triggerMenuAction(menu, "pull")

    # if gitBackend == "libgit2":
    #     acceptQMessageBox(rw, "localfs/master.+disappeared")
    #
    #     # It's gone
    #     assert "localfs/master" not in rw.repo.branches.remote
    #     with pytest.raises(KeyError):
    #         rw.sidebar.findNodeByRef("refs/remotes/localfs/master")

    acceptQMessageBox(rw, "couldn.+t find remote ref (refs/heads/)?master")
    # TODO: Should we automatically prune the branch in this case?


def testFetchRemoteBranchNoChange(tempDir, mainWindow):
    oldHead = Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b")
    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)

    rw = mainWindow.openRepo(wd)
    assert rw.repo.branches.remote["localfs/master"].target == oldHead

    node = rw.sidebar.findNodeByRef("refs/remotes/localfs/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "fetch")

    # Skip status bar test if vanilla git is pre-2.41 - we don't parse non-porcelain output
    if GitDriver.supportsFetchPorcelain():
        assert findTextInWidget(mainWindow.statusBar2, "no new commits")

    assert rw.repo.branches.remote["localfs/master"].target == oldHead


def testPullRemoteBranchAlreadyUpToDate(tempDir, mainWindow):
    oldHead = Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b")
    wd = unpackRepo(tempDir)
    makeBareCopy(wd, "localfs", preFetch=True, deleteOtherRemotes=True)

    rw = mainWindow.openRepo(wd)
    assert rw.repo.branches.remote["localfs/master"].target == oldHead
    assert rw.navLocator.context.isWorkdir()

    triggerMenuAction(mainWindow.menuBar(), "repo/pull")
    assert rw.navLocator.context.isWorkdir()
    assert "already up to date" in mainWindow.statusBar2.currentMessage().lower()
    assert rw.repo.branches.remote["localfs/master"].target == oldHead


def testFetchRemoteHistoryWithUnbornHead(tempDir, mainWindow):
    originWd = unpackRepo(tempDir)
    wd = tempDir.name + "/newrepo"

    pygit2.init_repository(wd)
    rw = mainWindow.openRepo(wd)
    triggerMenuAction(mainWindow.menuBar(), "repo/add remote")
    remoteDialog: RemoteDialog = findQDialog(rw, "add remote")
    remoteDialog.ui.urlEdit.setText(originWd)
    remoteDialog.ui.nameEdit.setText("localfs")
    remoteDialog.accept()

    assert rw.sidebar.findNodeByKind(SidebarItem.UnbornHead)
    assert rw.sidebar.findNodeByKind(SidebarItem.Remote)
    assert rw.sidebar.findNodeByRef("refs/remotes/localfs/master")
    with pytest.raises(KeyError):
        rw.sidebar.findNodeByKind(SidebarItem.LocalBranch)


def testFetchRemoteBranchNoUpstream(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git branch --unset-upstream master", wd)

    rw = mainWindow.openRepo(wd)
    node = rw.sidebar.findNodeByRef("refs/heads/master")
    menu = rw.sidebar.makeNodeMenu(node)
    assert not findMenuAction(menu, "fetch").isEnabled()


def testFetchRemoteBranchUnbornHead(tempDir, mainWindow):
    wd = initEmptyRepo(tempDir)
    upstreamWd = unpackRepo(tempDir)

    shell(f"""
        git remote add origin {shlex.quote(upstreamWd)}
        git fetch origin

        # Save tip of origin/master
        git rev-parse origin/master > .git/TEST_masterTip

        # Move origin/master back to initial commit so we have something to fetch
        echo 42e4e7c5e507e113ebbb7801b16b52cf867b7ce1 > .git/refs/remotes/origin/master
    """, wd)
    masterTip = Oid(hex=readTextFile(f"{wd}/.git/TEST_masterTip").strip())

    rw = mainWindow.openRepo(wd)
    assert masterTip != rw.repo.branches.remote["origin/master"].target
    node = rw.sidebar.findNodeByRef("refs/remotes/origin/master")
    menu = rw.sidebar.makeNodeMenu(node)

    triggerMenuAction(menu, "merge")
    acceptQMessageBox(rw, "create the initial commit")

    triggerMenuAction(menu, "fetch")
    assert masterTip == rw.repo.branches.remote["origin/master"].target


def testPullRemoteBranchNoUpstream(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git branch --unset-upstream master", wd)

    rw = mainWindow.openRepo(wd)
    tip = rw.repo.head_commit_id
    triggerMenuAction(mainWindow.menuBar(), "repo/pull")
    acceptQMessageBox(rw, "n.t tracking.+upstream")
    assert tip == rw.repo.head_commit_id


@pytest.mark.parametrize("remoteNeedsFetching", [True, False])
def testPullRemoteBranchAutoFastForward(tempDir, mainWindow, remoteNeedsFetching):
    newTip = Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b")
    oldTip = Oid(hex="42e4e7c5e507e113ebbb7801b16b52cf867b7ce1")

    wd = unpackRepo(tempDir)
    makeBareCopy(wd, "localfs", preFetch=True, deleteOtherRemotes=True)

    with RepoContext(wd) as repo:
        assert newTip == repo.head_commit_id
        repo.reset(oldTip, ResetMode.HARD)
        if remoteNeedsFetching:
            # "Forget" top of graph
            writeFile(f"{repo.path}/refs/remotes/localfs/master", str(oldTip))

    rw = mainWindow.openRepo(wd)
    assert oldTip == rw.repo.head_commit_id

    try:
        rw.repoModel.graph.getCommitRow(newTip)
        assert not remoteNeedsFetching
    except KeyError:
        assert remoteNeedsFetching
    rw.repoModel.graph.getCommitRow(oldTip)  # must not raise

    triggerMenuAction(mainWindow.menuBar(), "repo/pull")

    assert newTip == rw.repo.head_commit_id
    rw.repoModel.graph.getCommitRow(newTip)  # must not raise


def testPullRemoteBranchAutomaticFastForwardBlockedByConfig(tempDir, mainWindow):
    newTip = Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b")
    oldTip = Oid(hex="42e4e7c5e507e113ebbb7801b16b52cf867b7ce1")

    wd = unpackRepo(tempDir)
    makeBareCopy(wd, "localfs", preFetch=True, deleteOtherRemotes=True)

    with RepoContext(wd) as repo:
        assert newTip == repo.head_commit_id
        repo.reset(oldTip, ResetMode.HARD)
        repo.config["pull.ff"] = "false"

    rw = mainWindow.openRepo(wd)
    assert oldTip == rw.repo.head_commit_id

    rw.repoModel.graph.getCommitRow(newTip)
    rw.repoModel.graph.getCommitRow(oldTip)  # must not raise

    triggerMenuAction(mainWindow.menuBar(), "repo/pull")

    acceptQMessageBox(rw, r"can simply be fast-forwarded to .*localfs/master.+automatic fast-forward.+blocked by.+pull\.ff")

    assert newTip == rw.repo.head_commit_id
    rw.repoModel.graph.getCommitRow(newTip)  # must not raise


def testPullRemoteBranchCausesConflict(tempDir, mainWindow):
    wd = unpackRepo(tempDir, testRepoName="testrepoformerging")
    makeBareCopy(wd, "localfs", preFetch=True, deleteOtherRemotes=True)

    shell("""
        git branch master -u localfs/branch-conflicts

        # "Forget" top of graph
        git branch -d branch-conflicts
        git rev-parse localfs/branch-conflicts > .git/newTip
        git rev-parse localfs/branch-conflicts^1 > TEMP
        mv TEMP .git/refs/remotes/localfs/branch-conflicts
    """, wd)

    newTip = readOidFile(f"{wd}/.git/newTip")

    rw = mainWindow.openRepo(wd)
    assert not rw.repo.any_conflicts

    # "New" tip of branch-conflicts must not be visible in graph prior to pulling
    with pytest.raises(KeyError):
        rw.repoModel.graph.getCommitRow(newTip)

    # Pull, and detect a conflict.
    masterNode = rw.sidebar.findNodeByRef("refs/heads/master")
    triggerMenuAction(rw.sidebar.makeNodeMenu(masterNode), "pull")
    confirmMergeMessage = findQMessageBox(rw, "fix the conflicts")

    # After the fetch part of the pull is complete, the new tip must be visible
    # beneath the message box asking whether we want to merge.
    rw.repoModel.graph.getCommitRow(newTip)  # must not raise

    # Go ahead with the merge.
    confirmMergeMessage.accept()
    assert rw.repo.any_conflicts
    assert rw.navLocator.context.isWorkdir()


@pytest.mark.parametrize("asNewBranch", [False, True])
def testPush(tempDir, mainWindow, asNewBranch):
    oldHead = Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b")

    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="localfs", preFetch=True, keepOldUpstream=True)

    # Make some update in our repo
    shell("""
        echo 'hello' > pushme.txt
        git add pushme.txt
        git commit -m 'push this commit to the remote'
    """, wd)

    rw = mainWindow.openRepo(wd)
    newHead = rw.repo.head_commit_id

    # We still think the remote's master branch is on the old head for now
    assert rw.repo.branches.remote["localfs/master"].target == oldHead
    assert "localfs/new" not in rw.repo.branches.remote

    node = rw.sidebar.findNodeByRef("refs/heads/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "push")

    dlg: PushDialog = findQDialog(rw, "push.+branch")
    assert isinstance(dlg, PushDialog)

    i = dlg.ui.remoteBranchEdit.currentIndex()
    assert dlg.ui.remoteBranchEdit.itemText(i).startswith("origin/master")
    assert dlg.ui.trackCheckBox.isChecked()
    assert not dlg.willPushToNewBranch
    assert dlg.currentRemoteBranchFullName == "origin/master"
    assert re.search(r"already tracks.+origin/master", dlg.ui.trackingLabel.text(), re.IGNORECASE)

    if not asNewBranch:
        qcbSetIndex(dlg.ui.remoteBranchEdit, "localfs/master")
        assert not dlg.ui.trackCheckBox.isChecked()
        assert not dlg.willPushToNewBranch
        assert dlg.currentRemoteBranchFullName == "localfs/master"
    else:
        qcbSetIndex(dlg.ui.remoteBranchEdit, "new.+branch on .+localfs")
        assert dlg.ui.trackCheckBox.isChecked()
        assert dlg.ui.newRemoteBranchNameEdit.text() == "master-2"
        assert dlg.currentRemoteBranchFullName == "localfs/master-2"
        assert dlg.willPushToNewBranch

        dlg.ui.newRemoteBranchNameEdit.clear()
        assert dlg.willPushToNewBranch

        QTest.keyClicks(dlg.ui.newRemoteBranchNameEdit, "new")  # keyClicks ensures the correct signal is emitted
        assert re.search(r"will track.+localfs/new.+instead of.+origin/master", dlg.ui.trackingLabel.text(), re.IGNORECASE)
        assert dlg.currentRemoteBranchFullName == "localfs/new"
        assert dlg.willPushToNewBranch

    dlg.startOperationButton.click()

    if not asNewBranch:
        assert rw.repo.branches.remote["localfs/master"].target == newHead
    else:
        assert rw.repo.branches.remote["localfs/new"].target == newHead
        assert rw.repo.branches["master"].upstream_name == "refs/remotes/localfs/new"


def testShadowUpstream(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="remote2", preFetch=True, keepOldUpstream=True)

    # Make local branch 'master' track no upstream
    shell("git branch --unset-upstream master", wd)

    rw = mainWindow.openRepo(wd)
    pushDialog: PushDialog

    # Push master to remote2/master-2 without tracking it.
    triggerMenuAction(mainWindow.menuBar(), "repo/push")
    pushDialog = findQDialog(rw, "push.+branch")
    assert pushDialog.currentRemoteBranchFullName == "origin/master-2"
    qcbSetIndex(pushDialog.ui.remoteBranchEdit, r"new remote branch on.+remote2")
    assert pushDialog.currentRemoteBranchFullName == "remote2/master-2"
    pushDialog.ui.trackCheckBox.setChecked(False)
    pushDialog.okButton().click()

    # Open PushDialog on master again, remote2/master-2 should be automatically selected.
    triggerMenuAction(mainWindow.menuBar(), "repo/push")
    pushDialog = findQDialog(rw, "push.+branch")
    assert pushDialog.currentRemoteBranchFullName == "remote2/master-2"
    pushDialog.ui.trackCheckBox.setChecked(False)

    # Push master to remote2/no-parent, still without tracking it.
    qcbSetIndex(pushDialog.ui.remoteBranchEdit, r"remote2/no-parent")
    assert pushDialog.currentRemoteBranchFullName == "remote2/no-parent"
    pushDialog.ui.forcePushCheckBox.setChecked(True)
    pushDialog.ui.trackCheckBox.setChecked(False)
    pushDialog.okButton().click()

    # Open PushDialog on master again, remote2/no-parent should be automatically selected.
    triggerMenuAction(mainWindow.menuBar(), "repo/push")
    pushDialog = findQDialog(rw, "push.+branch")
    assert pushDialog.currentRemoteBranchFullName == "remote2/no-parent"
    pushDialog.reject()

    # Clear shadow upstream reference by setting an upstream manually.
    node = rw.sidebar.findNodeByRef("refs/heads/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "upstream branch/origin.master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "upstream branch/stop tracking upstream")

    # Open PushDialog; the shadow upstream reference should be lost (it used to be remote2/no-parent).
    triggerMenuAction(mainWindow.menuBar(), "repo/push")
    pushDialog = findQDialog(rw, "push.+branch")
    assert pushDialog.currentRemoteBranchFullName == "origin/master-2"
    pushDialog.reject()


def testPushNoBranch(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git checkout 49322bb", wd)
    rw = mainWindow.openRepo(wd)
    triggerMenuAction(mainWindow.menuBar(), "repo/push")
    acceptQMessageBox(rw, "switch to.+local branch")


def testPushNoRemotes(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git remote remove origin", wd)
    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/heads/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "push")
    acceptQMessageBox(rw, "add a remote")


def testPushMissingUpstream(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    bareCopy = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)

    with RepoContext(wd) as repo:
        # Connect 'master' to a missing upstream branch on 'localfs'.
        repo.config["branch.master.merge"] = "refs/heads/missing-upstream"

        # Add a dummy remote that comes before 'localfs' alphabetically,
        # ensuring that PushDialog doesn't fall back to an unrelated remote.
        repo.config["remote.aaafirst.url"] = "https://github.com/libgit2/pygit2"

    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByRef("refs/heads/master")
    menu = rw.sidebar.makeNodeMenu(node)
    triggerMenuAction(menu, "push")

    pushDialog = findQDialog(rw, "Push", t=PushDialog)
    assert re.match("new remote branch on .localfs.", pushDialog.ui.remoteBranchEdit.currentText(), re.IGNORECASE)
    assert pushDialog.ui.newRemoteBranchNameEdit.isVisible()
    assert pushDialog.ui.newRemoteBranchNameEdit.text() == "missing-upstream"

    pushDialog.startOperationButton.click()

    with RepoContext(bareCopy) as bareRepo:
        assert "missing-upstream" in bareRepo.branches


def testPushTagOnCreate(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, keepOldUpstream=True)

    with RepoContext(barePath) as bareRepo:
        assert "etiquette" not in bareRepo.listall_tags()

    # Remove origin so that we don't attempt to push to the network
    shell("git remote remove origin", wd)

    rw = mainWindow.openRepo(wd)

    node = rw.sidebar.findNodeByKind(SidebarItem.TagsHeader)
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "new tag.+HEAD")

    dlg: NewTagDialog = findQDialog(rw, "new tag")
    dlg.ui.nameEdit.setText("etiquette")
    assert not dlg.ui.pushCheckBox.isChecked()
    dlg.ui.pushCheckBox.setChecked(True)
    dlg.accept()

    with RepoContext(barePath) as bareRepo:
        assert "etiquette" in bareRepo.listall_tags()


def testPushExistingTag(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, keepOldUpstream=True)

    shell("git tag etiquette HEAD", wd)

    with RepoContext(barePath) as bareRepo:
        assert "etiquette" not in bareRepo.listall_tags()

    rw = mainWindow.openRepo(wd)
    node = rw.sidebar.findNodeByRef("refs/tags/etiquette")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "push to/localfs")

    with RepoContext(barePath) as bareRepo:
        assert "etiquette" in bareRepo.listall_tags()


def testPushAllTags(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)

    shell("""
        git tag etiquette1 HEAD
        git tag etiquette2 HEAD
        git tag etiquette3 HEAD
    """, wd)

    with RepoContext(barePath) as bareRepo:
        assert "etiquette1" not in bareRepo.listall_tags()
        assert "etiquette2" not in bareRepo.listall_tags()
        assert "etiquette3" not in bareRepo.listall_tags()

    rw = mainWindow.openRepo(wd)
    node = rw.sidebar.findNodeByKind(SidebarItem.TagsHeader)
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "push all tags to/localfs")

    with RepoContext(barePath) as bareRepo:
        assert "etiquette1" in bareRepo.listall_tags()
        assert "etiquette2" in bareRepo.listall_tags()
        assert "etiquette3" in bareRepo.listall_tags()


def testPushDeleteTag(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git tag etiquette HEAD", wd)

    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)
    with RepoContext(barePath) as bareRepo:
        assert "etiquette" in bareRepo.listall_tags()

    rw = mainWindow.openRepo(wd)
    node = rw.sidebar.findNodeByRef("refs/tags/etiquette")
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "delete")

    dlg: DeleteTagDialog = findQDialog(rw, "delete tag")
    assert not dlg.ui.pushCheckBox.isChecked()
    dlg.ui.pushCheckBox.setChecked(True)
    qcbSetIndex(dlg.ui.remoteComboBox, "localfs")
    dlg.accept()

    with RepoContext(barePath) as bareRepo:
        assert "etiquette" not in bareRepo.listall_tags()


def testPushReplacedTagFails(tempDir, mainWindow):
    replacedTag = "annotated_tag"

    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="localfs", preFetch=True, keepOldUpstream=True)

    # Remove origin so that we don't attempt to push to the network
    shell("git remote remove origin", wd)

    rw = mainWindow.openRepo(wd)
    assert rw.navLocator.commit != rw.repo.head_commit_id

    node = rw.sidebar.findNodeByKind(SidebarItem.TagsHeader)
    triggerMenuAction(rw.sidebar.makeNodeMenu(node), "new tag.+HEAD")

    dlg: NewTagDialog = findQDialog(rw, "new tag")
    dlg.ui.nameEdit.setText(replacedTag)
    assert dlg.ui.forceCheckBox.isEnabled()
    dlg.ui.forceCheckBox.setChecked(True)
    assert not dlg.ui.pushCheckBox.isChecked()
    dlg.ui.pushCheckBox.setChecked(True)
    dlg.accept()

    # We don't force-push tags, for now
    acceptQMessageBox(rw, "Updates were rejected because the tag already exists in the remote")

    # Make sure the local tag has at least been updated locally
    rw.sidebar.selectAnyRef(RefPrefix.TAGS + replacedTag)
    assert rw.navLocator.commit == rw.repo.head_commit_id


def testForcePushWithLeasePass(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="remote2", preFetch=True, deleteOtherRemotes=True)

    shell("git commit --amend -m'amended locally'", wd)

    rw = mainWindow.openRepo(wd)
    newOid = rw.repo.head_commit_id

    triggerMenuAction(mainWindow.menuBar(), "repo/push")
    pushDialog: PushDialog = findQDialog(rw, "push.+branch")
    pushDialog.ui.forcePushCheckBox.click()
    pushDialog.okButton().click()

    assert rw.repo.branches.remote["remote2/master"].target == newOid


def testForcePushWithLeaseRejected(tempDir, mainWindow):
    wd = unpackRepo(tempDir)

    bareCopy = makeBareCopy(wd, addAsRemote="remote2", preFetch=True, deleteOtherRemotes=True)

    with RepoContext(bareCopy) as bareRepo:
        _unknownCommitId = bareRepo.create_commit(
            "refs/heads/master",
            TEST_SIGNATURE,
            TEST_SIGNATURE,
            "new commit on remote that local copy doesn't have yet",
            bareRepo.head_tree.id,
            [bareRepo.head_commit_id])

    shell("git commit --amend -m'amended locally'", wd)

    rw = mainWindow.openRepo(wd)
    newOid = rw.repo.head_commit_id

    triggerMenuAction(mainWindow.menuBar(), "repo/push")
    pushDialog: PushDialog = findQDialog(rw, "push.+branch")
    pushDialog.ui.forcePushCheckBox.click()
    pushDialog.okButton().click()

    blurbLabel = pushDialog.ui.statusForm.ui.blurbLabel
    assert blurbLabel.isVisible()
    assert re.search(r"force.push.+rejected to prevent data loss", blurbLabel.text(), re.IGNORECASE)
    pushDialog.reject()

    assert rw.repo.branches.remote["remote2/master"].target != newOid


@pytest.mark.notParallelizableOnWindows
def testAbortPushInProgress(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    makeBareCopy(wd, addAsRemote="remote2", preFetch=True, deleteOtherRemotes=True)
    shell("git commit --allow-empty -m'hello'", wd)

    rw = mainWindow.openRepo(wd)
    oldOid = rw.repo.head_commit.parent_ids[0]
    newOid = rw.repo.head_commit_id

    assert rw.repo.branches.local["master"].target == newOid
    assert rw.repo.branches.remote["remote2/master"].target == oldOid

    with AsynchronousTaskContext(rw.taskRunner):
        triggerMenuAction(mainWindow.menuBar(), "repo/push")
        pushDialog = waitForQDialog(rw, "push.+branch", t=PushDialog)
        statusLabel = pushDialog.ui.statusForm.ui.statusLabel
        blurbLabel = pushDialog.ui.statusForm.ui.blurbLabel
        okButton = pushDialog.okButton()
        cancelButton = pushDialog.cancelButton()

        with DelayGitCommandContext():
            okButton.click()
            assert not okButton.isEnabled()
            assert statusLabel.isVisible()

            # Wait for wrapper script to actually start
            waitUntilTrue(lambda: findTextInWidget(statusLabel, "delaying"))

        # Send SIGTERM
        cancelButton.click()
        waitUntilTrue(okButton.isEnabled)

        failMessage = "git.+exited with.+SIGTERM"
        assert findTextInWidget(blurbLabel, failMessage)
        assert blurbLabel.isVisible()

        # Click cancel button again to dismiss the dialog
        cancelButton.click()

        assert rw.repo.branches.remote["remote2/master"].target == oldOid
        shell("git fetch remote2", wd)
        assert rw.repo.branches.remote["remote2/master"].target == oldOid


@pytest.mark.notParallelizableOnWindows
def testAbortPullInProgress(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    bareCopy = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)

    with RepoContext(bareCopy) as bareRepo:
        _unknownCommitId = bareRepo.create_commit(
            "refs/heads/master",
            TEST_SIGNATURE,
            TEST_SIGNATURE,
            "new commit on remote that local copy doesn't have yet",
            bareRepo.head_tree.id,
            [bareRepo.head_commit_id])

    rw = mainWindow.openRepo(wd)
    oldHead = rw.repo.head_commit_id

    assert rw.repo.branches.remote["localfs/master"].target == oldHead

    with AsynchronousTaskContext(rw.taskRunner):
        with DelayGitCommandContext():
            triggerMenuAction(mainWindow.menuBar(), "repo/pull")
            waitForSignal(rw.processDialog.becameVisible)
            assert rw.processDialog.isVisible()

        assert rw.processDialog.abortButton.isEnabled()
        assert findTextInWidget(rw.processDialog.abortButton, "abort")

        rw.processDialog.abortButton.click()
        assert findTextInWidget(rw.processDialog.abortButton, "SIGKILL")
        waitUntilTrue(lambda: not rw.taskRunner.isBusy())

        failMessage = "git.+exited with.+SIGTERM"
        waitForQMessageBox(rw, failMessage).reject()

        rw.refreshRepo()
        waitUntilTrue(lambda: not rw.taskRunner.isBusy())
        assert rw.repo.branches.remote["localfs/master"].target == oldHead


def testRemoteSkipFetchAll(tempDir, mainWindow):
    wd = unpackRepo(tempDir)

    for i in range(3):
        barePath = makeBareCopy(wd, addAsRemote=f"localfs{i}", preFetch=True,
                                deleteOtherRemotes=i == 0)

        # Create a "hello" branch in the bare repo that we will fetch
        shell("git branch hello", barePath)

    rw = mainWindow.openRepo(wd)

    # Make sure none of the branches we added are known yet
    refs = rw.repo.map_refs_to_ids()
    assert "refs/remotes/localfs0/hello" not in refs
    assert "refs/remotes/localfs1/hello" not in refs
    assert "refs/remotes/localfs2/hello" not in refs

    # Open "edit remote" dialog on localfs1
    node = rw.sidebar.findNode(lambda n: n.kind == SidebarItem.Remote and n.data == "localfs1")
    rw.sidebar.selectNode(node)
    triggerContextMenuAction(rw.sidebar.viewport(), "edit remote")

    # Tick "skip fetch all" checkbox
    dlg = findQDialog(rw, "edit remote", t=RemoteDialog)
    assert not dlg.ui.skipFetchAllCheckBox.isChecked()
    dlg.ui.skipFetchAllCheckBox.setChecked(True)
    dlg.accept()

    # Look for message in sidebar tooltip
    tip = rw.sidebar.nodeToFilterIndex(node).data(Qt.ItemDataRole.ToolTipRole)
    assert re.search("skipped when fetching all remotes", tip, re.IGNORECASE)

    # Fetch
    triggerMenuAction(mainWindow.menuBar(), "repo/fetch remote branches")

    # We should have fetched localfs0 and localfs2, but not localfs1
    refs = rw.repo.map_refs_to_ids()
    assert "refs/remotes/localfs0/hello" in refs
    assert "refs/remotes/localfs1/hello" not in refs, "localfs1 should have been skipped!"
    assert "refs/remotes/localfs2/hello" in refs


@pytest.mark.parametrize("enabled", [True, False])
def testAutoFetch(tempDir, mainWindow, enabled):
    """Test that auto-fetch works when enabled and conditions are met."""
    wd = unpackRepo(tempDir)
    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)

    shell("""
        git branch new-remote-branch
        git branch -d no-parent
    """, barePath)

    rw = mainWindow.openRepo(wd)

    with AsynchronousTaskContext(rw.taskRunner):
        # Enable or disable auto-fetch.
        GFApplication.applyPrefs(autoFetch=enabled, autoFetchMinutes=1)

        assert not rw.taskRunner.isBusy()

        assert {"localfs/master", "localfs/no-parent"} == {
            x for x in rw.repo.branches.remote if x.startswith("localfs/") and x != "localfs/HEAD"}

        # Manually trigger the auto-fetch timer timeout to simulate the timer firing.
        with DelayGitCommandContext(delay=2):  # Keep busy for a while so we can check the status message.
            rw.lastAutoFetchTime = 0
            rw.onAutoFetchTimerTimeout()

        # Check auto-fetch status message
        if enabled:
            waitUntilTrue(rw.taskRunner.isBusy)
            waitUntilTrue(mainWindow.statusBar2.busyLabel.isVisible)
            assert findTextInWidget(mainWindow.statusBar2.busyLabel, "busy: auto-fetch")

        waitUntilTrue(lambda: not rw.taskRunner.isBusy())

    branches = {x for x in rw.repo.branches.remote if x.startswith("localfs/") and x != "localfs/HEAD"}
    if enabled:
        assert branches == {"localfs/master", "localfs/new-remote-branch"}
        if GitDriver.supportsFetchPorcelain():
            assert findTextInWidget(mainWindow.statusBar2, "localfs/no-parent.+deleted")
            assert findTextInWidget(mainWindow.statusBar2, "localfs/new-remote-branch.+created")
        else:
            warnings.warn("git too old")
    else:
        assert branches == {"localfs/master", "localfs/no-parent"}


def testAutoFetchFailure(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    shell("git remote set-url origin https://this-will-fail-to-resolve.invalid/whatever.git", wd)

    GFApplication.applyPrefs(autoFetch=True, autoFetchMinutes=1)

    rw = mainWindow.openRepo(wd)

    # Manually trigger the auto-fetch timer timeout to simulate the timer firing
    rw.lastAutoFetchTime = 0
    rw.onAutoFetchTimerTimeout()

    # Make sure we're showing a discreet message in the status bar instead of a message box
    assert re.search("couldn.t auto-fetch", mainWindow.statusBar2.currentMessage(), re.IGNORECASE)


@pytest.mark.parametrize("source", [
    "GIT_SSH_COMMAND",
    pytest.param("PATH", marks=pytest.mark.skipif(WINDOWS, reason="Git for Windows runs its own ssh")),
])
def testCustomKeyUsesSameSshAsGit(tempDir, mainWindow, monkeypatch, source):
    """
    Git picks its ssh from GIT_SSH_COMMAND, then core.sshCommand, then 'ssh'
    on PATH. Adding our own ssh options must not change that choice.
    """
    shim = getTestDataPath("shims/sshlog.py")
    logPath = Path(tempDir.name, "ssh.log")
    monkeypatch.setenv("SSH_SHIM_LOG", str(logPath))

    if source == "GIT_SSH_COMMAND":
        # Takes precedence over core.sshCommand, which the test config sets
        monkeypatch.setenv("GIT_SSH_COMMAND", getShimCommand("sshlog.py"))
    else:
        # core.sshCommand would take precedence over PATH
        del pygit2.Config.get_global_config()["core.sshCommand"]

        binDir = Path(tempDir.name, "bin")
        binDir.mkdir()
        (binDir / "ssh").symlink_to(shim)
        monkeypatch.setenv("PATH", f"{binDir}{os.pathsep}{os.environ['PATH']}")

    wd = unpackRepo(tempDir)
    shell("git remote set-url origin ssh://git@example.invalid/whatever.git", wd)
    GFApplication.applyPrefs(autoFetch=True, autoFetchMinutes=1)
    rw = mainWindow.openRepo(wd)
    rw.repoModel.prefs.customKeyFile = getTestDataPath("keys/simple")

    rw.lastAutoFetchTime = 0
    rw.onAutoFetchTimerTimeout()
    assert re.search("couldn.t auto-fetch", mainWindow.statusBar2.currentMessage(), re.IGNORECASE)

    # Our shim ran, with our options
    sshArgs = readTextFile(logPath)
    assert "-i " in sshArgs
    assert "keys" in sshArgs and "simple" in sshArgs
    assert "example.invalid" in sshArgs


@pytest.mark.notParallelizableOnWindows
def testOngoingAutoFetchDoesntBlockOtherTasks(tempDir, mainWindow):
    from gitfourchette import settings
    gitCmd = settings.prefs.gitPath

    wd = unpackRepo(tempDir)
    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)
    shell("git branch new-remote-branch", barePath)

    rw = mainWindow.openRepo(wd)

    with AsynchronousTaskContext(rw.taskRunner):
        # Enable auto-fetch
        GFApplication.applyPrefs(autoFetch=True, autoFetchMinutes=1)

        # Manually trigger the auto-fetch timer timeout to simulate the timer firing.
        # Delay git to keep RepoTaskRunner busy for a few seconds.
        with DelayGitCommandContext():
            rw.lastAutoFetchTime = 0
            rw.onAutoFetchTimerTimeout()

        # Make sure we're auto-fetching right now
        assert isinstance(rw.taskRunner.currentTask, AutoFetchRemotes)

        # Don't delay git for the next task
        GFApplication.applyPrefs(gitPath=gitCmd)
        assert isinstance(rw.taskRunner.currentTask, AutoFetchRemotes)  # just making sure a future version of applyPrefs doesn't kill the task...

        # Perform a task - any task! - while auto-fetching is in progress.
        # It shouldn't be blocked by an ongoing auto-fetch.
        triggerMenuAction(mainWindow.menuBar(), "repo/new local branch")
        newBranchDialog = waitForQDialog(rw, "new branch", t=NewBranchDialog)
        newBranchDialog.ui.nameEdit.setText("not-blocked-by-auto-fetch")
        newBranchDialog.accept()
        waitUntilTrue(lambda: not rw.taskRunner.isBusy())
        assert "not-blocked-by-auto-fetch" in rw.repo.branches.local
        assert "localfs/new-remote-branch" not in rw.repo.branches.remote


@pytest.mark.notParallelizableOnWindows
def testTaskTerminationTerminatesProcess(tempDir, mainWindow):
    """Test that terminating a task also terminates its associated process."""
    wd = unpackRepo(tempDir)
    barePath = makeBareCopy(wd, addAsRemote="localfs", preFetch=True, deleteOtherRemotes=True)
    shell("git branch new-remote-branch", barePath)
    rw = mainWindow.openRepo(wd)

    with AsynchronousTaskContext(rw.taskRunner):
        # Start a fetch task that will take a while due to the delay command
        with DelayGitCommandContext(delay=30):
            triggerMenuAction(mainWindow.menuBar(), "repo/fetch remote branches")
            assert rw.taskRunner.isBusy()
        QTest.qWait(100)
        assert rw.taskRunner.isBusy(), "task should still be running"
        process = rw.taskRunner.currentTask.currentProcess
        assert process.state() != QProcess.ProcessState.NotRunning, "process should be running"

        rw.taskRunner.killCurrentTask()
        waitUntilTrue(lambda: not rw.taskRunner.isBusy())
        assert rw.taskRunner.currentTask is None, "task should be terminated"

        # Check that the branch was not fetched
        assert "localfs/new-remote-branch" not in rw.repo.branches.remote
