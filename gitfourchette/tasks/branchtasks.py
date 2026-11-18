# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

import logging

from gitfourchette.forms.newbranchdialog import NewBranchDialog
from gitfourchette.forms.resetheaddialog import ResetHeadDialog
from gitfourchette.forms.textinputdialog import TextInputDialog
from gitfourchette.gitdriver import argsIf, GitDriver
from gitfourchette.localization import *
from gitfourchette.nav import NavLocator
from gitfourchette.porcelain import *
from gitfourchette.qt import *
from gitfourchette.tasks.committasks import commitsLeftBehind, commitsOnlyOn, loadDraftFromMergeMsg
from gitfourchette.tasks.repotask import AbortTask, RepoTask, TaskPrereqs, TaskEffects
from gitfourchette.toolbox import *

logger = logging.getLogger(__name__)


def setUpstream(task: RepoTask, localRef: str, upstreamRef: str) -> RepoTask.Flow[None]:
    """
    Make a local branch track upstreamRef, typically refs/remotes/..., or
    another local branch (refs/heads/...). If upstreamRef is empty, remove the
    branch's upstream.

    Both arguments are full ref names. Git would resolve a short name like
    "origin/x" to a local branch named "origin/x" if one exists.
    """
    prefix, localName = RefPrefix.split(localRef)
    assert prefix == RefPrefix.HEADS

    task.epilog.effects |= TaskEffects.Upstreams

    if upstreamRef:
        assert upstreamRef.startswith((RefPrefix.REMOTES, RefPrefix.HEADS))
        yield from task.flowCallGit("branch", "--set-upstream-to", upstreamRef, localName)
    else:
        yield from task.flowCallGit("branch", "--unset-upstream", localName)


class SwitchBranch(RepoTask):
    def prereqs(self) -> TaskPrereqs:
        return TaskPrereqs.NoConflicts

    def flow(
            self,
            refName: str,
            askForConfirmation: bool = True,
            recurseSubmodules: bool = False,
            refreshUnderDetachedWarning: bool = False):
        prefix, newBranch = RefPrefix.split(refName)
        assert prefix == RefPrefix.HEADS

        branchObj: Branch = self.repo.branches.local[newBranch]

        if branchObj.is_checked_out():
            message = _("Branch {0} is already checked out.", bquo(newBranch))
            raise AbortTask(message, 'information')

        if askForConfirmation:
            text = _("Do you want to switch to branch {0}?", bquo(newBranch))
            verb = _("Switch")

            recurseCheckbox = None
            anySubmodules = bool(self.repo.listall_submodules_fast())
            if anySubmodules:
                recurseCheckbox = QCheckBox(_("Update submodules recursively"))
                recurseCheckbox.setChecked(True)

            yield from self.flowConfirm(text=text, verb=verb, checkbox=recurseCheckbox)
            recurseSubmodules = recurseCheckbox is not None and recurseCheckbox.isChecked()

        numLost = yield from commitsLeftBehind(self, refName)
        if numLost:
            if refreshUnderDetachedWarning:  # Refresh GraphView underneath dialog
                from gitfourchette.tasks import RefreshRepo
                yield from self.flowSubtask(RefreshRepo)

            branch, head = hquo(newBranch), tquo(shortHash(self.repoModel.headCommitId))
            if numLost == 1:
                text = _("If you switch to {0}, you might lose track of the <b>detached HEAD {1}</b> "
                         "because it isn’t reachable from any other branch.", branch, head)
            else:
                text = _n("If you switch to {0}, you might lose track of the <b>detached HEAD {1} and {n} more commit</b> "
                          "that aren’t reachable from any other branch.",
                          "If you switch to {0}, you might lose track of the <b>detached HEAD {1} and {n} more commits</b> "
                          "that aren’t reachable from any other branch.",
                          numLost - 1, branch, head)
            yesText = _("Switch to {0}", lquoe(newBranch))
            noText = _("Don’t Switch")
            yield from self.flowConfirm(text=text, icon='warning', verb=yesText, cancelText=noText)

        self.epilog.effects |= TaskEffects.Refs | TaskEffects.Head

        yield from self.flowCallGit(
            "checkout",
            "--progress",
            "--no-guess",
            *argsIf(recurseSubmodules, "--recurse-submodules"),
            newBranch)

        self.epilog.status = _("Switched to branch {0}.", tquo(newBranch))


class RenameBranch(RepoTask):
    def flow(self, refName: str):
        prefix, oldBranchName = RefPrefix.split(refName)
        assert prefix == RefPrefix.HEADS

        forbiddenBranchNames = self.repo.listall_branches(BranchType.LOCAL)
        forbiddenBranchNames.remove(oldBranchName)

        nameTaken = _("This name is already taken by another local branch.")

        dlg = TextInputDialog(
            self.parentWidget(),
            _("Rename local branch"),
            _("Enter new name:"),
            subtitle=_("Current name: {0}", oldBranchName))
        dlg.setText(oldBranchName)
        dlg.setValidator(lambda name: nameValidationMessage(name, forbiddenBranchNames, nameTaken))
        dlg.lineEdit.setValidator(ReplaceSpacesWithDashes())
        dlg.okButton.setText(_("Rename"))

        # Pre-select leaf name (e.g. in "folder/leaf" select only "leaf")
        NewBranchDialog.preSelectLeaf(dlg.lineEdit)

        yield from self.flowDialog(dlg)
        dlg.deleteLater()
        newBranchName = dlg.lineEdit.text()

        # Bail if identical to dodge AlreadyExistsError
        if newBranchName == oldBranchName:
            raise AbortTask()

        self.epilog.effects |= TaskEffects.Refs

        yield from self.flowCallGit("branch", "-m", oldBranchName, newBranchName)

        self.epilog.status = _("Branch {0} renamed to {1}.", tquo(oldBranchName), tquo(newBranchName))


class RenameBranchFolder(RepoTask):
    def flow(self, oldFolderRefName: str):
        prefix, oldFolderName = RefPrefix.split(oldFolderRefName)
        assert prefix == RefPrefix.HEADS
        assert not oldFolderName.endswith("/")
        oldFolderNameSlash = oldFolderName + "/"

        forbiddenBranches = set()
        folderBranches = []
        for oldBranchName in self.repo.listall_branches(BranchType.LOCAL):
            if oldBranchName.startswith(oldFolderNameSlash):
                folderBranches.append(oldBranchName)
            else:
                forbiddenBranches.add(oldBranchName)

        def transformBranchName(branchName: str, newFolderName: str) -> str:
            assert branchName.startswith(oldFolderName)
            newBranchName = newFolderName + branchName.removeprefix(oldFolderName)
            newBranchName = newBranchName.removeprefix("/")
            return newBranchName

        def validate(newFolderName: str) -> str:
            for oldBranchName in folderBranches:
                newBranchName = transformBranchName(oldBranchName, newFolderName)
                if newBranchName in forbiddenBranches:
                    return _("This name clashes with existing branch {0}.", tquo(newBranchName))
            # Finally validate the folder name itself as if it were a branch,
            # but don't test against existing refs (which we just did above),
            # and allow an empty name.
            if not newFolderName:
                return ""
            return nameValidationMessage(newFolderName, [])

        subtitle = _n("Folder {name} contains {n} branch.",
                      "Folder {name} contains {n} branches.",
                      len(folderBranches), name=lquoe(oldFolderName))

        dlg = TextInputDialog(
            self.parentWidget(),
            _("Rename branch folder"),
            _("Enter new name:"),
            subtitle=subtitle)
        dlg.setText(oldFolderName)
        dlg.setValidator(validate)
        dlg.okButton.setText(_("Rename"))
        dlg.lineEdit.setPlaceholderText(_("Leave blank to move the branches to the root folder."))
        dlg.lineEdit.setValidator(ReplaceSpacesWithDashes())

        yield from self.flowDialog(dlg)
        dlg.deleteLater()

        newFolderName = dlg.lineEdit.text()

        # Bail if identical to dodge AlreadyExistsError
        if newFolderName == oldFolderName:
            raise AbortTask()

        # Perform rename
        self.epilog.effects |= TaskEffects.Refs

        for oldBranchName in folderBranches:
            newBranchName = transformBranchName(oldBranchName, newFolderName)
            yield from self.flowCallGit("branch", "-m", oldBranchName, newBranchName)

        self.epilog.status = (
                _("Branch folder {0} renamed to {1}.", tquo(oldFolderName), tquo(newFolderName))
                + " "
                + _n("{n} branch affected.", "{n} branches affected.", len(folderBranches))
        )


class DeleteBranch(RepoTask):
    def flow(self, refName: str):
        prefix, localBranchName = RefPrefix.split(refName)
        assert prefix == RefPrefix.HEADS

        if refName == self.repo.head_branch_fullname:
            text = paragraphs(
                _("Cannot delete {0} because it is the current branch.", bquo(localBranchName)),
                _("Before you try again, switch to another branch."))
            raise AbortTask(text)

        numLost = yield from commitsOnlyOn(self, [refName])

        lines = [_("Really delete local branch {0}?", bquo(localBranchName))]
        if numLost:
            lines.append(_n("<b>{n} commit</b> on this branch isn’t reachable from any other branch, "
                            "so you might lose track of it.",
                            "<b>{n} commits</b> on this branch aren’t reachable from any other branch, "
                            "so you might lose track of them.",
                            n=numLost))
        lines.append(_("This cannot be undone!"))

        yield from self.flowConfirm(
            text=paragraphs(*lines),
            icon="warning" if numLost else "",
            verb=_("Delete branch"),
            buttonIcon="SP_DialogDiscardButton")

        target = self.repo.references[refName].target
        self.epilog.effects |= TaskEffects.Refs

        yield from self.flowCallGit("branch", "-D", localBranchName)

        self.epilog.status = _("Branch {0} deleted (commit at tip was {1}).",
                               tquo(localBranchName), tquo(shortHash(target)))


class DeleteBranchFolder(RepoTask):
    def flow(self, folderRefName: str):
        prefix, folderName = RefPrefix.split(folderRefName)
        assert prefix == RefPrefix.HEADS
        assert not folderName.endswith("/")
        folderNameSlash = folderName + "/"

        currentBranch = self.repo.head_branch_shorthand
        if currentBranch.startswith(folderNameSlash):
            text = paragraphs(
                _("Cannot delete folder {0} because it contains the current branch {1}.", bquo(folderName), bquo(currentBranch)),
                _("Before you try again, switch to another branch."))
            raise AbortTask(text)

        folderBranches = [b for b in self.repo.listall_branches(BranchType.LOCAL)
                          if b.startswith(folderNameSlash)]

        numLost = yield from commitsOnlyOn(self, [RefPrefix.HEADS + b for b in folderBranches])

        lines = [
            _("Really delete local branch folder {0}?", bquo(folderName)),
            _n("<b>{n}</b> branch will be deleted.", "<b>{n}</b> branches will be deleted.", n=len(folderBranches)
               ) + " " + _("This cannot be undone!")]
        if numLost:
            lines.insert(1, _n("<b>{n} commit</b> on these branches isn’t reachable from any other branch, "
                               "so you might lose track of it.",
                               "<b>{n} commits</b> on these branches aren’t reachable from any other branch, "
                               "so you might lose track of them.",
                               n=numLost))

        yield from self.flowConfirm(
            _("Delete branch folder"),
            paragraphs(*lines),
            detailList=folderBranches,
            icon="warning" if numLost else "",
            verb=_("Delete folder"),
            buttonIcon="SP_DialogDiscardButton")

        self.epilog.effects |= TaskEffects.Refs

        yield from self.flowCallGit("branch", "-D", *folderBranches)

        self.epilog.status = _n("{n} branch deleted in folder {name}.",
                                "{n} branches deleted in folder {name}.",
                                n=len(folderBranches), name=tquo(folderName))


class NewBranchFromCommit(RepoTask):
    def flow(self, tip: Oid, localName: str = "", suggestUpstream: str = "", checkUpstream: bool = False):
        repo = self.repo

        tipHashText = shortHash(tip)

        # Are we creating a branch at the tip of the current branch?
        if not repo.head_is_unborn and not repo.head_is_detached and repo.head.target == tip:
            # Let user know that's the HEAD
            tipHashText = f"HEAD ({tipHashText})"

            # Default to the current branch's name (if no name given)
            if not localName:
                localName = repo.head.shorthand

        # Collect upstream refnames and set initial localName (if we haven't been able to set it above).
        refsPointingHere = repo.listall_refs_pointing_at(tip)
        upstreams = []
        for r in refsPointingHere:
            prefix, shorthand = RefPrefix.split(r)
            if prefix == RefPrefix.HEADS:
                if not localName:
                    localName = shorthand
                upstream = self.repoModel.trackedUpstreams.get(r, "")
                if upstream and upstream in repo.references:  # Skip missing upstreams
                    upstreams.append(upstream)
            elif prefix == RefPrefix.REMOTES:
                if not localName:
                    _prefix, localName = split_remote_branch_shorthand(shorthand)
                upstreams.append(r)

        # Start with a unique name so the branch validator doesn't shout at us
        forbiddenBranchNames = repo.listall_branches(BranchType.LOCAL)
        localName = withUniqueSuffix(localName, forbiddenBranchNames)

        # Ensure no duplicate upstreams (stable order since Python 3.7+)
        upstreams = list(dict.fromkeys(upstreams))

        forbiddenBranchNames = repo.listall_branches(BranchType.LOCAL)

        commitMessage = repo[tip].peel(Commit).message
        commitMessage, _junk = messageSummary(commitMessage)

        showSubmoduleControls = bool(repo.listall_submodules_fast())

        dlg = NewBranchDialog(
            initialName=localName,
            target=tipHashText,
            targetSubtitle=commitMessage,
            upstreams=upstreams,
            reservedNames=forbiddenBranchNames,
            allowSwitching=not self.repo.any_conflicts,
            showSubmoduleControls=showSubmoduleControls,
            parent=self.parentWidget())

        if suggestUpstream:
            upstreamIndex = dlg.ui.upstreamComboBox.findData(suggestUpstream)
            if upstreamIndex >= 0:
                dlg.ui.upstreamCheckBox.setChecked(checkUpstream)
                dlg.ui.upstreamComboBox.setCurrentIndex(upstreamIndex)

        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.show()
        yield from self.flowDialog(dlg)
        dlg.deleteLater()

        localName = dlg.ui.nameEdit.text()
        switchTo = dlg.ui.switchToBranchCheckBox.isChecked()
        recurseSubmodules = dlg.ui.recurseSubmodulesCheckBox.isChecked()
        trackUpstream = ""
        if dlg.ui.upstreamCheckBox.isChecked():
            trackUpstream = dlg.ui.upstreamComboBox.currentData()

        # Create local branch
        self.epilog.effects |= TaskEffects.Refs | TaskEffects.Upstreams
        yield from self.flowCallGit("branch", localName, GitDriver.commitArg(tip))
        self.epilog.status = _("Branch {0} created on commit {1}.", tquo(localName), tquo(shortHash(tip)))

        # Optionally make it track an upstream branch
        if trackUpstream:
            yield from setUpstream(self, RefPrefix.HEADS + localName, trackUpstream)

        # Switch to it last (if user wants to)
        if switchTo:
            self.epilog.effects |= TaskEffects.Head
            yield from self.flowSubtask(
                SwitchBranch,
                RefPrefix.HEADS + localName,
                askForConfirmation=False,
                recurseSubmodules=recurseSubmodules,
                refreshUnderDetachedWarning=True)


class NewBranchFromHead(RepoTask):
    def prereqs(self):
        return TaskPrereqs.NoUnborn

    def flow(self):
        if self.repo.head_is_detached:
            yield from self.flowSubtask(NewBranchFromCommit, self.repo.head_commit_id)
        else:
            yield from self.flowSubtask(NewBranchFromRef, self.repo.head_branch_fullname)


class NewBranchFromRef(RepoTask):
    def flow(self, refname: str):
        prefix, name = RefPrefix.split(refname)

        if prefix == RefPrefix.HEADS:
            upstream = self.repoModel.trackedUpstreams.get(refname, "")
            tickUpstream = False

        elif prefix == RefPrefix.REMOTES:
            upstream = refname
            name = name.removeprefix(self.repo.branches.remote[name].remote_name + "/")
            tickUpstream = True

        else:
            raise NotImplementedError(f"Unsupported prefix for refname '{refname}'")

        target = self.repo.references[refname].target
        yield from self.flowSubtask(NewBranchFromCommit, target, name,
                                    suggestUpstream=upstream, checkUpstream=tickUpstream)


class EditUpstreamBranch(RepoTask):
    def flow(self, localRef: str, upstreamRef: str):
        # Bail if no-op ("git branch --unset-upstream" fails if there's nothing to unset)
        if upstreamRef:
            isNoOp = upstreamRef == self.repoModel.trackedUpstreams.get(localRef, "")
        else:
            # Same rule as the menu: unset what it shows, even if no local ref tracks it
            isNoOp = not self.repoModel.upstreamName(localRef)
        if isNoOp:
            raise AbortTask()

        yield from setUpstream(self, localRef, upstreamRef)

        _prefix, localBranchName = RefPrefix.split(localRef)
        self.repoModel.prefs.setShadowUpstream(localBranchName, "")  # Clear any shadow upstream

        if upstreamRef:
            _prefix, upstreamName = RefPrefix.split(upstreamRef)
            self.epilog.status = _("Branch {0} now tracks {1}.", tquo(localBranchName), tquo(upstreamName))
        else:
            self.epilog.status = _("Branch {0} now tracks no upstream.", tquo(localBranchName))


class ResetHead(RepoTask):
    def prereqs(self) -> TaskPrereqs:
        return TaskPrereqs.NoUnborn

    def flow(self, onto: Oid):
        branchName = self.repo.head_branch_shorthand
        commitMessage = self.repo.get_commit_message(onto)
        submoduleDict = self.repo.listall_submodules_dict()
        hasSubmodules = bool(submoduleDict)

        dlg = ResetHeadDialog(onto, branchName, commitMessage, hasSubmodules, parent=self.parentWidget())
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)  # don't leak dialog
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        yield from self.flowDialog(dlg)

        resetMode = dlg.activeMode
        recurseSubmodules = dlg.recurseSubmodules()

        self.epilog.effects |= TaskEffects.Refs | TaskEffects.Workdir

        if dlg.keepChanges():
            modeArg = "--keep"  # hard reset that keeps uncommitted changes
        else:
            modeArg = "--" + resetMode.name.lower()
            assert modeArg in ["--hard", "--mixed", "--soft"]

        yield from self.flowCallGit(
            "reset",
            modeArg,
            *argsIf(recurseSubmodules, "--recurse-submodules"),
            GitDriver.commitArg(onto))

        self.epilog.status = _("Branch {0} was reset to {1} ({mode}).",
                               tquo(branchName), tquo(shortHash(onto)), mode=modeArg)


class FastForwardBranch(RepoTask):
    def flow(self, localRef: str = ""):
        if not localRef:
            self.checkPrereqs(TaskPrereqs.NoUnborn | TaskPrereqs.NoDetached)
            localRef = self.repo.head_branch_fullname

        prefix, localBranchName = RefPrefix.split(localRef)
        assert prefix == RefPrefix.HEADS
        upstreamRef = self.repoModel.trackedUpstreams.get(localRef, "")
        if not upstreamRef or upstreamRef not in self.repo.references:
            raise AbortTask(_("Can’t fast-forward {0} because it isn’t tracking an upstream branch.",
                              bquo(localBranchName)))
        _prefix, upstreamName = RefPrefix.split(upstreamRef)

        isCurrentBranch = self.repo.branches.local[localBranchName].is_checked_out()

        upToDate = yield from self._withGit(localRef, upstreamRef, isCurrentBranch)

        ahead = False
        if upToDate:
            ahead = self.repo.references[upstreamRef].target != self.repo.references[localRef].target

        self.epilog.jumpTo = NavLocator.inRef(localRef)

        if upToDate:
            message = paragraphs(
                _("No fast-forwarding necessary."),
                _("Your local branch {0} is ahead of {1}.") if ahead else
                _("Your local branch {0} is already up to date with {1}."))
            message = message.format(bquo(localBranchName), bquo(upstreamName))
            self.epilog.status = stripHtml(message)
            yield from self.flowConfirm(text=message, canCancel=False, dontShowAgainKey="NoFastForwardingNecessary")

    def _withGit(self, localRef: str, upstreamRef: str, isCurrentBranch: bool):
        # Perform merge analysis with libgit2 first
        yield from self.flowEnterWorkerThread()
        analysis, _mergePref = self.repo.merge_analysis(self.repo.references[upstreamRef].target, localRef)
        yield from self.flowEnterUiThread()

        if analysis & MergeAnalysis.UP_TO_DATE:
            # Local branch is up to date with upstream branch, nothing to do.
            return True
        elif analysis == (MergeAnalysis.NORMAL | MergeAnalysis.FASTFORWARD):
            # Go ahead and fast-forward.
            pass
        elif analysis == MergeAnalysis.NORMAL:
            # Can't FF. Divergent branches?
            self._onDivergentBranches(localRef, upstreamRef, isCurrentBranch)  # this will abort
            raise AssertionError("unreachable")
        else:
            # Unborn or something...
            raise NotImplementedError(f"Cannot fast-forward with {analysis!r}.")

        self.epilog.effects |= TaskEffects.Refs
        if isCurrentBranch:
            self.epilog.effects |= TaskEffects.Head
            args = ["merge", "--ff-only", "--progress", upstreamRef]
        else:
            args = ["push", ".", f"{upstreamRef}:{localRef}"]

        driver = yield from self.flowCallGit(*args, autoFail=False)

        if driver.exitCode() != 0:
            self._onDivergentBranches(localRef, upstreamRef, isCurrentBranch)  # this will abort
            raise AssertionError("unreachable")

        return False

    def _onDivergentBranches(self, localRef: str, upstreamRef: str, isCurrentBranch: bool):
        parentWidget = self.parentWidget()
        _prefix, localBranchName = RefPrefix.split(localRef)
        _prefix, upstreamName = RefPrefix.split(upstreamRef)

        text = paragraphs(
            _("Can’t fast-forward {0} to {1}.", bquo(localBranchName), bquo(upstreamName)),
            _("The branches are divergent."))
        qmb = showWarning(parentWidget, self.name(), text)

        # If it's the checked-out branch, suggest merging
        if isCurrentBranch:
            mergeCaption = _("Merge into {0}", lquoe(localBranchName))
            mergeButton = qmb.addButton(mergeCaption, QMessageBox.ButtonRole.ActionRole)
            mergeButton.clicked.connect(lambda: MergeBranch.invoke(parentWidget, upstreamRef))

        raise AbortTask()


class MergeBranch(RepoTask):
    def prereqs(self) -> TaskPrereqs:
        return TaskPrereqs.NoUnborn

    def flow(self, them: str | Oid, silentFastForward=False, autoFastForwardOptionName=""):
        # Figure out oid
        if isinstance(them, str):
            assert them.startswith("refs/")
            reference = self.repo.references[them]
            target = reference.target
            theirShorthand = reference.shorthand
            assert reference.type == ReferenceType.DIRECT
            assert isinstance(target, Oid)
            # The commit git merges, then the ref it names in the merge message
            revParseArgs = [theirShorthand, "--symbolic-full-name", theirShorthand]
            expected, unambiguousArg = [str(target), them], them
        else:
            assert isinstance(them, Oid)
            target = them
            theirShorthand = shortHash(them)
            # Bare, as git merge gets it: "<hash>^{commit}" would ignore a blob sharing the prefix
            revParseArgs = [theirShorthand]
            # Unlike GitDriver.commitArg: git merge reads a full hash as a hash first,
            # and "^{commit}" would show up in the merge message
            expected, unambiguousArg = [str(target)], str(target)

        # Pass the short name to git for a nicer merge message, unless git would resolve it
        # to something else (e.g. a tag or local branch sharing a ref's name, a ref named
        # like a short or full hash, or another object whose hash starts the same way)
        driver = yield from self.flowCallGit("rev-parse", *revParseArgs, autoFail=False)
        theirArg = theirShorthand if driver.stdoutScrollback().split() == expected else unambiguousArg

        # Run merge analysis on background thread
        yield from self.flowEnterWorkerThread()
        self.repo.refresh_index()
        anyStagedFiles = self.repo.any_staged_changes
        anyConflicts = self.repo.any_conflicts
        myShorthand = self.repo.head_branch_shorthand
        analysis, pref = self.repo.merge_analysis(target)
        wantMergeCommit = True

        yield from self.flowEnterUiThread()
        logger.info(f"Merge analysis: {analysis!r} {pref!r}")

        if anyConflicts:
            message = paragraphs(
                _("Merging is not possible right now because you have unresolved conflicts."),
                _("Fix the conflicts to proceed."))
            raise AbortTask(message)

        elif anyStagedFiles:
            message = paragraphs(
                _("Merging is not possible right now because you have staged changes."),
                _("Commit your changes or stash them to proceed."))
            raise AbortTask(message)

        elif analysis == MergeAnalysis.UP_TO_DATE:
            message = paragraphs(
                _("No merge is necessary."),
                _("Your branch {0} is already up to date with {1}.", bquo(myShorthand), bquo(theirShorthand)))
            raise AbortTask(message, icon="information")

        elif analysis == MergeAnalysis.UNBORN:
            message = _("Cannot merge into an unborn head.")
            raise AbortTask(message)

        elif analysis == MergeAnalysis.FASTFORWARD | MergeAnalysis.NORMAL:
            if silentFastForward:
                wantMergeCommit = False
            else:
                wantMergeCommit = yield from self.confirmFastForward(myShorthand, theirShorthand, target, autoFastForwardOptionName)

        elif analysis == MergeAnalysis.NORMAL:
            title = _("Merging may cause conflicts")
            message = paragraphs(
                _("Merging {0} into {1} may cause conflicts.", bquo(theirShorthand), bquo(myShorthand)),
                _("You will need to fix the conflicts, if any. Then, commit the result to conclude the merge."))
            yield from self.flowConfirm(title=title, text=message, verb=_("Merge"),
                                        dontShowAgainKey="MergeMayCauseConflicts")

        else:
            raise NotImplementedError(f"Unsupported MergeAnalysis! ma={analysis!r} mp={pref!r}")

        # -----------------------------------------------------------
        # Actually perform the fast-forward or the merge

        yield from self._withGit(wantMergeCommit, theirArg)

        if wantMergeCommit:
            self.epilog.jumpTo = NavLocator.inWorkdir()
            self.epilog.status = _("Merging {0} into {1}.", tquo(theirShorthand), tquo(myShorthand))
        else:
            self.epilog.status = _("Branch {0} fast-forwarded to {1}.", tquo(myShorthand), tquo(theirShorthand))

    def confirmFastForward(self, myShorthand: str, theirShorthand: str, target: Oid, autoFastForwardOptionName: str):
        title = _("Fast-forwarding possible")
        message = _("Your branch {0} can simply be fast-forwarded to {1}.", bquo(myShorthand), bquo(theirShorthand))

        if autoFastForwardOptionName:
            notice = _("Automatic fast-forwarding is blocked by the {0} option in your Git config.", tquo("pull.ff"))
            message += f"<p><small>{notice}</small></p>"

        hint = paragraphs(
            _("<b>Fast-forwarding</b> means that the tip of your branch will be moved to a more "
              "recent commit in a linear path, without the need to create a merge commit."),
            _("In this case, {0} will be fast-forwarded to {1}.", bquo(myShorthand), bquo(shortHash(target))))

        ffText = _("Fast-Forward")
        mergeText = _("Create Merge Commit")
        result = yield from self.flowConfirm(title=title, text=message, verb=ffText,
                                             actionButton=mergeText, helpText=hint)

        return result == mergeText

    def _withGit(self, wantMergeCommit: bool, theirArg: str):
        self.epilog.effects |= TaskEffects.Refs | TaskEffects.Workdir

        driver = yield from self.flowCallGit(
            "merge",
            "--no-commit",
            "--no-edit",
            "--progress",
            "--verbose",
            *argsIf(wantMergeCommit, "--no-ff"),
            *argsIf(not wantMergeCommit, "--ff-only"),
            theirArg,
            autoFail=False  # don't abort the task if process returns non-0 (= conflicts)
        )

        if driver.exitCode() != 0:
            # If there are conflicts, "git merge" exits with nonzero and the
            # repo enters the MERGE state. If git exited with nonzero WITHOUT
            # entering the MERGE state, some other problem occurred.
            # (I guess we could infer this from the value of the exit code, but
            # it doesn't seem to be documented.)
            logger.warning(f"git merge rc={driver.exitCode()} - stderr: {driver.stderrScrollback()}")

            if self.repo.state() != RepositoryState.MERGE:
                raise AbortTask.fromGitError(driver)

        if wantMergeCommit:
            yield from loadDraftFromMergeMsg(self, driver.exitCode() != 0)


class RecallCommit(RepoTask):
    def flow(self):
        dlg = TextInputDialog(
            self.parentWidget(),
            _("Recall lost commit"),
            _("If you know the hash of a commit that isn’t part of any branches anymore, "
              "{app} will try to recall it for you.", app=qAppName()))
        dlg.okButton.setText(_("Recall"))

        yield from self.flowDialog(dlg)
        dlg.deleteLater()
        needle = dlg.lineEdit.text()

        self.epilog.effects |= TaskEffects.Refs
        obj = self.repo[needle]
        commit: Commit = obj.peel(Commit)
        branchName = f"recall-{shortHash(commit.id)}"
        branchName = withUniqueSuffix(branchName, self.repo.listall_branches())
        yield from self.flowCallGit("branch", branchName, GitDriver.commitArg(commit.id))
        self.epilog.jumpTo = NavLocator.inCommit(commit.id)
