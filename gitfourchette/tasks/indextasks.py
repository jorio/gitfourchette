# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

import difflib
import logging
import os
import shutil
import stat
from pathlib import Path
from collections.abc import Callable
import uuid

from gitfourchette import trtables
from gitfourchette import settings
from gitfourchette.codeview.codewindow import CodeWindow
from gitfourchette.exttools.mergedriver import MergeDriver
from gitfourchette.exttools.toolprocess import ToolProcess
from gitfourchette.gitdriver import *
from gitfourchette.localization import *
from gitfourchette.nav import NavLocator
from gitfourchette.porcelain import *
from gitfourchette.porcelain import Repo
from gitfourchette.qt import *
from gitfourchette.tasks.repotask import AbortTask, RepoTask, TaskEffects, pathspecsFitCommandLine
from gitfourchette.toolbox import *
from gitfourchette.trash import Trash

logger = logging.getLogger(__name__)


def _removeReadOnly(func, path, exc):
    # Windows can't delete read-only files, such as the .pack/.idx files of a nested repo.
    # Anywhere else, for other errors or operations, or for a link (chmod would change its target),
    # keep the original error.
    if (not WINDOWS
            or not isinstance(exc, PermissionError)
            or func not in (os.unlink, os.rmdir)
            or os.path.islink(path)
            or os.path.isjunction(path)):
        raise exc
    else:  # pragma: no cover - Windows only
        os.chmod(path, stat.S_IWRITE)
        func(path)


def deleteUntrackedFiles(repo: Repo, paths: list[str]):
    # Instead of 'git clean', which can't read a long path list from stdin
    for path in paths:
        fullPath = repo.in_workdir(path)
        try:
            os.unlink(fullPath)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _removeReadOnly(os.unlink, fullPath, exc)


class _BaseStagingTask(RepoTask):
    def canKill(self, task: RepoTask):
        # Jump/Refresh tasks shouldn't prevent a staging task from starting
        # when the user holds down RETURN/DELETE in a FileListView
        # to stage/unstage a series of files.
        from gitfourchette import tasks
        return isinstance(task, tasks.Jump | tasks.RefreshRepo)

    def denyConflicts(self, deltas: list[GitDelta], purpose: PatchPurpose):
        # Filter on conflicts
        conflictPaths = [d.new.path for d in deltas if d.conflict is not None]

        # Bail if no conflicts
        if not conflictPaths:
            return

        numPatches = len(deltas)
        numConflicts = len(conflictPaths)

        if numPatches == numConflicts:
            intro = _n("You have selected an unresolved merge conflict.",
                       "You have selected {n} unresolved merge conflicts.", numConflicts)
        else:
            intro = _n("There is an unresolved merge conflict among your selection.",
                       "There are {n} unresolved merge conflicts among your selection.", numConflicts)

        if purpose == PatchPurpose.Stage:
            please = _np("please fix (the merge conflicts)", "Please fix it before staging:", "Please fix them before staging:", numConflicts)
        else:
            please = _np("please fix (the merge conflicts)", "Please fix it before discarding:", "Please fix them before discarding:", numConflicts)

        message = paragraphs(intro, please)
        message += toTightUL(conflictPaths)
        raise AbortTask(message)


class StageFiles(_BaseStagingTask):
    def flow(self, deltas: list[GitDelta]):
        if not deltas:  # Nothing to stage (may happen if user keeps pressing Enter in file list view)
            QApplication.beep()
            raise AbortTask()

        self.denyConflicts(deltas, PatchPurpose.Stage)

        paths = [d.new.path for d in deltas]

        self.epilog.effects |= TaskEffects.Workdir
        yield from self.flowCallGit("add", pathspecs=paths)

        yield from self.debriefPostStage(deltas)

        self.epilog.status = _n("File staged.", "{n} files staged.", len(deltas))

    def debriefPostStage(self, deltas: list[GitDelta]):
        debrief = {}

        for delta in deltas:
            # Staging a nested repository that isn't registered as a submodule
            if delta.new.mode == FileMode.TREE:
                m = _("You’ve added a nested Git repository. "
                      "It is STRONGLY RECOMMENDED to absorb it as a submodule before committing.")

            # Staging a submodule or nested repository with uncommitted changes within
            elif delta.new.mode == FileMode.COMMIT and delta.submoduleWorkdirDirty:
                if any(delta.submoduleNames(self.repo)):
                    m = _("Uncommitted changes in the submodule can’t be staged from the superproject.")
                else:
                    m = _("Uncommitted changes in the nested repository can’t be staged from the parent repository.")

            # Staging a submodule deletion, and .gitmodules still registers the submodule
            elif (delta.status == GitStatus.Deleted
                  and delta.old.mode == FileMode.COMMIT
                  and delta.submoduleNames(self.repo)[1]):
                m = _("Don’t forget to remove the submodule from {0} to complete its deletion.", tquo(DOT_GITMODULES))

            # Otherwise, no special message
            else:
                continue

            debrief[delta.new.path] = m

        if not debrief:
            return

        # For better perceived responsivity, show message box asynchronously
        # so that RefreshRepo occurs in the background after the task completes
        yield from self.flowEnterUiThread()
        qmb = asyncMessageBox(
            self.parentWidget(),
            'information',
            self.name(),
            _n("An item requires your attention after staging:", "{n} items require your attention after staging:", len(debrief)))
        addULToMessageBox(qmb, [f"{btag(path)}: {issue}" for path, issue in debrief.items()])
        qmb.show()


class DiscardFiles(_BaseStagingTask):
    @staticmethod
    def submodulePathsAfterDiscard(repo: Repo, deltas: list[GitDelta]) -> set[str]:
        """
        Paths that `git submodule update` will find in .gitmodules once these deltas are
        discarded. Discarding can only reset these gitlinks. Discarding .gitmodules
        restores the index's copy, or deletes it if it's untracked.
        """
        discardingGitmodules = any(d.new.path == DOT_GITMODULES for d in deltas)
        return set(repo.listall_submodules_dict_for_git(skip_workdir=discardingGitmodules).values())

    def flow(self, deltas: list[GitDelta]):
        assert all(d.source == GitDeltaSource.Dirty for d in deltas)

        textPara = []
        really = ""
        verb = _("Discard changes")

        if not deltas:  # Nothing to discard (may happen if user keeps pressing Delete in file list view)
            QApplication.beep()
            raise AbortTask()

        self.denyConflicts(deltas, PatchPurpose.Discard)

        # Refuse gitlinks that can't be reset before touching anything. A deleted
        # gitlink is restored like a file, so only refuse those that still exist.
        registeredPaths = self.submodulePathsAfterDiscard(self.repo, deltas)
        unresettable = [d for d in deltas if d.new.mode == FileMode.COMMIT and d.new.path not in registeredPaths]
        # Name them as the rest of the UI does (GitDelta.submoduleNames)
        nestedRepos = [d.new.path for d in unresettable if not any(d.submoduleNames(self.repo))]
        submodules = [d.new.path for d in unresettable if any(d.submoduleNames(self.repo))]
        if len(nestedRepos) == 1:
            raise AbortTask(_(
                "Can’t discard changes in nested repository {0} because it isn’t a submodule. "
                "Open it to discard the changes there, or absorb it as a submodule first.",
                bquo(nestedRepos[0])))
        elif nestedRepos:
            raise AbortTask(_n(
                "Can’t discard changes in {n} nested repository because it isn’t a submodule. "
                "Open it to discard the changes there, or absorb it as a submodule first.",
                "Can’t discard changes in {n} nested repositories because they aren’t submodules. "
                "Open them to discard the changes there, or absorb them as submodules first.",
                len(nestedRepos)))
        elif len(submodules) == 1:
            raise AbortTask(_(
                "Can’t discard changes in submodule {0} because {1} won’t register it after discarding. "
                "Make sure {1} registers it, then try again.",
                bquo(submodules[0]), tquo(DOT_GITMODULES)))
        elif submodules:
            raise AbortTask(_n(
                "Can’t discard changes in {n} submodule because {gm} won’t register it after discarding. "
                "Make sure {gm} registers it, then try again.",
                "Can’t discard changes in {n} submodules because {gm} won’t register them after discarding. "
                "Make sure {gm} registers them, then try again.",
                len(submodules), gm=tquo(DOT_GITMODULES)))

        submoPaths = [d.new.path for d in deltas if d.involvesGitlink and d.new.path in registeredPaths]
        numSubmos = len(submoPaths)

        # Untracked trees are nested repositories: deleting them also deletes their history
        untrackedTrees = [d.new.path for d in deltas if d.status == GitStatus.Untracked and d.new.mode == FileMode.TREE]
        numNestedRepos = len(untrackedTrees)

        # 'git submodule update' can't read pathspecs from stdin
        if not pathspecsFitCommandLine(GitDriver.literalPathspecs(submoPaths)):
            raise AbortTask(_("Please select fewer submodules."))

        if len(deltas) == 1:
            delta = deltas[0]
            bpath = bquo(delta.new.path)
            if untrackedTrees:
                really = _("Really delete nested repository {0}?", bpath)
                verb = _("Delete")
            elif delta.status == GitStatus.Untracked:
                really = _("Really delete {0}?", bpath)
                really += " " + _("Git isn’t tracking this file, so you may not be able to recover it from older commits.")
                verb = _("Delete")
            elif delta.new.mode == FileMode.COMMIT:  # modeWorktree
                really = _("Really discard changes in submodule {0}?", bpath)
            else:
                really = _("Really discard changes to {0}?", bpath)
        else:
            numFiles = len(deltas) - numSubmos - numNestedRepos
            if numSubmos and numFiles:
                really = _("Really discard changes to {nf} files and in {ns} submodules?", nf=numFiles, ns=numSubmos)
            elif numSubmos:
                really = _n("Really discard changes in {n} submodule?", "Really discard changes in {n} submodules?", numSubmos)
            elif numFiles:
                really = _n("Really discard changes to {n} file?", "Really discard changes to {n} files?", numFiles)
            else:
                really = _n("Really delete {n} nested repository?", "Really delete {n} nested repositories?", numNestedRepos)
                verb = _("Delete")

        textPara.append(really)
        if numSubmos:
            submoPostamble = _n(
                "Any uncommitted changes in the submodule will be <b>cleared</b> and the submodule’s HEAD will be reset.",
                "Any uncommitted changes in {n} submodules will be <b>cleared</b> and the submodules’ HEAD will be reset.",
                numSubmos)
            textPara.append(submoPostamble)
        if numNestedRepos == len(deltas):
            textPara.append(_n(
                "Its history, including any unpushed commits, will be deleted too.",
                "Their history, including any unpushed commits, will be deleted too.",
                numNestedRepos))
        elif numNestedRepos:
            textPara.append(_n(
                "{n} nested repository will be deleted, with its history, including any unpushed commits.",
                "{n} nested repositories will be deleted, with their history, including any unpushed commits.",
                numNestedRepos))

        textPara.append(_("This cannot be undone!"))

        yield from self.flowConfirm(text=paragraphs(*textPara), verb=verb, buttonIcon="git-discard")

        self.epilog.effects |= TaskEffects.Workdir
        if numSubmos:
            self.epilog.effects |= TaskEffects.Refs  # We don't have TaskEffects.Submodules so .Refs is the next best thing

        # Back up discarded patches
        if Trash.enabled():
            for delta in deltas:
                try:
                    yield from self._backupDelta(delta)
                except Trash.BackupSkipped as ex:
                    logger.warning(f"Backup skipped: {ex}")

        tracked = [d.new.path for d in deltas if d.status != GitStatus.Untracked]
        untrackedFiles = [d.new.path for d in deltas if d.status == GitStatus.Untracked and d.new.mode != FileMode.TREE]

        # Discard untracked trees. They have already been backed up above,
        # but restore_files_from_index isn't capable of removing trees.
        for untrackedTree in untrackedTrees:
            untrackedTreePath = self.repo.in_workdir(untrackedTree)
            assert os.path.isdir(untrackedTreePath)
            shutil.rmtree(untrackedTreePath, onexc=_removeReadOnly)

        deleteUntrackedFiles(self.repo, untrackedFiles)
        if tracked:
            yield from self.flowCallGit("checkout", pathspecs=tracked)

        if submoPaths:
            # Update first: if git can't (e.g. no url), it stops before we clean anything
            yield from self.flowCallGit("submodule", "update", "--force", "--init", "--recursive", "--checkout", pathspecs=submoPaths)
            for submo in submoPaths:
                subWd = os.path.join(self.repo.workdir, submo)
                yield from self.flowCallGit("clean", "-d", "--force", workdir=subWd)

        self.epilog.status = _n("File discarded.", "{n} files discarded.", len(deltas))

    def _backupDelta(self, delta: GitDelta):
        # Don't back up deletions
        if delta.status == GitStatus.Deleted:
            return

        trash = Trash.instance()
        path = delta.new.path
        workdir = self.repo.workdir

        if delta.status == GitStatus.Untracked:
            if delta.new.mode == FileMode.TREE:
                # Untracked tree
                trash.backupTree(workdir, path)
            else:
                # Untracked file
                # TODO: Also binary files?
                trash.backupFile(workdir, path)
        else:
            # TODO: Cache patch in GitDelta? So we don't have to regenerate the patch if we've already displayed it
            tokens = GitDriver.buildDiffCommand(delta)
            driver = yield from self.flowCallGit(*tokens, autoFail=False)
            patchText = driver.stdoutScrollback()
            trash.backupPatch(workdir, patchText, path)


class UnstageFiles(_BaseStagingTask):
    def flow(self, deltas: list[GitDelta]):
        if not deltas:  # Nothing to unstage (may happen if user keeps pressing Delete in file list view)
            QApplication.beep()
            raise AbortTask()

        paths = []
        for delta in deltas:
            paths.append(delta.new.path)
            if delta.status == GitStatus.Renamed:
                paths.append(delta.old.path)

        self.epilog.effects |= TaskEffects.Workdir
        # Not using 'restore --staged' because it doesn't work in an empty repo
        yield from self.flowCallGit("reset", pathspecs=paths)

        self.epilog.status = _n("File unstaged.", "{n} files unstaged.", len(deltas))


class DiscardModeChanges(_BaseStagingTask):
    def flow(self, deltas: list[GitDelta]):
        assert deltas  # not callable from hotkey, so selection shouldn't be empty
        paths = [delta.new.path for delta in deltas]
        numFiles = len(paths)

        text = paragraphs(
            (_("Really discard mode change in {0}?", bquo(paths[0]))
             if numFiles == 1 else
             _("Really discard mode changes in <b>{n} files</b>?", n=numFiles)),
            _("This cannot be undone!"))

        yield from self.flowConfirm(text=text, verb=_("Discard mode changes"), buttonIcon="git-discard")

        yield from self.flowEnterWorkerThread()
        self.epilog.effects |= TaskEffects.Workdir
        self.repo.discard_mode_changes(paths)


class UnstageModeChanges(_BaseStagingTask):
    def flow(self, deltas: list[GitDelta]):
        assert deltas  # not callable from hotkey, so selection shouldn't be empty
        yield from self.flowEnterWorkerThread()
        self.epilog.effects |= TaskEffects.Workdir

        self.repo.refresh_index()
        index = self.repo.index
        for delta in deltas:
            of = delta.old
            nf = delta.new
            if (of.mode != nf.mode
                    and delta.status not in [GitStatus.Added, GitStatus.Deleted, GitStatus.Untracked]
                    and of.mode in [FileMode.BLOB, FileMode.BLOB_EXECUTABLE]):
                index.add(IndexEntry(nf.path, Oid(hex=nf.id), of.mode))
        index.write()


class ApplyPatch(RepoTask):
    def flow(self, delta: GitDelta, subPatch: str, purpose: PatchPurpose):
        if not subPatch:
            QApplication.beep()
            verb = trtables.enum(purpose & PatchPurpose.VerbMask).lower()
            message = _("Can’t {verb} the selection because no red/green lines are selected.", verb=verb)
            raise AbortTask(message, asStatusMessage=True)

        if purpose & PatchPurpose.Discard:
            title = trtables.enum(purpose)
            isHunk = purpose & PatchPurpose.Hunk
            text = paragraphs(
                _("Really discard this hunk?") if isHunk else _("Really discard the selected lines?"),
                _("This cannot be undone!"))
            yield from self.flowConfirm(title, text=text, verb=title, buttonIcon="git-discard-lines")

            try:
                Trash.instance().backupPatch(self.repo.workdir, subPatch, delta.new.path)
            except Trash.BackupSkipped as ex:
                logger.warning(f"Backup skipped: {ex}")

            applyLocation = ApplyLocation.WORKDIR
        else:
            applyLocation = ApplyLocation.INDEX

        yield from self.flowEnterWorkerThread()
        self.epilog.effects |= TaskEffects.Workdir

        # libgit2's index must be fresh in order to apply a partial patch to the index.
        if applyLocation == ApplyLocation.INDEX:
            self.repo.refresh_index()

        self.repo.apply(subPatch, applyLocation)

        self.epilog.status = ApplyPatch.patchPurposePastTense(purpose)

    @staticmethod
    def patchPurposePastTense(purpose: PatchPurpose):
        pp = PatchPurpose
        t = {
            pp.Lines | pp.Stage: _p("PatchPurpose", "Lines staged."),
            pp.Lines | pp.Unstage: _p("PatchPurpose", "Lines unstaged."),
            pp.Lines | pp.Discard: _p("PatchPurpose", "Lines discarded."),
            pp.Hunk | pp.Stage: _p("PatchPurpose", "Hunk staged."),
            pp.Hunk | pp.Unstage: _p("PatchPurpose", "Hunk unstaged."),
            pp.Hunk | pp.Discard: _p("PatchPurpose", "Hunk discarded."),
            pp.File | pp.Stage: _n("File staged.", "{n} files staged.", 1),
            pp.File | pp.Unstage: _n("File unstaged.", "{n} files unstaged.", 1),
            pp.File | pp.Discard: _n("File discarded.", "{n} files discarded.", 1),
        }
        return t.get(purpose, "")


class HardSolveConflicts(RepoTask):
    def flow(self, conflicts: list[GitConflict], keepOurs: bool):
        keepWd, confirm = False, True
        if keepOurs:
            keepWd, confirm = yield from self._oursSafetyCheck(conflicts)

        if confirm:
            yield from self._confirm(conflicts, keepOurs)

        # Sort files in 'keep' and 'nuke' buckets
        files = [c.ours if keepOurs else c.theirs for c in conflicts]
        if not keepWd:
            keepPaths = [f.path for f in files if not f.isId0()]
            nukePaths = [f.path for f in files if f.isId0()]
        else:
            keepPaths = [f.path for f in files]
            nukePaths = []

        # Back up nuked files + THEIRS
        if Trash.enabled():
            backupList = nukePaths[:]
            if not keepOurs:
                backupList += keepPaths

            for path in backupList:
                try:
                    Trash.instance().backupFile(self.repo.workdir, path)
                except Trash.BackupSkipped as ex:
                    logger.warning(f"Backup skipped: {ex}")

        self.epilog.effects |= TaskEffects.Workdir

        # Restore desired sides, then stage the files to resolve the conflict
        if keepPaths and not keepWd:
            yield from self.flowCallGit(
                "restore",
                "--progress",
                "--ours" if keepOurs else "--theirs",
                "--recurse-submodules",
                pathspecs=keepPaths)
            yield from self.flowCallGit("add", "--force", pathspecs=keepPaths)
        elif keepPaths and keepWd:
            yield from self.flowCallGit("add", pathspecs=keepPaths)

        # Stage deletions to resolve the conflict
        if nukePaths:
            yield from self.flowCallGit("rm", pathspecs=nukePaths)

        # Jump to any staged file after the task
        for path in keepPaths:
            if Path(self.repo.in_workdir(path)).is_file():
                self.epilog.jumpTo = NavLocator.inStaged(path)
                break

        self.epilog.status = _n("Conflict resolved.", "{n} conflicts resolved.", len(conflicts))

    def _oursSafetyCheck(self, conflicts: list[GitConflict]) -> RepoTask.Flow[tuple[bool, bool]]:
        unsafeConflicts: list[GitConflict] = []

        def fileEditedMessage() -> str:
            return _("{0} was modified in the working directory since the conflict was detected.",
                     bquo(Path(unsafeConflicts[0].ours.path).name))

        for conflict in conflicts:
            workdirMatch = yield from self._workdirSafetyCheck(conflict)
            if workdirMatch:
                continue
            unsafeConflicts.append(conflict)
            if len(conflicts) > 1:
                sorry = paragraphs(fileEditedMessage(), _("Please review the files individually."))
                raise AbortTask(sorry)

        if not unsafeConflicts:
            return False, True

        keepEdit = _p("keep edited version of a file", "Keep Your Edit")
        keepHead = _p("keep head version of a file", "Restore From HEAD")

        message = paragraphs(
            fileEditedMessage(),
            _("Which version do you want to keep?"),
            toRoomyUL([
                f"{btag(keepEdit + _(':'))} " + _("Keep your manual edit as it is in the working directory."),
                f"{btag(keepHead + _(':'))} " + _("Restore the file from the tip of your branch. "
                                                  "Your manual edit will be lost."),
            ]),
            _("Either way, THEIR version will be rejected, "
              "and the conflict will be marked as resolved."))

        choice = yield from self.flowConfirm(_("Keep OUR version"), message, verb=keepEdit, actionButton=keepHead)

        return choice == keepEdit, False

    def _workdirSafetyCheck(self, conflict: GitConflict) -> RepoTask.Flow[bool]:
        """Return True if the file in an "ours" conflict resolution is safe to
        restore from HEAD, i.e. the user has NOT modified it in the workdir."""

        repo = self.repo
        ourFile = conflict.ours
        wdPath = ourFile.path
        wdAbsPath = repo.in_workdir(wdPath)

        # File doesn't exist on either side of the conflict:
        # We're safe if the user didn't recreate the file in the workdir
        if conflict.sides == GitConflictSides.BothDeleted:
            exists = Path(wdAbsPath).exists(follow_symlinks=False)
            return not exists

        # Past this point, the file should exist in the workdir. Either it
        # existed already, or Git created it so we can resolve the conflict.
        assert Path(wdAbsPath).exists(follow_symlinks=False)

        # Symlink: We're safe if target paths are identical in workdir and appropriate stage
        if ourFile.mode == FileMode.LINK or (ourFile.mode == FileMode.UNREADABLE and conflict.theirs.mode == FileMode.LINK):
            if (stageCompare := conflict.oneSidedStage()) is None:
                stageCompare = ourFile
            stageData = repo.peel_blob(stageCompare.id).data
            wdData = Path(wdAbsPath).readlink().as_posix().encode("utf-8")
            return wdData == stageData

        # Commit: We're safe if target oids are identical in workdir and HEAD
        # TODO: COMMIT makes sense, but can TREE actually ever conflict?
        if ourFile.mode in (FileMode.COMMIT, FileMode.TREE):
            revParse = yield from self.flowCallGit("rev-parse", "HEAD", workdir=wdAbsPath)
            wdIdHex = revParse.stdoutScrollback().strip()
            return conflict.ours.id == wdIdHex

        # Past this point, it's a conflict on a regular blob
        assert ourFile.mode in (FileMode.UNREADABLE, FileMode.BLOB, FileMode.BLOB_EXECUTABLE)

        # Read data from workdir, with filters (no LFS, though: compare pointers!)
        wdData = repo.apply_filters_to_workdir(wdPath)

        # File exists on only one side of the conflict:
        # We're safe if the workdir contains that side verbatim
        if (stageCompare := conflict.oneSidedStage()) is not None:
            stageData = repo.peel_blob(stageCompare.id).data
            return wdData == stageData

        # File exists on both sides of the conflict (AA or UU):
        # Git dumped a WIP merge conflict file in the workdir.
        # Make a dummy merge, and make sure it matches that file in the workdir.
        assert conflict.sides in (GitConflictSides.BothModified, GitConflictSides.BothAdded)
        assert ourFile.mode in (FileMode.BLOB, FileMode.BLOB_EXECUTABLE)

        # Tag conflict markers with a random string that's unlikely to be in the file
        dummyMarker = f"{APP_SYSTEM_NAME}-wdcheck-{uuid.uuid4().hex}"
        assert dummyMarker.encode() not in wdData, "terrible luck, wd data contains dummy marker!"

        # Stages in the order merge-file takes them
        # Note: merge-file --object-id accepts 0000... for a blob hash if any of the sides are missing
        stages = [conflict.ours, conflict.ancestor, conflict.theirs]
        stageArgs = ["--object-id"] + [f.id for f in stages]

        # Git<2.43 doesn't support merge-file --object-id. Dump blobs to temp files.
        if not GitDriver.supportsMergeFileObjectId():  # pragma: no cover
            # Write empty file for a missing stage (can't pass /dev/null on Windows)
            stageArgs = [
                writeTemporaryFile(repo.peel_blob(f.id).data if f else b"", parent=self).fileName()
                for f in stages
            ]

        driver = yield from self.flowCallGit(
            "merge-file",
            "--stdout",         # don't write to object DB
            "--quiet",          # don't complain on conflicts (still returns 1)
            "-L", dummyMarker,  # ours (typically HEAD)
            "-L", dummyMarker,  # ancestor
            "-L", dummyMarker,  # theirs
            *stageArgs,
            autoFail=False)

        # Per "man git-merge-file", the exit code is "negative on error, and the
        # number of conflicts otherwise (truncated to 127 if there are more than
        # that many conflicts)."
        if not (0 <= driver.exitCode() <= 127):
            raise AbortTask.fromGitError(driver, message="workdir safety check failed")

        mergeText = driver.stdoutScrollback()  # TODO: stdout scrollback as bytes
        mergeData = mergeText.encode("utf-8")

        # We're safe if mergeData only differs from wdData in the conflict markers
        return self._workdirSafetyCheckCompareToDummyMerge(wdData, mergeData, dummyMarker.encode())

    @staticmethod
    def _workdirSafetyCheckCompareToDummyMerge(dataA: bytes, dataB: bytes, dummyMarkerB: bytes) -> bool:
        linesA = dataA.splitlines(keepends=True)
        linesB = dataB.splitlines(keepends=True)

        if len(linesA) != len(linesB):
            return False

        matcher = difflib.SequenceMatcher(None, linesA, linesB)

        for tag, a1, a2, b1, b2 in matcher.get_opcodes():
            if tag == "replace":
                n = b2 - b1
                if n != a2 - a1:
                    return False
                for i in range(b1, b1 + n):
                    if not linesB[i].rstrip().endswith(dummyMarkerB):
                        return False
            elif tag != "equal":
                return False

        return True

    def _confirm(self, conflicts: list[GitConflict], keepOurs: bool):
        title = _n("Resolve conflict", "Resolve {n} conflicts", len(conflicts))
        verb = _("Keep OUR version") if keepOurs else _("Accept THEIR version")
        promptSuffix = ""

        sidesSet = {c.sides for c in conflicts}
        if len(sidesSet) == 1:
            from gitfourchette.forms.conflictview import GitConflictSidesLocalization
            sides = conflicts[0].sides
            strings = GitConflictSidesLocalization.getStrings(sides)
            a = _("Reject incoming changes") if keepOurs else _("Accept incoming changes")
            b = strings.ours2 if keepOurs else strings.theirs2
            promptSuffix = f"<p>\u2192 {a}.<br>\u2192 {b}."
            if sides == GitConflictSides.BothDeleted:
                verb = _p("ConflictView", "Confirm deletion")

        if len(conflicts) == 1:
            if keepOurs:
                singlePath = hquoe(Path(conflicts[0].ours.path).name)
            else:
                singlePath = hquoe(Path(conflicts[0].theirs.path).name)
            prompt = _("<b>{verb}</b> to resolve the conflict on {single}?",
                       verb=verb, single=singlePath)
        else:
            prompt = _n("<b>{verb}</b> to resolve the conflict on {n} file?",
                        "<b>{verb}</b> to resolve conflicts on {n} files?",
                        n=len(conflicts), verb=verb)

        yield from self.flowConfirm(title, text=prompt + promptSuffix, verb=verb)


class OpenMergeTool(RepoTask):
    def flow(self, conflict: GitConflict, reopenWorkInProgress: bool):
        mergeDriver = MergeDriver.findOngoingMerge(conflict)

        if mergeDriver is None:
            mergeDriver = yield from self.makeMergeDriver(conflict)

        mergeDriver.startProcess(reopenWorkInProgress)
        return mergeDriver

    def makeMergeDriver(self, conflict: GitConflict):
        mergeTempDir = QTemporaryDir(str(Path(qTempDir(), "merge")))
        into = mergeTempDir.path()
        repo = self.repo

        def dump(df: GitDeltaFile, prefix: str):
            path = yield from self.flowSubtask(SaveDeltaFileAs, df, saveIntoDir=into, prefix=prefix)
            return path

        targetPath = repo.in_workdir(conflict.ours.path)
        baseName = Path(targetPath).name

        # Dump OURS and THEIRS blobs into the temporary directory
        oursPath = yield from dump(conflict.ours, prefix="[OURS]")
        theirsPath = yield from dump(conflict.theirs, prefix="[THEIRS]")

        if conflict.ancestor:
            # Dump ANCESTOR blob into the temporary directory
            ancestorPath = yield from dump(conflict.ancestor, prefix="[ANCESTOR]")
        else:
            # There's no ancestor! Some merge tools can fake a 3-way merge without
            # an ancestor (e.g. PyCharm), but others won't (e.g. VS Code).
            # To make sure we get a 3-way merge, copy our current workdir file as
            # the fake ANCESTOR file. It should contain chevron conflict markers
            # (<<<<<<< >>>>>>>) which should trigger conflicts between OURS and
            # THEIRS in the merge tool.
            ancestorPath = str(Path(into, f"[NO-ANCESTOR]{baseName}"))
            shutil.copyfile(targetPath, ancestorPath)

        # Create scratch file (merge tool output).
        # Some merge tools (such as VS Code) use the contents of this file
        # as a starting point, so copy the workdir version for this purpose.
        scratchPath = Path(into, f"[MERGED]{baseName}")
        shutil.copyfile(targetPath, scratchPath)

        paths = MergeDriver.MergeFiles(
            ours=oursPath,
            theirs=theirsPath,
            ancestor=ancestorPath,
            scratch=str(scratchPath),
            target=targetPath)

        return MergeDriver(self.parentWidget(), conflict, paths, mergeTempDir)


class PreviewDeltaFile(RepoTask):
    def flow(self, df: GitDeltaFile, prefix: str, registerCallback: Callable[[CodeWindow], None]):
        assert df.isIdValid()
        ident = hash(df.id) ^ hash(df.path)

        # Raise existing window, if any
        if CodeWindow.activateExistingWindow(ident):
            return

        # Don't load large files
        maxFileSize = settings.prefs.largeFileThresholdKB * 1024
        if maxFileSize != 0 and GitDeltaFile.SupportsFastSizeBallpark:
            ballpark = df.sizeBallpark(self.repo)
            if maxFileSize < ballpark:
                locale = QLocale()
                humanSize = locale.formattedDataSize(ballpark, 1)
                message = _("This file is very large.") + f" ({humanSize})"
                yield from self.flowConfirm(_p("ConflictView", "Preview"), message, verb=_("Show anyway"))

        # Dump the file
        path = yield from self.flowSubtask(SaveDeltaFileAs, df, saveIntoDir=qTempDir())
        pathObj = Path(path)
        text = pathObj.read_text("utf-8")
        pathObj.unlink()

        codeWindow = CodeWindow(uniqueIdentifier=ident)
        codeWindow.setPlainText(text, df.path)
        codeWindow.setWindowTitle(f"[{prefix}] {Path(df.path).name}")
        codeWindow.show()
        codeWindow.codeView.setFocus()

        self.rw.aboutToDelete.connect(codeWindow.close)

        registerCallback(codeWindow)


class AcceptMergeConflictResolution(RepoTask):
    def canKill(self, task: RepoTask) -> bool:
        from gitfourchette.tasks import RefreshRepo, Jump
        return isinstance(task, RefreshRepo | Jump)

    def flow(self, mergeDriver: MergeDriver):
        self.epilog.effects |= TaskEffects.Workdir
        path = mergeDriver.conflict.ours.path
        mergeDriver.copyScratchToTarget()
        mergeDriver.deleteNow()
        yield from self.flowCallGit("add", "--force", pathspecs=[path])

        # Jump to staged file after confirming conflict resolution
        self.epilog.jumpTo = NavLocator.inStaged(path)
        self.epilog.status = _("Merge conflict resolved in {0}.", tquo(path))


class ApplyPatchFile(RepoTask):
    def flow(self, path: str = ""):
        yield from ApplyPatchFile.do(self, path=path)

    @staticmethod
    def do(
            task: RepoTask,
            path: str = "",
            reverse: bool = False,
            context: int = -1,
            title: str = "",
            question: str = "",
    ):
        # Fallback title
        title = title or task.name()

        # If no path, bring up file dialog
        if not path:
            patchFileCaption = _("Patch file")
            allFilesCaption = _("All files")

            qfd = PersistentFileDialog.openFile(
                task.parentWidget(), "OpenPatch", title,
                filter=f"{patchFileCaption} (*.patch);;{allFilesCaption} (*)")
            path = yield from task.flowFileDialog(qfd)

        # Fallback question
        if not question:
            verb = _("revert") if reverse else _("apply")
            basename = Path(path).name
            question = _("Do you want to {verb} patch file {path}?",
                         verb=btag(verb), path=bquoe(basename))

        # Build command
        stem = [
            "apply",
            *argsIf(reverse, "--reverse"),
            *argsIf(context >= 0, f"-C{context}"),
            path
        ]

        # Do a dry run first.
        driver = yield from task.flowCallGit(*stem, "--numstat", "-z", "--check")

        table = driver.stdoutTableNumstatZ()
        numFiles = len(table)
        details = []
        firstFile = ""
        for adds, dels, patchFile in table:
            if adds == "-" or dels == "-":
                details.append(_("(binary)") + " " + escape(patchFile))
            else:
                details.append(f"(<add>+{adds}</add> <del>-{dels}</del>) {escape(patchFile)}")
            firstFile = firstFile or patchFile

        addDelStyle = settings.prefs.addDelColorsStyleTag()
        listIntro = _n("<b>{n}</b> file will be modified in your working directory:",
                       "<b>{n}</b> files will be modified in your working directory:", n=numFiles)
        confirmText = addDelStyle + paragraphs(question, listIntro)

        yield from task.flowConfirm(title, confirmText, verb=_("Apply"), detailList=details)

        # Dry run confirmed, go ahead
        task.epilog.effects |= TaskEffects.Workdir

        yield from task.flowCallGit(*stem)

        task.epilog.jumpTo = NavLocator.inUnstaged(firstFile)
        task.epilog.status = _n("{n} file modified in the working directory.",
                                "{n} files modified in the working directory.", n=numFiles)


class ApplyPatchFileReverse(RepoTask):
    def flow(self, path: str = ""):
        yield from ApplyPatchFile.do(self, path=path, reverse=True)


class ApplyPatchData(RepoTask):
    def flow(self, patchData: str, title: str, question: str, reverse: bool = False, context: int = -1):
        assert isinstance(patchData, str), "patchData should be str"

        if not patchData:
            raise AbortTask(_("There’s nothing to apply in the selection."))

        tempPatch = writeTemporaryFile(patchData, "apply", ".patch", parent=self)
        path = tempPatch.fileName()

        yield from ApplyPatchFile.do(
            self,
            path=path,
            reverse=reverse,
            context=context,
            title=title,
            question=question)


class RestoreRevisionToWorkdir(RepoTask):
    def flow(self, delta: GitDelta, old: bool):
        if old:
            preposition = _p("preposition slotted into '...BEFORE this commit'", "before")
            diffFile = delta.old
            delete = delta.status == GitStatus.Added
        else:
            preposition = _p("preposition slotted into '...AT this commit'", "at")
            diffFile = delta.new
            delete = delta.status == GitStatus.Deleted

        path = self.repo.in_workdir(diffFile.path)
        pathObj = Path(path)
        existsNow = pathObj.is_file()

        if not existsNow and delete:
            message = _("Your working copy of {path} already matches the revision {preposition} this commit.",
                        path=bquo(diffFile.path), preposition=preposition)
            raise AbortTask(message, icon="information")

        if not existsNow:
            actionVerb = _("recreated")
        elif delete:
            actionVerb = _("deleted")
        else:
            actionVerb = _("overwritten")
        prompt = paragraphs(
            _("Do you want to restore {path} as it was {preposition} this commit?",
              path=bquo(diffFile.path), preposition=preposition),
            _("This file will be {processed} in your working directory.", processed=actionVerb))

        yield from self.flowConfirm(text=prompt, verb=_("Restore"))

        self.epilog.effects |= TaskEffects.Workdir

        if delete:
            pathObj.unlink()
        else:
            assert diffFile.sourceCommit not in [None, NULL_OID]
            yield from self.flowCallGit(
                "restore",
                "--progress",
                f"--source={GitDriver.commitArg(diffFile.sourceCommit)}",
                pathspecs=[diffFile.path])

        self.epilog.status = _("File {path} {processed}.", path=tquoe(diffFile.path), processed=actionVerb)
        self.epilog.jumpTo = NavLocator.inUnstaged(diffFile.path)


class SaveDeltaFileAs(RepoTask):
    def flow(self, file: GitDeltaFile, saveIntoDir: str = "", prefix: str = ""):
        dfPath = Path(file.path)
        suggStem = prefix + dfPath.stem

        if file.source == GitDeltaSource.Commit:
            assert file.sourceCommit not in [None, NULL_OID]
            suggStem += f"@{shortHash(file.sourceCommit)}"
            catFileArgs = ["--filters", f"{GitDriver.commitArg(file.sourceCommit)}:{file.path}"]  # --filters for LFS awareness
        elif file.source == GitDeltaSource.Index:
            catFileArgs = ["--filters", f":{file.path}"]  # --filters for LFS awareness
        elif file.source == GitDeltaSource.Unknown:  # Most likely from GitConflict
            assert file.isIdValid()
            catFileArgs = ["blob", str(file.id)]
        else:
            raise NotImplementedError()

        suggExt = dfPath.suffix
        suggName = suggStem + suggExt

        if saveIntoDir:
            targetStr = withUniqueSuffix(suggStem, ext=suggExt, reserved=lambda s: Path(saveIntoDir, s).exists())
            targetStr = str(Path(saveIntoDir, targetStr))
        else:
            qfd = PersistentFileDialog.saveFile(self.parentWidget(), "SaveFile", _("Save file revision as"), suggName)
            targetStr = yield from self.flowFileDialog(qfd)
        target = Path(targetStr)

        driver = yield from self.flowCallGit("cat-file", *catFileArgs)

        assert not driver._stdout, "stdout consumed prematurely"
        data = driver.readAllStandardOutput().data()
        target.write_bytes(data)

        if file.mode == FileMode.BLOB_EXECUTABLE:
            mode = 0o100 | target.lstat().st_mode
            target.lchmod(mode)

        return str(target)


class SaveRevisionAs(RepoTask):
    def flow(self, delta: GitDelta, old: bool, saveIntoDir: str = "", prefix: str = ""):
        if old:
            diffFile = delta.old
            if delta.status == GitStatus.Added:
                raise AbortTask(_("This file didn’t exist before the commit."))
        else:
            diffFile = delta.new
            if delta.status == GitStatus.Deleted:
                raise AbortTask(_("This file was deleted by the commit."))

        outPath = yield from self.flowSubtask(SaveDeltaFileAs, diffFile, saveIntoDir, prefix)
        return outPath


class OpenRevisionInEditor(RepoTask):
    def flow(self, delta: GitDelta, old: bool):
        path = yield from self.flowSubtask(SaveRevisionAs, delta, old, qTempDir())
        assert isinstance(path, str)

        ToolProcess.startTextEditor(self.parentWidget(), path)


class OpenInDiffTool(RepoTask):
    def flow(self, delta: GitDelta):
        if delta.new.isId0():
            raise FileNotFoundError(_("Can’t open external diff tool on a deleted file."))

        if delta.old.isId0():
            raise FileNotFoundError(_("Can’t open external diff tool on a new file."))

        into = qTempDir()

        def dump(file: GitDeltaFile, prefix: str):
            path = yield from self.flowSubtask(SaveDeltaFileAs, file, saveIntoDir=into, prefix=prefix)
            return path

        if delta.source == GitDeltaSource.Dirty:
            # Unstaged: compare indexed state to workdir file
            oldPath = yield from dump(delta.old, "[INDEXED]")
            newPath = self.repo.in_workdir(delta.new.path)
        elif delta.source == GitDeltaSource.Index:
            # Staged: compare HEAD state to indexed state
            oldPath = yield from dump(delta.old, "[HEAD]")
            newPath = yield from dump(delta.new, "[STAGED]")
        elif delta.source == GitDeltaSource.Commit:
            # Committed: compare parent state to this commit
            oldPath = yield from dump(delta.old, "[OLD]")
            newPath = yield from dump(delta.new, "[NEW]")
        else:
            raise NotImplementedError(f"unsupported source {delta.source}")

        return ToolProcess.startDiffTool(self.parentWidget(), oldPath, newPath)


class AbortMerge(RepoTask):
    def flow(self):
        self.repo.refresh_index()

        isMerging = self.repo.state() == RepositoryState.MERGE
        isCherryPicking = self.repo.state() == RepositoryState.CHERRYPICK
        isReverting = self.repo.state() == RepositoryState.REVERT
        anyConflicts = self.repo.index.conflicts

        if not (isMerging or isCherryPicking or isReverting or anyConflicts):
            raise AbortTask(_("No abortable state is in progress."), icon='information')

        if isCherryPicking:
            clause = _("abort the ongoing cherry-pick")
            title = _("Abort cherry-pick")
            postStatus = _("Cherry-pick aborted.")
            gitCommand = ["cherry-pick", "--abort"]
        elif isMerging:
            clause = _("abort the ongoing merge")
            title = _("Abort merge")
            postStatus = _("Merge aborted.")
            gitCommand = ["merge", "--abort"]
        elif isReverting:
            clause = _("abort the ongoing revert")
            title = _("Abort revert")
            postStatus = _("Revert aborted.")
            gitCommand = ["revert", "--abort"]
        else:
            clause = _("reset the index")
            title = _("Reset index")
            postStatus = _("Index reset.")
            gitCommand = ["reset", "--merge"]

        try:
            abortList = self.repo.get_reset_merge_file_list()
        except MultiFileError as exc:
            exc.message = _n(
                "Cannot {verb} right now, because a file contains both staged and unstaged changes.",
                "Cannot {verb} right now, because {n} files contain both staged and unstaged changes.",
                n=len(exc.file_exceptions), verb=clause)
            exc.message += " " + _("Please unstage the changes and try again.")
            raise  # re-raise MultiFileError

        lines = [_("Do you want to {0}?", clause)]

        if not abortList:
            lines.append(_("No files are affected."))
        else:
            if anyConflicts:
                lines.append(_("All conflicts will be cleared and all <b>staged</b> changes will be lost."))
            else:
                lines.append(_("All <b>staged</b> changes will be lost."))
            lines.append(_n("This file will be reset:", "{n} files will be reset:", len(abortList)))

        yield from self.flowConfirm(title=title, text=paragraphs(*lines), verb=englishTitleCase(title),
                                    detailList=[escape(f) for f in abortList])

        self.epilog.effects |= TaskEffects.DefaultRefresh

        yield from self.flowCallGit(*gitCommand)
        # self.repo.reset_merge()
        # self.repo.state_cleanup()

        self.epilog.status = postStatus

        # Clear draft commit message that was set in CherrypickCommit/RevertCommit/MergeBranch
        if isCherryPicking or isReverting or isMerging:
            self.repoModel.prefs.clearDraftCommit()
