# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

import logging
from contextlib import suppress
from pathlib import Path

from gitfourchette import settings
from gitfourchette.forms.brandeddialog import convertToBrandedDialog
from gitfourchette.forms.checkoutcommitdialog import CheckoutCommitDialog
from gitfourchette.forms.commitdialog import CommitDialog
from gitfourchette.forms.deletetagdialog import DeleteTagDialog
from gitfourchette.forms.identitydialog import IdentityDialog
from gitfourchette.forms.newtagdialog import NewTagDialog
from gitfourchette.forms.signatureform import SignatureOverride
from gitfourchette.gitdriver import argsIf, GitDriver
from gitfourchette.ipc.ipcprotocol import GFIpcProtocol
from gitfourchette.ipc.ipcserver import GFIpcServer
from gitfourchette.localization import *
from gitfourchette.nav import NavLocator
from gitfourchette.porcelain import *
from gitfourchette.qt import *
from gitfourchette.repomodel import GpgStatus
from gitfourchette.tasks.jumptasks import RefreshRepo
from gitfourchette.tasks.repotask import AbortTask, RepoTask, TaskPrereqs, TaskEffects
from gitfourchette.toolbox import *

logger = logging.getLogger(__name__)


def readCommentString(task: RepoTask) -> RepoTask.Flow[str]:
    """
    The prefix git puts on comment lines in the files it writes for us,
    such as MERGE_MSG, as set by core.commentChar/commentString.
    """
    # git turns an empty line into just the prefix
    driver = yield from task.flowCallGit("stripspace", "--comment-lines", stdin="\n")
    return driver.stdoutScrollback().rstrip("\r\n")


def commitsLeftBehind(task: RepoTask, target: str) -> RepoTask.Flow[int]:
    """
    How many commits moving a detached HEAD to `target` would leave that no ref
    reaches, which `git checkout` warns about ("you are leaving N commits behind").
    Unlike git checkout, we don't count a stash as a ref (see commitsOnlyOn).
    """
    if not task.repo.head_is_detached:
        return 0

    # Like git checkout: this worktree's refs, not HEAD or other worktrees' HEADs
    keepers = [target, "--single-worktree", "--exclude=HEAD", "--exclude=refs/stash", "--all"]
    lostIds = yield from listCommits(task, "HEAD", "--not", *keepers)

    head = task.repo.head_commit
    if str(head.id) not in lostIds:
        return 0

    # rev-list may be wrong about HEAD (see listCommits)
    isReached = yield from isReachedBy(task, head, keepers)
    if isReached:
        return 0

    return len(lostIds)


def commitsOnlyOn(task: RepoTask, refNames: list[str]) -> RepoTask.Flow[int]:
    """
    How many commits only these refs reach. Deleting the refs would leave those
    commits unreachable from any other ref or worktree HEAD.

    Stashes don't count: they're temporary, and only the latest one is a ref,
    so older stashes wouldn't keep anything reachable anyway.
    """
    # Ref names can't contain glob characters, so each --exclude matches one ref
    keepers = [f"--exclude={refName}" for refName in refNames] + ["--exclude=refs/stash", "--all"]
    lostIds = yield from listCommits(task, *refNames, "--not", *keepers)

    for refName in refNames:
        tip = task.repo.references[refName].peel(Commit)
        if str(tip.id) not in lostIds:
            continue

        # rev-list may be wrong about this tip (see listCommits)
        isReached = yield from isReachedBy(task, tip, keepers)
        if not isReached:
            return len(lostIds)

    return 0


def listCommits(task: RepoTask, *revisions: str) -> RepoTask.Flow[set[str]]:
    """
    The IDs of the commits that `git rev-list` lists for these revisions.

    rev-list never leaves out a commit that it should list, but it may list
    too many. It walks commits from newest to oldest by commit date, and stops
    a few steps after it runs out of commits to list. If a commit is older
    than its parent, for example after `git rebase --committer-date-is-author-date`,
    rev-list may stop before it reaches an excluded ref, and then list commits
    that this ref reaches. Before warning about a listed commit, check it with
    isReachedBy.
    """
    # With a commit-graph, --topo-order walks by generation number instead of
    # commit date, so the list is right.
    # shortcut: without a commit-graph, the list can still be too long when
    # commits are really lost; fine as long as we don't warn when none are.
    # The final `--` keeps rev-list from interpreting ref names as worktree paths.
    driver = yield from task.flowCallGit("rev-list", "--topo-order", *revisions, "--")
    return set(driver.stdoutScrollback().split())


def isReachedBy(task: RepoTask, commit: Commit, revisions: list[str]) -> RepoTask.Flow[bool]:
    """
    Whether these revisions reach a commit, whatever the commit dates.

    Ask rev-list for the commits that the revisions reach, minus those that
    the commit's parents reach. The commit is in that list if and only if the
    revisions reach it: the parents never reach a commit on the way from a
    revision down to it, so rev-list can't stop walking before it gets there.
    """
    commitId = str(commit.id)

    # Without --ancestry-path, the list may hold most of the history, e.g. if
    # the commit is on a separate history like gh-pages. It only keeps commits
    # that descend from the commit's parents, so it needs a parent.
    driver = yield from task.flowCallGit(
        "rev-list", *argsIf(bool(commit.parent_ids), "--ancestry-path"),
        *revisions, "--not", f"{commitId}^@", "--")

    return commitId in driver.stdoutScrollback().split()


def loadDraftFromMergeMsg(task: RepoTask, conflicts: bool) -> RepoTask.Flow[None]:
    """
    Prefill the commit dialog with the message that git prepared in
    MERGE_MSG (merge, cherry-pick, revert), minus the hints git appends
    when there are conflicts.
    """
    if conflicts:
        prefix = yield from readCommentString(task)
        draft = task.repo.message_without_conflict_comments(prefix)
    else:
        draft = task.repo.message.strip()
    task.repoModel.prefs.draftCommitMessage = draft
    task.repoModel.prefs.setDirty()


class NewCommit(RepoTask):
    def prereqs(self):
        return TaskPrereqs.NoConflicts

    def flow(self):
        from gitfourchette.tasks import Jump

        uiPrefs = self.repoModel.prefs

        # Jump to workdir
        yield from self.flowSubtask(Jump, NavLocator.inWorkdir())

        emptyCommit = not self.repo.any_staged_changes
        if emptyCommit:
            text = [_("No files are staged for commit."), _("Do you want to create an empty commit anyway?")]

            if self.repoModel.numUncommittedChanges != 0:
                text.append("<small>" + _n(
                    "Note: Your working directory contains {n} unstaged file. "
                    "If you want to commit it, you should <b>stage</b> it first.",
                    "Note: Your working directory contains {n} unstaged files. "
                    "If you want to commit them, you should <b>stage</b> them first.",
                    self.repoModel.numUncommittedChanges) + "</small>")

            yield from self.flowConfirm(
                title=_("Create empty commit"),
                verb=_("Empty commit"),
                text=paragraphs(*text))

        yield from self.flowSubtask(SetUpGitIdentity, self.name())

        repositoryState = self.repo.state()
        fallbackSignature = self.repo.default_signature
        initialMessage = uiPrefs.draftCommitMessage
        gpgFlag, gpgKey = NewCommit.getGpgConfig(self.repo)

        cd = CommitDialog(
            initialText=initialMessage,
            authorSignature=fallbackSignature,
            committerSignature=fallbackSignature,
            amendingCommitHash="",
            detachedHead=self.repo.head_is_detached,
            repositoryState=repositoryState,
            emptyCommit=emptyCommit,
            gpgFlag=gpgFlag,
            gpgKey=gpgKey,
            hooks=self.preCommitHookNames(self.repo),
            recentMessages=self.repo.recent_commit_messages(settings.prefs.maxRecentCommitMessages),
            parent=self.parentWidget())

        if uiPrefs.draftCommitSignatureOverride == SignatureOverride.Nothing:
            cd.ui.revealSignature.setChecked(False)
        else:
            assert uiPrefs.draftCommitSignature is not None, "overridden Signature can't be None"
            cd.ui.revealSignature.setChecked(True)
            cd.ui.signature.setSignature(uiPrefs.draftCommitSignature)
            cd.ui.signature.ui.replaceComboBox.setCurrentIndex(int(uiPrefs.draftCommitSignatureOverride) - 1)

        cd.setWindowModality(Qt.WindowModality.WindowModal)

        # Reenter task even if dialog rejected, because we want to save the commit message as a draft
        yield from self.flowDialog(cd, abortTaskIfRejected=False)

        message = cd.getFullMessage()
        author = cd.getOverriddenAuthorSignature()
        committer = cd.getOverriddenCommitterSignature()
        overriddenSignatureKind = cd.getOverriddenSignatureKind()
        signatureIsOverridden = overriddenSignatureKind != SignatureOverride.Nothing
        explicitGpgSign = cd.ui.gpg.explicitSign()
        explicitNoGpgSign = cd.ui.gpg.explicitNoSign()
        explicitNoVerify = cd.ui.hookButton.explicitNoVerify()
        signoff = cd.ui.signoffButton.explicitSign()

        # Save commit message/signature as draft now,
        # so we don't lose it if the commit operation fails or is rejected.
        if message != initialMessage or signatureIsOverridden:
            uiPrefs.draftCommitMessage = message
            uiPrefs.draftCommitSignature = cd.ui.signature.getSignature() if signatureIsOverridden else None
            uiPrefs.draftCommitSignatureOverride = overriddenSignatureKind
            uiPrefs.setDirty()

        cd.deleteLater()

        if cd.result() == QDialog.DialogCode.Rejected:
            raise AbortTask()

        self.epilog.effects |= TaskEffects.Workdir | TaskEffects.Refs | TaskEffects.Head
        args, env = NewCommit.prepareGitCommand(
            message, author, committer,
            repositoryState=repositoryState,
            explicitGpgSign=explicitGpgSign,
            explicitNoGpgSign=explicitNoGpgSign,
            explicitNoVerify=explicitNoVerify,
            signoff=signoff)
        driver = yield from self.flowCallGit(*args, env=env)

        branchName, newHash = driver.readPostCommitInfo()
        newOid = Oid(hex=newHash)

        # Trust this commit if we've just signed it
        if explicitGpgSign:
            self.repoModel.cacheGpgStatus(newOid, GpgStatus.GoodTrusted, gpgKey)

        uiPrefs.clearDraftCommit()

        self.epilog.status = _("Commit {0} created on {1}.", tquo(shortHash(newHash)), branchName)

    @staticmethod
    def getGpgConfig(repo: Repo) -> tuple[bool, str]:
        gpgFlag, gpgKey = False, ""
        with suppress(KeyError):
            gpgFlag = repo.config.get_bool("commit.gpgSign")
        with suppress(KeyError):
            gpgKey = repo.config["user.signingKey"]
        return gpgFlag, gpgKey

    @staticmethod
    def preCommitHookNames(repo: Repo) -> list[str]:
        return [hook for hook in ("pre-commit", "commit-msg")
                if Path(repo.in_gitdir("hooks/" + hook)).exists()]

    @staticmethod
    def prepareGitCommand(
            message: str,
            author: Signature | None,
            committer: Signature | None,
            repositoryState: RepositoryState,
            amend=False,
            explicitGpgSign=False,
            explicitNoGpgSign=False,
            explicitNoVerify=False,
            signoff=False,
    ):
        def signatureEnvironmentVariables(sig: Signature, infix: str) -> dict[str, str]:
            return {
                f"GIT_{infix}_NAME": sig.name,
                f"GIT_{infix}_EMAIL": sig.email,
                f"GIT_{infix}_DATE": f"{sig.time}{formatTimeOffset(sig.offset)}",
            }

        # Git keeps the original author when amending or concluding a cherrypick
        # unless we pass --reset-author. A cherrypick without an author override
        # is concluded with the user as the author, as CommitDialog shows.
        resetAuthor = repositoryState == RepositoryState.CHERRYPICK or (amend and author is not None)

        args = [
            "-c", "core.abbrev=no",
            "commit",
            *argsIf(explicitGpgSign, "--gpg-sign"),
            *argsIf(explicitNoGpgSign, "--no-gpg-sign"),
            *argsIf(explicitNoVerify, "--no-verify"),
            *argsIf(signoff, "--signoff"),
            *argsIf(amend, "--amend"),
            *argsIf(resetAuthor, "--reset-author"),
            "--allow-empty",
            "--no-edit",
            f"--message={message}"
        ]

        env: dict[str, str] = {}

        if author is not None:
            env |= signatureEnvironmentVariables(author, "AUTHOR")

        if committer is not None:
            env |= signatureEnvironmentVariables(committer, "COMMITTER")

        return args, env


class AmendCommit(RepoTask):
    def prereqs(self):
        return TaskPrereqs.NoUnborn | TaskPrereqs.NoConflicts | TaskPrereqs.NoCherrypick

    def getDraftMessage(self):
        return self.repoModel.prefs.draftAmendMessage

    def setDraftMessage(self, newMessage):
        self.repoModel.prefs.draftAmendMessage = newMessage
        self.repoModel.prefs.setDirty()

    def flow(self):
        from gitfourchette.tasks import Jump

        # Jump to workdir
        yield from self.flowSubtask(Jump, NavLocator.inWorkdir())

        yield from self.flowSubtask(SetUpGitIdentity, self.name())

        repositoryState = self.repo.state()
        headCommit = self.repo.head_commit
        fallbackSignature = self.repo.default_signature
        gpgFlag, gpgKey = NewCommit.getGpgConfig(self.repo)
        emptyCommit = not self.repo.any_staged_changes

        # TODO: Retrieve draft message
        cd = CommitDialog(
            initialText=headCommit.message,
            authorSignature=headCommit.author,
            committerSignature=fallbackSignature,
            amendingCommitHash=shortHash(headCommit.id),
            detachedHead=self.repo.head_is_detached,
            repositoryState=self.repo.state(),
            emptyCommit=emptyCommit,
            gpgFlag=gpgFlag,
            gpgKey=gpgKey,
            hooks=NewCommit.preCommitHookNames(self.repo),
            recentMessages=[],
            parent=self.parentWidget())

        cd.setWindowModality(Qt.WindowModality.WindowModal)

        # Reenter task even if dialog rejected, because we want to save the commit message as a draft
        yield from self.flowDialog(cd, abortTaskIfRejected=False)
        cd.deleteLater()

        message = cd.getFullMessage()

        # Save amend message as draft now, so we don't lose it if the commit operation fails or is rejected.
        self.setDraftMessage(message)

        if cd.result() == QDialog.DialogCode.Rejected:
            raise AbortTask()

        author = cd.getOverriddenAuthorSignature()
        committer = cd.getOverriddenCommitterSignature()
        explicitGpgSign = cd.ui.gpg.explicitSign()
        explicitNoGpgSign = cd.ui.gpg.explicitNoSign()
        explicitNoVerify = cd.ui.hookButton.explicitNoVerify()
        signoff = cd.ui.signoffButton.explicitSign()

        self.epilog.effects |= TaskEffects.Workdir | TaskEffects.Refs | TaskEffects.Head
        args, env = NewCommit.prepareGitCommand(
            message, author, committer,
            repositoryState=repositoryState,
            amend=True,
            explicitGpgSign=explicitGpgSign,
            explicitNoGpgSign=explicitNoGpgSign,
            explicitNoVerify=explicitNoVerify,
            signoff=signoff)
        driver = yield from self.flowCallGit(*args, env=env)

        _branchName, newHash = driver.readPostCommitInfo()
        newOid = Oid(hex=newHash)

        # Trust this commit if we've just signed it
        if explicitGpgSign:
            self.repoModel.cacheGpgStatus(newOid, GpgStatus.GoodTrusted, gpgKey)

        self.repoModel.prefs.clearDraftAmend()

        self.epilog.status = _("Commit {0} amended. New hash: {1}.",
                               tquo(shortHash(headCommit.id)),
                               tquo(shortHash(newHash)))


class SetUpGitIdentity(RepoTask):
    def flow(self, okButtonText="", firstRun=True):
        if firstRun:
            # Getting the default signature will fail if the user's identity is missing or incorrectly set
            try:
                _dummy = self.repo.default_signature
                return
            except (KeyError, ValueError):
                pass

        localName, localEmail, initialName, initialEmail = yield from self.getLocalAndGlobalIdentities(self)
        hasLocalIdentity = bool(localName or localEmail)
        configPath = yield from self._getConfigPath()

        dlg = IdentityDialog(firstRun, initialName, initialEmail, configPath, hasLocalIdentity, self.parentWidget())

        if okButtonText:
            proceed = _("Proceed to {0}", englishTitleCase(okButtonText))
            dlg.ui.buttonBox.button(QDialogButtonBox.StandardButton.Ok).setText(proceed)

        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        yield from self.flowDialog(dlg)

        name, email = dlg.identity()
        dlg.deleteLater()

        yield from self.flowSetGitConfig("user.name", name, "--global")
        yield from self.flowSetGitConfig("user.email", email, "--global")

        # An existing repo will automatically pick up the new GLOBAL config file,
        # but apparently not the XDG config file... So add it to be sure.
        with suppress(ValueError):
            self.repo.config.add_file(configPath, GitConfigLevel.XDG, force=False)

    def _getConfigPath(self):
        editPath = ""

        def onClientConnected(handshake: GFIpcProtocol.Handshake, socket: QLocalSocket):
            nonlocal editPath
            editPath = handshake.args[0]
            GFIpcProtocol.respondAndBail(socket)

        ipc = GFIpcServer(self, singleShot=True, startNow=True)
        ipc.clientConnected.connect(onClientConnected)
        yield from self.flowCallGit("config", "edit", "--global", env={"GIT_EDITOR": ipc.clientCommand()})

        return editPath

    @classmethod
    def getLocalAndGlobalIdentities(cls, task: RepoTask) -> RepoTask.Flow[tuple[str, str, str, str]]:
        localName, localEmail = yield from cls._getIdentity(task, "--local")  # TODO: --worktree?
        globalName, globalEmail = yield from cls._getIdentity(task, "--global", "--system")
        return localName, localEmail, globalName, globalEmail

    @classmethod
    def _getIdentity(cls, task: RepoTask, *levels: str) -> RepoTask.Flow[tuple[str, str]]:
        values = {
            "user.name": "",
            "user.email": "",
        }

        for key in values:
            for level in levels:
                driver = yield from task.flowCallGit("config", "get", level, key, autoFail=False)
                exitCode = driver.exitCode()
                if exitCode == 0:
                    values[key] = driver.stdoutScrollback().strip()
                    break
                if exitCode != 1:
                    raise AbortTask.fromGitError(driver)

        return values["user.name"], values["user.email"]



class CheckoutCommit(RepoTask):
    def prereqs(self) -> TaskPrereqs:
        return TaskPrereqs.NoConflicts

    def flow(self, oid: Oid):
        from gitfourchette.tasks.branchtasks import SwitchBranch, NewBranchFromCommit, ResetHead, MergeBranch

        refs = self.repo.listall_refs_pointing_at(oid)
        refs = [r for r in refs if r.startswith((RefPrefix.HEADS, RefPrefix.REMOTES))]

        commitMessage = self.repo.get_commit_message(oid)
        commitMessage, _junk = messageSummary(commitMessage)
        anySubmodules = bool(self.repo.listall_submodules_fast())

        dlg = CheckoutCommitDialog(
            oid=oid,
            refs=refs,
            currentBranch=self.repo.head_branch_shorthand,
            anySubmodules=anySubmodules,
            parent=self.parentWidget())

        convertToBrandedDialog(dlg, subtitleText=tquo(commitMessage))
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        yield from self.flowDialog(dlg)

        # Make sure to copy user input from dialog UI *before* starting worker thread
        dlg.deleteLater()

        wantSubmodules = anySubmodules and dlg.ui.recurseSubmodulesCheckBox.isChecked()

        self.epilog.effects |= TaskEffects.Refs | TaskEffects.Head

        if dlg.ui.detachHeadRadioButton.isChecked():
            numLost = yield from commitsLeftBehind(self, GitDriver.commitArg(oid))
            if numLost:
                commit, head = tquo(shortHash(oid)), tquo(shortHash(self.repoModel.headCommitId))
                if numLost == 1:
                    text = _("If you check out {0}, you might lose track of the <b>detached HEAD {1}</b> "
                             "because it isn’t reachable from any other branch.", commit, head)
                else:
                    text = _n("If you check out {0}, you might lose track of the <b>detached HEAD {1} and {n} more commit</b> "
                              "that aren’t reachable from any other branch.",
                              "If you check out {0}, you might lose track of the <b>detached HEAD {1} and {n} more commits</b> "
                              "that aren’t reachable from any other branch.",
                              numLost - 1, commit, head)
                yesText = _("Check Out {0}", commit)
                noText = _("Don’t Check Out")
                yield from self.flowConfirm(text=text, icon='warning', verb=yesText, cancelText=noText)

            yield from self.flowCallGit(
                "checkout",
                "--progress",
                "--detach",
                *argsIf(wantSubmodules, "--recurse-submodules"),
                GitDriver.commitArg(oid))

            self.epilog.status = _("Entered detached HEAD on {0}.", lquo(shortHash(oid)))

            # Force sidebar to select detached HEAD
            self.epilog.jumpTo = NavLocator.inRef("HEAD")

        elif dlg.ui.switchRadioButton.isChecked():
            refName = dlg.ui.switchComboBox.currentData()
            yield from self.flowSubtask(SwitchBranch, refName, askForConfirmation=False, recurseSubmodules=wantSubmodules)

        elif dlg.ui.createBranchRadioButton.isChecked():
            yield from self.flowSubtask(NewBranchFromCommit, oid)

        elif dlg.ui.resetHeadRadioButton.isChecked():
            yield from self.flowSubtask(ResetHead, oid)

        elif dlg.ui.mergeRadioButton.isChecked():
            yield from self.flowSubtask(MergeBranch, refs[0])

        else:
            raise NotImplementedError("Unsupported CheckoutCommitDialog outcome")


class NewTag(RepoTask):
    def prereqs(self):
        return TaskPrereqs.NoUnborn

    def flow(self, oid: Oid = NULL_OID, annotation: str | None = None):
        if annotation is not None:
            yield from self.flowSubtask(SetUpGitIdentity, self.name())

        repo = self.repo
        if oid is None or oid == NULL_OID:
            oid = repo.head_commit_id

        reservedNames = repo.listall_tags()
        commitMessage = repo.get_commit_message(oid)
        commitMessage, _dummy = messageSummary(commitMessage)

        dlg = NewTagDialog(shortHash(oid), commitMessage, reservedNames,
                           remotes=self.repoModel.remotes,
                           parent=self.parentWidget())

        yield from self.flowDialog(dlg)

        tagName = dlg.ui.nameEdit.text()
        pushIt = dlg.ui.pushCheckBox.isChecked()
        pushTo = dlg.ui.remoteComboBox.currentData()
        forceCreate = dlg.ui.forceCheckBox.isEnabled() and dlg.ui.forceCheckBox.isChecked()
        dlg.deleteLater()

        self.epilog.effects |= TaskEffects.Refs

        refName = RefPrefix.TAGS + tagName

        if annotation is not None:
            # Annotated tag
            raise NotImplementedError("annotated tags not supported yet")  # git tag -mMSG NAME OID
        else:
            # Lightweight tag
            yield from self.flowCallGit(
                "tag",
                *argsIf(forceCreate, "--force"),
                "--",
                tagName,
                GitDriver.commitArg(oid))

        self.epilog.status = _("Tag {0} created on commit {1}.", tquo(tagName), tquo(shortHash(oid)))

        if pushIt:
            from gitfourchette.tasks import PushRefspecs
            yield from self.flowEnterUiThread()
            yield from self.flowSubtask(PushRefspecs, pushTo, [refName])


class DeleteTag(RepoTask):
    def flow(self, refName: str):
        prefix, tagName = RefPrefix.split(refName)
        assert prefix == RefPrefix.TAGS

        tagTarget = self.repo.commit_id_from_refname(refName)
        commitMessage = self.repo.get_commit_message(tagTarget)
        commitMessage, _dummy = messageSummary(commitMessage)

        dlg = DeleteTagDialog(
            tagName,
            shortHash(tagTarget),
            commitMessage,
            self.repoModel.remotes,
            parent=self.parentWidget())

        yield from self.flowDialog(dlg)

        pushIt = dlg.ui.pushCheckBox.isChecked()
        pushTo = dlg.ui.remoteComboBox.currentData()
        dlg.deleteLater()

        self.epilog.effects |= TaskEffects.Refs

        # Stay on this commit after the operation
        if tagTarget:
            self.epilog.jumpTo = NavLocator.inCommit(tagTarget)

        yield from self.flowCallGit("tag", "--delete", "--", tagName)

        if pushIt:
            refspec = f":{refName}"
            from gitfourchette.tasks import PushRefspecs
            yield from self.flowSubtask(PushRefspecs, pushTo, [refspec])


class RevertCommit(RepoTask):
    def prereqs(self) -> TaskPrereqs:
        return TaskPrereqs.NoConflicts | TaskPrereqs.NoStagedChanges

    def flow(self, oid: Oid):
        text = paragraphs(
            _("Do you want to revert commit {0}?", btag(shortHash(oid))),
            _("You will have an opportunity to review the affected files in your working directory."))
        yield from self.flowConfirm(text=text)

        repo = self.repo

        self.epilog.effects |= TaskEffects.Workdir

        driver = yield from self.flowCallGit("revert", "--no-commit", "--no-edit", GitDriver.commitArg(oid), autoFail=False)

        # 0: Successful (or dud)
        # 1: Conflicts
        # 128: Local changes would be overwritten, etc.
        exitCode = driver.exitCode()
        if exitCode not in [0, 1]:
            raise AbortTask.fromGitError(driver)

        # Refresh libgit2 index for conflict analysis
        yield from self.flowEnterWorkerThread()
        self.repo.refresh_index()

        anyConflicts = exitCode != 0
        dud = not anyConflicts and not repo.any_staged_changes

        # If reverting didn't do anything, don't let the REVERT state linger.
        # (Otherwise, the state will be cleared when we commit)
        if dud:
            repo.state_cleanup()

        # Back to UI thread
        yield from self.flowEnterUiThread()

        if dud:
            info = _("There’s nothing to revert from {0} "
                     "that the current branch hasn’t already undone.", bquo(shortHash(oid)))
            raise AbortTask(info, "information")

        yield from loadDraftFromMergeMsg(self, anyConflicts)

        self.epilog.jumpTo = NavLocator.inWorkdir()

        if not anyConflicts:
            yield from self.flowSubtask(RefreshRepo, TaskEffects.Workdir, NavLocator.inStaged(""))
            text = _("Reverting {0} was successful. Do you want to commit the result now?", bquo(shortHash(oid)))
            yield from self.flowConfirm(text=text, verb=_p("verb", "Commit"), cancelText=_("Review changes"))
            yield from self.flowSubtask(NewCommit)


class CherrypickCommit(RepoTask):
    def prereqs(self):
        # Prevent cherry-picking with staged changes, like vanilla git (despite libgit2 allowing it)
        return TaskPrereqs.NoConflicts | TaskPrereqs.NoStagedChanges

    def flow(self, oid: Oid):
        question = _("Do you want to apply the changes from commit {0} "
                     "to your working directory?", bquo(shortHash(oid)))
        yield from self.flowConfirm(_("Cherry-pick"), question)

        commit = self.repo.peel_commit(oid)

        self.epilog.effects |= TaskEffects.Workdir
        driver = yield from self.flowCallGit("cherry-pick", "--no-commit", GitDriver.commitArg(oid), autoFail=False)

        exitCode = driver.exitCode()
        if exitCode not in [0, 1]:
            # Surface Git's own error message instead of an opaque exception
            # (e.g. exit code 128 when local changes would be overwritten).
            raise AbortTask.fromGitError(driver)

        yield from self.flowEnterWorkerThread()

        # We're not going to create a commit right away so the user has a chance
        # to review the changes in the UI. So, force the cherry-picking state.
        # (Note: CHERRY_PICK_HEAD is private to the worktree, hence common=False)
        cherryPickHead = Path(self.repo.in_gitdir("CHERRY_PICK_HEAD", common=False))
        cherryPickHead.write_text(str(oid) + "\n")

        # Refresh libgit2 index for conflict analysis
        self.repo.refresh_index()

        anyConflicts = exitCode != 0
        dud = not anyConflicts and not self.repo.any_staged_changes

        assert self.repo.state() == RepositoryState.CHERRYPICK

        # If cherrypicking didn't do anything, don't let the CHERRYPICK state linger.
        # (Otherwise, the state will be cleared when we commit)
        if dud:
            self.repo.state_cleanup()

        # Back to UI thread
        yield from self.flowEnterUiThread()

        if dud:
            info = _("There’s nothing to cherry-pick from {0} "
                     "that the current branch doesn’t already have.", bquo(shortHash(oid)))
            raise AbortTask(info, "information")

        yield from loadDraftFromMergeMsg(self, anyConflicts)
        self.repoModel.prefs.draftCommitSignature = commit.author
        self.repoModel.prefs.draftCommitSignatureOverride = SignatureOverride.Author
        self.repoModel.prefs.setDirty()

        self.epilog.jumpTo = NavLocator.inWorkdir()
