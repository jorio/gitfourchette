# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

"""
Remote access tasks.
"""

import logging
from contextlib import suppress

from gitfourchette.forms.pushdialog import PushDialog
from gitfourchette.forms.textinputdialog import TextInputDialog
from gitfourchette.gitdriver import GitDriver, VanillaFetchStatusFlag, argsIf
from gitfourchette.localization import *
from gitfourchette.nav import NavLocator
from gitfourchette.porcelain import *
from gitfourchette.qt import *
from gitfourchette.tasks.jumptasks import RefreshRepo
from gitfourchette.tasks.repotask import TaskPrereqs
from gitfourchette.tasks.branchtasks import MergeBranch
from gitfourchette.tasks.repotask import AbortTask, RepoTask, TaskEffects
from gitfourchette.toolbox import *

logger = logging.getLogger(__name__)


def autoDetectUpstream(repo: Repo, noUpstreamMessage: str = ""):
    branchName = repo.head_branch_shorthand
    branch = repo.branches.local[branchName]

    if not branch.upstream:
        message = noUpstreamMessage or _("Can’t fetch new commits on {0} because this branch isn’t tracking an upstream branch.")
        message = message.format(bquoe(branch.shorthand))
        raise AbortTask(message)

    return branch.upstream


def formatUpdatedRefs(
        updatedTips: dict[str, tuple[str, Oid, Oid]],
        header: str,
        noNewCommits="",
        skipUpToDate=False,
) -> str:
    messages = []
    for ref, (flag, oldTip, newTip) in updatedTips.items():
        rp, rb = RefPrefix.split(ref)
        if not rp:  # no "refs/" prefix, e.g. FETCH_HEAD, etc.
            continue
        if flag == VanillaFetchStatusFlag.UpToDate:
            if skipUpToDate:
                continue
            ps = _("{0} is already up to date with {1}.", tquo(rb), shortHash(oldTip))
        elif flag == VanillaFetchStatusFlag.NewRef:
            ps = _("{0} created: {1}.", tquo(rb), shortHash(newTip))
        elif flag == VanillaFetchStatusFlag.PrunedRef:
            ps = _("{0} deleted, was {1}.", tquo(rb), shortHash(oldTip))
        else:  # ' ' (fast forward), '+' (forced update), '!' (error)
            ps = _("{0}: {1} → {2}.", tquo(rb), shortHash(oldTip), shortHash(newTip))
        messages.append(ps)
    if not messages:
        messages.append(noNewCommits or _("No new commits."))
    return " ".join([header] + messages)


class DeleteRemoteBranch(RepoTask):
    def flow(self, refName: str):
        prefix, remoteBranchShorthand = RefPrefix.split(refName)
        assert prefix == RefPrefix.REMOTES

        remoteName, branchNameOnRemote = split_remote_branch_shorthand(remoteBranchShorthand)

        text = paragraphs(
            _("Really delete branch {0} from the remote repository?", bquo(remoteBranchShorthand)),
            _("The remote branch will disappear for all users of remote {0}.", bquo(remoteName))
            + " " + _("This cannot be undone!"))
        verb = _("Delete on remote")
        yield from self.flowConfirm(text=text, verb=verb, buttonIcon="SP_DialogDiscardButton")

        self.epilog.effects |= TaskEffects.Remotes | TaskEffects.Refs
        yield from self.flowCallGit(
            "push",
            "--porcelain",
            "--progress",
            "--delete",
            "--",
            remoteName,
            RefPrefix.HEADS + branchNameOnRemote)  # Full name, or Git may pick a tag of the same name

        self.epilog.status = _("Remote branch {0} deleted.", tquo(remoteBranchShorthand))


class RenameRemoteBranch(RepoTask):
    def flow(self, refName: str):
        prefix, remoteBranchShorthand = RefPrefix.split(refName)
        assert prefix == RefPrefix.REMOTES
        remoteName, branchName = split_remote_branch_shorthand(remoteBranchShorthand)
        newBranchName = branchName  # naked name, NOT prefixed with the name of the remote

        reservedNames = self.repo.listall_remote_branches(self.repoModel.remotes).get(remoteName, [])
        with suppress(ValueError):
            reservedNames.remove(branchName)
        nameTaken = _("This name is already taken by another branch on this remote.")

        dlg = TextInputDialog(
            self.parentWidget(),
            _("Rename remote branch {0}", tquoe(remoteBranchShorthand)),
            _("WARNING: This will rename the branch for all users of the remote!") + "<br>" + _("Enter new name:"))
        dlg.setText(newBranchName)
        dlg.setValidator(lambda name: nameValidationMessage(name, reservedNames, nameTaken))
        dlg.okButton.setText(_("Rename on remote"))

        yield from self.flowDialog(dlg)
        dlg.deleteLater()

        # Naked name, NOT prefixed with the name of the remote
        newBranchName = dlg.lineEdit.text()

        # Find local branches using this upstream
        adjustUpstreams: list[str] = []
        for localRef, upstreamRef in self.repoModel.trackedUpstreams.items():
            if upstreamRef == refName:
                adjustUpstreams.append(localRef)

        self.epilog.effects |= TaskEffects.Remotes | TaskEffects.Refs | TaskEffects.Upstreams

        # First, make a new branch pointing to the same ref as the old one
        refspec1 = f"{refName}:{RefPrefix.HEADS}{newBranchName}"

        # Next, delete the old branch
        refspec2 = f":{RefPrefix.HEADS}{branchName}"

        logger.info(f"Rename remote branch: remote: {remoteName}; refspec: {[refspec1, refspec2]}; "
                    f"adjust upstreams: {adjustUpstreams}")

        # For safety, make sure we're up to date on this branch
        yield from self.flowSubtask(FetchRemoteBranch, refName)

        # Then go ahead with the push
        yield from self.flowCallGit(
            "push",
            "--porcelain",
            "--progress",
            "--atomic",
            "--",
            remoteName,
            refspec1,
            refspec2)

        # Full refname: "remote/branch" would be ambiguous if a local branch had that name
        newRemoteRef = f"{RefPrefix.REMOTES}{remoteName}/{newBranchName}"
        for localRef in adjustUpstreams:
            _prefix, localName = RefPrefix.split(localRef)
            yield from self.flowCallGit("branch", "--set-upstream-to", newRemoteRef, localName)

        self.epilog.status = _("Remote branch {0} renamed to {1}.", tquo(remoteBranchShorthand), tquo(newBranchName))


class FetchRemotes(RepoTask):
    def flow(self, singleRemoteName: str = ""):
        # Bail now if there's no remote to fetch all from. (RepoModel.remotes
        # may not list a remote that a parent task has just added.)
        if not singleRemoteName and not self.repoModel.remotes:
            text = paragraphs(
                _("To fetch remote branches, you must first add a remote to your repo."),
                _("You can do so via <i>“Repo &rarr; Add Remote”</i>."))
            raise AbortTask(text)

        self.epilog.effects |= TaskEffects.Remotes | TaskEffects.Refs
        driver = yield from self.flowCallGit(
            "fetch",
            "--prune",
            "--progress",
            *argsIf(GitDriver.supportsFetchPorcelain(), "--porcelain", "--verbose"),
            *argsIf(not singleRemoteName, "--all"),
            *argsIf(bool(singleRemoteName), "--no-all", "--", singleRemoteName))

        # Old git: no --porcelain support, don't attempt to parse the ref table
        if not GitDriver.supportsFetchPorcelain():  # pragma: no cover
            return

        updatedRefs = driver.readFetchPorcelainUpdatedRefs()
        self.epilog.status = formatUpdatedRefs(updatedRefs, _("Fetch complete."), skipUpToDate=True)


class AutoFetchRemotes(RepoTask):
    def isFreelyInterruptible(self) -> bool:
        return True

    def broadcastProcesses(self) -> bool:
        # Don't pop up a ProcessDialog for this task.
        return False

    def flow(self):
        # Bail now if we don't have any remotes
        if not self.repoModel.remotes:
            return

        self.epilog.effects |= TaskEffects.Remotes | TaskEffects.Refs
        driver = yield from self.flowCallGit(
            "fetch",
            "--all",
            "--prune",
            "--progress",
            *argsIf(GitDriver.supportsFetchPorcelain(), "--porcelain", "--verbose"),
            autoFail=False)

        if driver.exitCode() == 0:
            # Old git: no --porcelain support, don't attempt to parse the ref table
            if not GitDriver.supportsFetchPorcelain():  # pragma: no cover
                return

            updatedRefs = driver.readFetchPorcelainUpdatedRefs()
            self.epilog.status = formatUpdatedRefs(updatedRefs, _("Auto-fetch complete."), skipUpToDate=True)
            return

        # In case of failure, don't steal the user's attention with an obnoxious
        # message box - we may simply be offline and the app may be in the background.
        # Instead, show a subdued message in the status bar.
        message = " ".join([
            _("Couldn’t auto-fetch."),
            _("Git command exited with code {0}.", driver.formatExitCode()),
            tquo(elide(driver.stderrScrollback().strip(), Qt.TextElideMode.ElideRight, 72)),
        ])

        # Prevent chaining RefreshRepo so that the message remains visible in the status bar.
        self.epilog.effects = TaskEffects.Nothing

        raise AbortTask(message, asStatusMessage=True)


class FetchRemoteBranch(RepoTask):
    def flow(self, refName: str = "", debrief: bool = True):
        if not refName:
            refName = autoDetectUpstream(self.repo).name
            if refName.startswith(RefPrefix.HEADS):
                # The upstream is a local branch (branch.<name>.remote = "."): nothing to fetch
                assert not debrief, "should not allow fetching local upstream as standalone task"
                return

        prefix, shorthand = RefPrefix.split(refName)
        assert prefix == RefPrefix.REMOTES
        remoteName, remoteBranch = split_remote_branch_shorthand(shorthand)

        self.epilog.effects |= TaskEffects.Remotes | TaskEffects.Refs

        driver = yield from self.flowCallGit(
            "fetch",
            "--progress",
            "--no-tags",
            *argsIf(GitDriver.supportsFetchPorcelain(), "--porcelain", "--verbose"),
            "--",
            remoteName,
            RefPrefix.HEADS + remoteBranch)  # Full name, or Git may fetch a tag of the same name

        # Old git: no --porcelain support, don't attempt to parse the ref table
        if not GitDriver.supportsFetchPorcelain():  # pragma: no cover
            return

        updatedRefs = driver.readFetchPorcelainUpdatedRefs()
        flag, _oldTarget, newTarget = updatedRefs[refName]

        self.epilog.status = formatUpdatedRefs(
            updatedRefs,
            _("Fetch complete."),
            noNewCommits=_("No new commits on {0}.", lquo(shorthand)),
            skipUpToDate=True)

        # Jump to new commit if there was an update and the branch didn't vanish
        if flag not in [VanillaFetchStatusFlag.UpToDate, VanillaFetchStatusFlag.PrunedRef]:
            self.epilog.jumpTo = NavLocator.inCommit(newTarget)

        if flag == VanillaFetchStatusFlag.PrunedRef:
            # Raise exception to prevent PullBranch from continuing
            # TODO: This does not actually occur when fetching a single branch!
            raise AbortTask(_("{0} has disappeared from the remote server.", bquoe(shorthand)))


class PullBranch(RepoTask):
    def prereqs(self) -> TaskPrereqs:
        return TaskPrereqs.NoUnborn | TaskPrereqs.NoDetached

    def flow(self):
        # Auto-detect the upstream now so we can bail early
        # with a helpful message if there's no upstream.
        noUpstreamMessage = _("Can’t pull new commits into {0} because this branch isn’t tracking an upstream branch.")
        autoDetectUpstream(self.repo, noUpstreamMessage)

        # First, fetch the remote branch.
        # By default, FetchRemoteBranch will fetch the upstream for the current branch.
        yield from self.flowSubtask(FetchRemoteBranch, debrief=False)

        # If we're already up to date, bail now.
        # Note that we're re-resolving the upstream branch after fetching so we have a fresh target.
        upstreamBranch = autoDetectUpstream(self.repo, noUpstreamMessage)
        newUpstreamTarget = upstreamBranch.target
        if self.repo.head_commit_id == newUpstreamTarget:
            self.epilog.status = (
                    _p("toolbar", "Pull") + _(":") + " " +
                    _("Your local branch {0} is already up to date with {1}.",
                      tquo(self.repo.head_branch_shorthand),
                      tquo(upstreamBranch.shorthand)))
            return

        # Let user look at the new state of the graph beneath any dialog boxes.
        yield from self.flowSubtask(RefreshRepo, effectFlags=TaskEffects.Refs, jumpTo=self.epilog.jumpTo)

        # Consume jumpTo (which bubbled up from fetchSubtask) so the next subtask can override it
        self.epilog.jumpTo = NavLocator.Empty

        # Fast-forward, or merge.
        try:
            silentFastForward = self.repo.config.get_bool("pull.ff")
        except (KeyError, GitError):
            silentFastForward = True
        yield from self.flowSubtask(MergeBranch, upstreamBranch.name,
                                    silentFastForward=silentFastForward, autoFastForwardOptionName="pull.ff")


class UpdateSubmodule(RepoTask):
    def flow(self, submoduleName: str):
        submodule = self.repo.submodules[submoduleName]
        self.epilog.effects |= TaskEffects.Workdir
        yield from self.flowCallGit("submodule", "update", "--init", pathspecs=[submodule.path])
        self.epilog.status = _("Submodule updated.")


class UpdateSubmodulesRecursive(RepoTask):
    def flow(self):
        self.epilog.effects |= TaskEffects.Workdir
        yield from self.flowCallGit("submodule", "update", "--init", "--recursive")
        self.epilog.status = _("Submodules updated recursively.")


class PushRefspecs(RepoTask):
    def flow(self, remoteName: str, refspecs: list[str]):
        assert remoteName
        assert type(remoteName) is str
        assert type(refspecs) is list

        if remoteName == "*":
            remoteNames = list(self.repoModel.remotes)
        else:
            remoteNames = [remoteName]

        self.epilog.effects |= TaskEffects.Refs

        for name in remoteNames:
            yield from self.flowCallGit("push", "--porcelain", "--progress", "--atomic", name, *refspecs)


class PushBranch(RepoTask):
    def broadcastProcesses(self) -> bool:
        return False

    def flow(self, branchName: str = ""):
        if not self.repoModel.remotes:
            text = paragraphs(
                _("To push a local branch to a remote, you must first add a remote to your repo."),
                _("You can do so via <i>“Repo &rarr; Add Remote”</i>."))
            raise AbortTask(text)

        try:
            if not branchName:
                branchName = self.repo.head_branch_shorthand
            branch = self.repo.branches.local[branchName]
        except (GitError, KeyError) as exc:
            raise AbortTask(_("Please switch to a local branch before performing this action.")) from exc

        dialog = PushDialog(self.repoModel, branch, self.parentWidget())
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        tryAgain = True
        while tryAgain:
            tryAgain = yield from self.attempt(dialog)

        dialog.accept()

    def attempt(self, dialog: PushDialog):
        # ---------------
        # Show dialog

        yield from self.flowDialog(dialog, proceedSignal=dialog.startOperationButton.clicked)

        # ---------------
        # Perform the push

        command = dialog.buildCommand()
        remoteName = dialog.currentRemoteName

        dialog.setBusy(True)  # Call setBusy *after* buildCommand

        self.epilog.effects |= TaskEffects.Refs
        if "--set-upstream" in command:
            self.epilog.effects |= TaskEffects.Upstreams

        driver = self.createGitProcess(*command)
        dialog.ui.statusForm.connectProcess(driver)
        yield from self.flowStartProcess(driver, autoFail=False)

        gitFailed = driver.exitCode() != 0

        # ---------------
        # Debrief

        # Output format: "<flag> \t <from(local)>:<to(remote)> \t <summary> (<reason>)"
        # But the first and last lines may contain other junk,
        # so skip lines that don't match the pattern (strict=False).
        table = driver.stdoutTable("(.)\t(.+):(.+)\t(.+)", strict=False)

        # Capture summary for the last pushed branch.
        try:
            summary = table[-1][-1]
        except IndexError:
            summary = ""

        dialog.setBusy(False)
        dialog.saveShadowUpstream()

        if not gitFailed:
            # self.epilog.status = RemoteLink.formatUpdatedTipsMessageFromGitOutput(_("Push complete."))
            self.epilog.status = _("Push complete.") + " " + summary
            return gitFailed

        QApplication.beep()
        QApplication.alert(dialog, 500)

        subtitle = ""
        if "[rejected]" in summary:
            subtitle += _("{0} &mdash; The push was rejected.", btag(summary))
        if "(stale info)" in summary:  # Git doesn't provide a hint about this, so add our own
            subtitle += paragraphs(
                _("Your repository’s knowledge of remote branch {0} is out of date. "
                  "The force-push was rejected to prevent data loss.", hquo(dialog.currentRemoteBranchFullName)),
                _("Please fetch remote {0} before pushing again.", hquo(remoteName)))
        errorText = driver.htmlErrorText(subtitle, reformatHintText=True)
        dialog.ui.statusForm.setBlurb(errorText)
        return gitFailed
