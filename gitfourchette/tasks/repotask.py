# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

from __future__ import annotations

import dataclasses
import enum
import logging
import os
import shlex
from collections.abc import Generator, Iterable
from typing import Any, Literal, ClassVar

from gitfourchette.application import GFApplication
from gitfourchette.exttools.toolcommands import ToolCommands
from gitfourchette.gitdriver import GitDriver
from gitfourchette.ipc.ipcserver import GFIpcServer
from gitfourchette.manualgc import gcHint
from gitfourchette.localization import *
from gitfourchette.nav import NavLocator
from gitfourchette.porcelain import MultiFileError, Repo, RepositoryState
from gitfourchette.qt import *
from gitfourchette.repomodel import RepoModel
from gitfourchette.toolbox import *

if TYPE_CHECKING:
    from gitfourchette.repowidget import RepoWidget

logger = logging.getLogger(__name__)

# Longer pathspec lists go to git on stdin (Windows caps the whole command line at 32767 characters),
# so commands that get more than one path must support --pathspec-from-file, or check pathspecsFitCommandLine.
PATHSPEC_ARGS_MAX_LENGTH = 10_000


def pathspecsFitCommandLine(pathspecs: list[str]) -> bool:
    # Underestimates the final command line (no separators, quoting or encoding),
    # but the limit is far below the 32767 characters Windows allows
    return sum(len(p) for p in pathspecs) <= PATHSPEC_ARGS_MAX_LENGTH


def showMultiFileErrorMessage(parent: QWidget, exc: MultiFileError, opName="Operation"):
    details = []

    if exc.message:
        message = exc.message
    else:
        message = _n("Operation {op} ran into an issue with {n} file.",
                     "Operation {op} ran into issues with {n} files.",
                     n=len(exc.file_exceptions), op=hquo(opName))
        if exc.file_successes > 0:
            message += " " + _n("({n} other file was successful.)",
                                "({n} other files were successful.)", n=exc.file_successes)

    for path, error in exc.file_exceptions.items():
        if error:
            details.append(f"<b>{escape(path)}</b>{_(':')} {escape(str(error))}")
        else:
            details.append(escape(path))

    qmb = asyncMessageBox(parent, 'warning', opName, message)
    addULToMessageBox(qmb, details)
    qmb.show()


class TaskPrereqs(enum.IntFlag):
    Nothing = 0
    NoUnborn = enum.auto()
    NoDetached = enum.auto()
    NoConflicts = enum.auto()
    NoCherrypick = enum.auto()
    NoStagedChanges = enum.auto()
    NoChanges = enum.auto()


class TaskEffects(enum.IntFlag):
    """
    Flags indicating which parts of the UI to refresh
    after a task runs to completion.
    """

    Nothing = 0
    "The task doesn't modify the repository."

    Workdir = enum.auto()
    "The task affects indexed and/or unstaged changes."

    Refs = enum.auto()
    "The task affects branches (local or remote), stashes, or tags."

    Remotes = enum.auto()
    "The task affects remotes registered with this repository."

    Head = enum.auto()
    "The task moves HEAD to a different commit."

    Upstreams = enum.auto()
    "The task affects the upstream of a local branch."

    DefaultRefresh = Workdir | Refs | Remotes | Upstreams
    "Default flags for RefreshRepo"
    # Index is included so the banner can warn about conflicts
    # regardless of what part of the repo is being viewed.


class FlowControlToken:
    """
    Object that can be yielded from `RepoTask.flow()` to control the flow of the coroutine.
    """

    BootstrapFlow: ClassVar[FlowControlToken]

    class Kind(enum.IntEnum):
        ContinueOnUiThread = enum.auto()
        ContinueOnWorkThread = enum.auto()
        WaitUserReady = enum.auto()
        WaitProcessReady = enum.auto()
        InterruptedByException = enum.auto()

    flowControl: Kind
    exception: Exception | None

    def __init__(self, flowControl: Kind = Kind.ContinueOnUiThread, exception=None):
        self.flowControl = flowControl
        self.exception = exception

    def __str__(self):
        return F"FlowControlToken({self.flowControl.name})"


FlowControlToken.BootstrapFlow = FlowControlToken()


class FlowWorkerThread(QThread):
    tokenReady = Signal(FlowControlToken)

    flow: RepoTask.Flow[Any] | None

    @calledFromQThread  # enable code coverage in task threads
    def run(self):
        assert self.flow is not None, "flow not set"
        token = RepoTaskRunner._getNextToken(self.flow)
        self.flow = None
        self.tokenReady.emit(token)


class AbortTask(Exception):
    """ To bail from a coroutine early, we must raise an exception to ensure that
    any active context managers exit deterministically."""
    def __init__(
            self,
            text: str = "",
            icon: MessageBoxIconName = "warning",
            asStatusMessage: bool = False,
            details: str = "",
            setUpGit: bool = False,
    ):
        super().__init__(text)
        self.icon = icon
        self.asStatusMessage = asStatusMessage
        self.details = details
        self.setUpGit = setUpGit

    @classmethod
    def fromGitError(cls, driver: GitDriver, message: str = ""):
        return cls(
            driver.htmlErrorText(message),
            details=driver.formatCommandLine(),
            setUpGit=FLATPAK and driver.exitCode() == 127)


class RepoGoneError(FileNotFoundError):
    pass


@dataclasses.dataclass
class TaskEpilog:
    effects: TaskEffects = TaskEffects.Nothing
    """ Which parts of the UI should be refreshed when this task completes. """

    jumpTo: NavLocator = NavLocator.Empty
    """ Jump to this location when this task completes. """

    status: str = ""
    """ Display this message in the status bar when this task completes. """

    def __or__(self, other: TaskEpilog):
        return TaskEpilog(
            self.effects | other.effects,
            self.jumpTo or other.jumpTo,
            self.status or other.status)


class RepoTask(QObject):
    """
    Task that manipulates a repository.
    """

    _boundAskpassServerProcessAttr: ClassVar = "_RepoTask_boundAskpassServer"

    type Flow[FlowReturnType] = Generator[FlowControlToken, None, FlowReturnType]

    uiReady = Signal()
    hideProcessProgress = Signal(bool)

    repo: Repo

    repoModel: RepoModel

    epilog: TaskEpilog
    """ What to do after this task completes. """

    _currentProcess: QProcess | None
    """ External process that this task is currently waiting on (via flowStartProcess).
    This is only valid in the root task in the stack (non-root tasks are allowed
    to set the root task's current process). """

    _currentFlow: Flow[Any] | None
    _currentIteration: int

    _taskStack: list[RepoTask]
    """ Chain of nested subtasks. The reference to this object is shared by all
    subtasks in the same chain. (This is implemented as a FIFO stack of active
    tasks in the chain of nested 'flowSubtask' calls, including the root task at
    index 0.) """

    _transientSubtaskStatus: str

    @classmethod
    def name(cls) -> str:
        from gitfourchette.tasks.taskbook import TaskBook
        return TaskBook.names.get(cls, cls.__name__)

    @classmethod
    def invoke(cls, invoker: QObject, *args, **kwargs):
        call = TaskInvocation(invoker, cls, *args, **kwargs)
        call.run()

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self.setObjectName(self.__class__.__name__)
        self.repo = None
        self.repoModel = None
        self.epilog = TaskEpilog()
        self._currentFlow = None
        self._currentIteration = 0
        self._currentProcess = None
        self._taskStack = [self]  # will be replaced by shared reference
        self._transientSubtaskStatus = ""
        self._runningOnUiThread = True  # for debugging

    @property
    def rootTask(self) -> RepoTask:
        assert self._taskStack
        return self._taskStack[0]

    @property
    def isRootTask(self) -> bool:
        return self.rootTask is self

    @property
    def currentProcess(self) -> QProcess | None:
        """
        Return the currently-running QProcess in this chain of subtasks, or None
        if no process is running in this chain. There can only be up to a single
        running process per chain, and new subtasks cannot be started while a
        process is running.
        """
        assert not any(t._currentProcess for t in self._taskStack[:-1]), \
            "only the last subtask may own a running process"

        return self._taskStack[-1]._currentProcess

    def parentWidget(self) -> QWidget:
        return findParentWidget(self)

    @property
    def rw(self) -> RepoWidget:  # hack for now - assume parent is a RepoWidget
        parentWidget = self.parentWidget()
        if APP_DEBUG or TYPE_CHECKING:
            from gitfourchette.repowidget import RepoWidget
            assert isinstance(parentWidget, RepoWidget)
        return parentWidget

    def setRepoModel(self, repoModel: RepoModel):
        self.repoModel = repoModel
        self.repo = repoModel.repo

    def __str__(self):
        return self.objectName()

    def isFreelyInterruptible(self) -> bool:
        return False

    def canKill(self, task: RepoTask) -> bool:
        """
        Meant to be overridden by your task.
        Return true if this task is allowed to take precedence over the given running task.
        The default implementation will not attempt to kill any other tasks.
        """
        return False

    def broadcastProcesses(self) -> bool:
        """
        Meant to be overridden by your task.
        Returns whether this task should emit the `processStarted` signal when
        `flowStartProcess` starts a process. This enables automatic progress
        reporting via ProcessDialog.
        """
        return True

    def _isRunningOnAppThread(self):
        return onAppThread() and self._runningOnUiThread

    def flow(self, *args, **kwargs) -> Flow[Any]:
        """
        Generator that performs the task. You can think of this as a coroutine.

        You can control the flow of the coroutine by yielding a `FlowControlToken` object.
        This lets you wait for you user input via dialog boxes, abort the task, or move long
        computations to a separate thread.

        It is recommended to `yield from` one of the `flowXXX` methods instead of instantiating
        a FlowControlToken directly. For example::

            meaning = QInputDialog.getInt(self.parentWidget(), "Hello",
                                          "What's the meaning of life?")
            yield from self.flowEnterWorkerThread()
            expensiveComputationCorrect = meaning == 42
            yield from self.flowEnterUiThread()
            if not expensiveComputationCorrect:
                raise AbortTask("Sorry, computer says no.")

        The coroutine always starts on the UI thread.
        """
        # Dummy yield to make it a generator. You should override this function anyway!
        yield from self.flowEnterUiThread()

    def cleanup(self):
        """
        Clean up any resources used by the task on completion or failure.
        Meant to be overridden by your task.
        Called from UI thread.
        """
        assert onAppThread()

    def onError(self, exc: Exception):
        """
        Report an error to the user if flow() was interrupted by an exception.
        Can be overridden by your task, but you should call super().onError() if you can't handle the exception.
        Called from the UI thread, after cleanup().
        """
        if isinstance(exc, AbortTask):
            pass
        elif isinstance(exc, MultiFileError):
            showMultiFileErrorMessage(self.parentWidget(), exc, self.name())
        else:
            message = _("Operation failed: {0}.", escape(self.name()))
            excMessageBox(exc, title=self.name(), message=message, parent=self.parentWidget())

    def prereqs(self) -> TaskPrereqs:
        """
        Can be overridden by your task.
        """
        return TaskPrereqs.Nothing

    def flowEnterWorkerThread(self):
        """
        Move the task to a non-UI thread.
        (Note that the flow always starts on the UI thread.)

        This function is intended to be called by flow() with "yield from".
        """
        assert self._currentFlow is not None
        self._runningOnUiThread = False
        yield FlowControlToken(FlowControlToken.Kind.ContinueOnWorkThread)

    def flowEnterUiThread(self):
        """
        Move the task to the UI thread.
        (Note that the flow always starts on the UI thread.)

        This function is intended to be called by flow() with "yield from".
        """
        assert self._currentFlow is not None
        self._runningOnUiThread = True
        yield FlowControlToken(FlowControlToken.Kind.ContinueOnUiThread)

    def flowSubtask[T: RepoTask](self, subtaskClass: type[T], *args, **kwargs) -> Flow[Any]:
        """
        Run a subtask's flow() method as if it were part of this task.
        Note that if the subtask raises an exception, the root task's flow will be stopped as well.
        You must be on the UI thread before starting a subtask.

        This function is intended to be called by flow() with "yield from".
        """

        assert self._currentFlow is not None
        assert self._isRunningOnAppThread(), "Subtask must be started start on UI thread"

        # To ensure correct deletion of the subtask when we get deleted, we are the subtask's parent
        subtask = subtaskClass(self)
        subtask.setRepoModel(self.repoModel)
        subtask.setObjectName(f"{self.objectName()}:{subtask.objectName()}")

        # Push subtask onto stack
        subtask._taskStack = self._taskStack  # share reference to task stack
        self._taskStack.append(subtask)

        # Get flow generator from subtask
        subtask._currentFlow = subtask.flow(*args, **kwargs)
        assert isinstance(subtask._currentFlow, Generator), "flow() must contain at least one yield statement"

        # Forward coroutine continuation signal
        subtask.uiReady.connect(self.uiReady)

        # Actually perform the subtask
        subtaskResult = yield from subtask._currentFlow

        # Make sure we're back on the UI thread before re-entering the root task
        if not self._isRunningOnAppThread():
            yield FlowControlToken(FlowControlToken.Kind.ContinueOnUiThread)

        # Pop subtask off chain of subtasks
        rc = self._popSubtask()
        assert rc is subtask

        return subtaskResult

    def _popSubtask(self) -> RepoTask:
        assert self._taskStack, "task stack is already empty!"
        assert onAppThread()

        # Pop last subtask off stack
        subtask = self._taskStack.pop()

        # Clear out reference to shared list
        assert subtask._taskStack is self._taskStack, "subtask not in same chain as root task?"
        subtask._taskStack = None

        # Consume transient status
        self._transientSubtaskStatus = (subtask.epilog.status
                                        or subtask._transientSubtaskStatus
                                        or self._transientSubtaskStatus)
        subtask.epilog.status = ""

        # Percolate epilog to caller task
        # Give way to *this* task's epilog (LHS) if anything was set in it
        self.epilog |= subtask.epilog

        # Clean up subtask (on UI thread)
        subtask.cleanup()

        return subtask

    def flowRequestForegroundUi(self) -> Flow[None]:
        """
        Pause the coroutine until the parent widget becomes the foreground tab.
        No-op if the parent widget is already visible or lacks the
        `becameVisible` signal.

        This function is intended to be called by flow() with "yield from".
        """
        assert self._currentFlow is not None
        assert self._isRunningOnAppThread()

        parentWidget = self.parentWidget()
        if parentWidget.isVisible():
            return

        token = FlowControlToken(FlowControlToken.Kind.WaitUserReady)
        try:
            becameVisible: SignalInstance = parentWidget.becameVisible  # type: ignore[attr-defined]
        except AttributeError:
            logger.warning("Widget does not support becameVisible")
            return

        becameVisible.connect(self.uiReady)
        yield token
        becameVisible.disconnect(self.uiReady)

    def flowStartProcess(self, process: QProcess, autoFail=True, stdin: str = "") -> Flow[None]:
        assert self._isRunningOnAppThread(), "start processes from UI thread"
        assert not any(t.currentProcess for t in self._taskStack), \
            "a process is already running in this subtask chain"

        self._currentProcess = process
        processWrapper = ProcessWrapper(process, self)
        processWrapper.continueCoroutine.connect(self.uiReady)

        if self.isFreelyInterruptible():
            # If the process is fast enough, the synchronous waits may cause the
            # coroutine to run as a single uninterruptible block. Don't wait
            # synchronously to give the user a chance to interrupt the task.
            processWrapper.waitForStartedMaxDelay = 0
            processWrapper.waitForFinishedMaxDelay = 0

        try:
            yield from processWrapper.coWaitStart()
            if stdin:
                process.write(stdin.encode("utf-8"))
                # Close the write channel so children that read stdin to EOF
                # (e.g. 'git lfs smudge') don't block forever.
                process.closeWriteChannel()
            yield from processWrapper.coWaitFinished(autoFail)
        finally:
            self._currentProcess = None
            processWrapper.cleanup()
            processWrapper.deleteLater()

    def flowCallGit(
            self,
            *args: str,
            customKey="",
            workdir="",
            env: dict[str, str] | None = None,
            autoFail=True,
            pathspecs: Iterable[str] | None = None,
            stdin="",
    ) -> Flow[GitDriver]:
        if pathspecs is not None:
            assert not stdin, "cannot combine pathspecs and stdin"
            pathspecs = GitDriver.literalPathspecs(pathspecs)
            if pathspecsFitCommandLine(pathspecs):
                args = (*args, "--", *pathspecs)
            else:
                args = (*args, "--pathspec-from-file=-", "--pathspec-file-nul")
                stdin = "\0".join(pathspecs)
        process = self.createGitProcess(*args, customKey=customKey, workdir=workdir, env=env)
        yield from self.flowStartProcess(process, autoFail=autoFail, stdin=stdin)
        return process

    def flowSetGitConfig(self, key: str, value: str | None, level: str = "--local") -> Flow[None]:
        """ Set a key in a git config file, or remove it if value is None. """
        # --all: without it, a key set more than once fails with code 5
        if value is not None:
            yield from self.flowCallGit("config", "set", "--all", level, "--", key, value)
            return
        driver = yield from self.flowCallGit("config", "unset", "--all", level, key, autoFail=False)
        # 0: OK
        # 5: "unset an option which does not exist" (man git-config, DESCRIPTION)
        if driver.exitCode() not in [0, 5]:
            raise AbortTask.fromGitError(driver)

    def createGitProcess(
            self,
            *args: str,
            customKey="",
            workdir="",
            env: dict[str, str] | None = None,
    ) -> GitDriver:
        from gitfourchette import settings
        from gitfourchette.porcelain import GitConfigHelper

        repo = self.repo
        app = GFApplication.instance()

        if not workdir:
            workdir = repo.workdir if repo is not None else ""

        # ---------------------------------------------------------------------
        # Prepare environment variables

        env = env or {}
        sshOptions = []

        # Force Git output in English
        env["LC_ALL"] = "C.UTF-8"

        # FLATPAK: Some git commands like verify-commit use git_mkstemp to pass
        # paths to subprocesses like gpg. Files created in the sandbox's /tmp
        # won't be accessible to programs running on the host. (A typical
        # scenario is a sandboxed git that starts gpg on the host.)
        if FLATPAK:
            env["TMPDIR"] = qTempDir()

        # FLATPAK: Let the built-in git read ~/.config/git/config (GFApplication does the same for pygit2)
        sandboxedGit = FLATPAK and settings.prefs.isGitSandboxed()
        if sandboxedGit:
            env["XDG_CONFIG_HOME"] = FLATPAK_HOST_CONFIG_HOME

        # SSH_ASKPASS
        askpassServer = None
        if settings.prefs.ownAskpass:
            askpassServer = app.askpassServer
            assert askpassServer is not None
            env["SSH_ASKPASS"] = askpassServer.clientCommand(askpass=True)
            env["SSH_ASKPASS_REQUIRE"] = "force"
            # Git prefers GIT_ASKPASS over core.askPass: override that, or a GIT_ASKPASS
            # inherited from the environment (e.g. a VS Code terminal)
            env["GIT_ASKPASS"] = env["SSH_ASKPASS"]

        # Use internal ssh-agent
        if settings.prefs.ownSshAgent:
            sshAgent = app.sshAgent
            if sshAgent:
                env |= sshAgent.environment
                sshOptions += ["-o", "AddKeysToAgent=yes"]

        # Custom SSH key file
        if not customKey and self.repoModel:
            customKey = self.repoModel.prefs.customKeyFile
        if customKey:
            sshOptions += ["-i", customKey, "-o", "IdentitiesOnly=yes"]

        # Apply any custom OpenSSH options
        if sshOptions:
            # Start from the ssh command that Git would pick: GIT_SSH_COMMAND,
            # then core.sshCommand, then 'ssh'. (Skip GIT_SSH: Git for Windows
            # sets it to Plink, which wouldn't take our OpenSSH options.)
            sshCommand = os.environ.get("GIT_SSH_COMMAND", "")
            if not sshCommand:
                if repo is not None:
                    sshCommand = repo.get_config_value("core.sshCommand")
                else:
                    sshCommand = GitConfigHelper.get_default_value("core.sshCommand")
            sshCommand = sshCommand or "ssh"
            sshCommandTokens = ToolCommands.splitCommandTokens(sshCommand)
            # Add custom options and join back into a string
            sshCommand = shlex.join(sshCommandTokens + sshOptions)
            # Pass to git (note: it's also possible to pass '-c core.sshCommand={sshCommand}')
            env["GIT_SSH_COMMAND"] = sshCommand

        # ---------------------------------------------------------------------
        # Create GitDriver (QProcess)

        process = GitDriver(*args, parent=self)
        if workdir:
            process.setWorkingDirectory(workdir)
        ToolCommands.setQProcessEnvironment(process, env)
        ToolCommands.wrapFlatpakCommand(process)

        setattr(process, RepoTask._boundAskpassServerProcessAttr, askpassServer)

        return process

    def flowDialog(self, dialog: QDialog, abortTaskIfRejected=True, proceedSignal=None):
        """
        Show a QDialog, then pause the coroutine until it's accepted or rejected.

        If abortTaskIfRejected is True, rejecting the dialog causes the task
        to be aborted altogether.

        This function is intended to be called by flow() with "yield from".
        """

        assert self._currentFlow is not None
        assert self._isRunningOnAppThread()  # we'll touch the UI

        yield from self.flowRequestForegroundUi()

        waitToken = FlowControlToken(FlowControlToken.Kind.WaitUserReady)
        didReject = False

        def onReject():
            nonlocal didReject
            didReject = True

        dialog.rejected.connect(onReject)
        dialog.finished.connect(self.uiReady)
        if proceedSignal:
            proceedSignal.connect(self.uiReady)

        # Only show the dialog if not made visible by the task already
        # (re-showing may reset its position on the screen)
        if not dialog.isVisible():
            dialog.show()

        yield waitToken

        if abortTaskIfRejected and didReject:
            dialog.deleteLater()
            raise AbortTask("")

        dialog.rejected.disconnect(onReject)
        dialog.finished.disconnect(self.uiReady)
        if proceedSignal:
            proceedSignal.disconnect(self.uiReady)

    def flowFileDialog(self, dialog: QFileDialog) -> Flow[str]:
        yield from self.flowDialog(dialog)

        files = dialog.selectedFiles()
        path = files[0]
        dialog.deleteLater()

        return path

    def flowConfirm(
            self,
            title: str = "",
            text: str = "",
            buttonIcon: str = "",
            verb: str = "",
            cancelText: str = "",
            helpText: str = "",
            detailList: list[str] | None = None,
            dontShowAgainKey: str = "",
            canCancel: bool = True,
            icon: MessageBoxIconName | Literal[""] = "",
            checkbox: QCheckBox | None = None,
            actionButton: str = "",
    ) -> Flow[str]:
        """
        Ask the user to confirm the operation via a message box.
        Interrupts flow() if the user denies.

        Returns the text of the button that was clicked (compare with
        actionButton).

        This function is intended to be called by flow() with "yield from".
        """

        # By default, if the QMB is accepted, return the text of the OK button.
        result = verb

        # Don't check qmb.result() after flowDialog, because it's an opaque
        # value for custom buttons.
        def setResult(value: str):
            nonlocal result
            result = value

        assert self._currentFlow is not None
        assert self._isRunningOnAppThread()  # we'll touch the UI

        if dontShowAgainKey:
            from gitfourchette import settings
            if dontShowAgainKey in settings.prefs.dontShowAgain:
                logger.debug(f"Skipping dontShowAgainMessage: {text}")
                return result

        if not title:
            title = self.name()

        if not verb and canCancel:
            verb = title

        buttonMask = QMessageBox.StandardButton.Ok
        if canCancel:
            icon = icon or "question"
            buttonMask |= QMessageBox.StandardButton.Cancel
        else:
            icon = icon or "information"

        qmb = asyncMessageBox(self.parentWidget(), icon, title, text, buttonMask,
                              deleteOnClose=False)

        dontShowAgainCheckBox = None
        if dontShowAgainKey:
            assert not checkbox
            dontShowAgainPrompt = _("Don’t ask me to confirm this again") if canCancel else _("Don’t show this again")
            dontShowAgainCheckBox = QCheckBox(dontShowAgainPrompt, qmb)
            tweakWidgetFont(dontShowAgainCheckBox, 80)
            qmb.setCheckBox(dontShowAgainCheckBox)
        elif checkbox:
            qmb.setCheckBox(checkbox)

        # Using QMessageBox.StandardButton.Ok instead of QMessageBox.StandardButton.Discard
        # so it connects to the "accepted" signal.
        yes: QAbstractButton = qmb.button(QMessageBox.StandardButton.Ok)
        if buttonIcon:
            yes.setIcon(stockIcon(buttonIcon))
        if verb:
            yes.setText(verb)

        if cancelText:
            assert canCancel, "don't set cancelText when canCancel is False!"
            qmb.button(QMessageBox.StandardButton.Cancel).setText(cancelText)

        if actionButton:
            extraButton = QPushButton(actionButton, qmb)
            extraButton.clicked.connect(lambda: setResult(actionButton))
            qmb.addButton(extraButton, QMessageBox.ButtonRole.YesRole)
            # WARNING: In PyQt6<=6.6, ApplyRole REJECTS the dialog!!! YesRole is fine.

        if helpText:
            hintButton = QHintButton(qmb, helpText)
            qmb.addButton(hintButton, QMessageBox.ButtonRole.HelpRole)
            hintButton.clicked.disconnect()  # Qt internally wires the button to close the dialog; undo that.
            hintButton.connectClicked()

        if detailList:
            addULToMessageBox(qmb, detailList)

        yield from self.flowDialog(qmb)

        if dontShowAgainKey and dontShowAgainCheckBox.isChecked():
            from gitfourchette import settings
            settings.prefs.dontShowAgain.append(dontShowAgainKey)
            settings.prefs.setDirty()

        qmb.deleteLater()
        return result

    def checkPrereqs(self, prereqs=TaskPrereqs.Nothing):
        if prereqs == TaskPrereqs.Nothing:
            prereqs = self.prereqs()
        repo = self.repo

        # TODO: Use cached wd deltas?
        if TaskPrereqs.NoConflicts in prereqs and repo.any_conflicts:
            raise AbortTask(_("Fix merge conflicts before performing this action."))

        if TaskPrereqs.NoUnborn in prereqs and repo.head_is_unborn:
            if repo.listall_branches():
                # Other local branches have commits, e.g. after "git switch --orphan"
                raise AbortTask(paragraphs(
                    _("Branch {0} has no commits yet.", bquo(repo.head_branch_shorthand)),
                    _("Commit to it or switch to another branch before performing this action.")))

            raise AbortTask(paragraphs(
                _("There are no commits in this repository yet."),
                _("Create the initial commit in this repository before performing this action.")))

        if TaskPrereqs.NoDetached in prereqs and repo.head_is_detached:
            raise AbortTask(paragraphs(
                _("You are in “detached HEAD” state."),
                _("Please switch to a local branch before performing this action.")))

        if TaskPrereqs.NoCherrypick in prereqs and repo.state() == RepositoryState.CHERRYPICK:
            raise AbortTask(paragraphs(
                _("You are in the middle of a cherry-pick."),
                _("Before performing this action, conclude the cherry-pick.")))

        # TODO: Use cached wd deltas?
        if TaskPrereqs.NoStagedChanges in prereqs and repo.any_staged_changes:
            raise AbortTask(paragraphs(
                _("You have staged changes."),
                _("Before performing this action, commit your changes or stash them.")))

        if TaskPrereqs.NoChanges in prereqs:
            anyStaged = bool(self.repoModel.workdirStagedDeltas)
            anyUnstaged = any(not d.status.isAddedOrUntracked for d in self.repoModel.workdirUnstagedDeltas)

            if anyStaged or anyUnstaged:
                raise AbortTask(paragraphs(
                    _("Your working directory contains changes."),
                    _("Before performing this action, commit your changes or stash them.")))


class RepoTaskRunner(QObject):
    ready = Signal()
    """
    Emitted after finishing a task (or a series of tasks) and no other tasks
    are queued.
    """

    progress = Signal(str, bool)
    repoGone = Signal()
    requestAttention = Signal()
    processStarted = Signal(QProcess, str)
    hideProcessProgress = Signal(bool)

    repoModel: RepoModel | None

    pendingEpilog: TaskEpilog

    _workerThread: FlowWorkerThread
    "Thread that can execute non-UI sections of the current task's coroutine."

    _interruptCurrentTask: bool
    "Flag to interrupt the current task."

    _currentTask: RepoTask | None
    "Task that is currently running"

    _pendingTask: RepoTask | None
    "Task that is queued to run after _currentTask"

    _currentTaskBenchmark: Benchmark
    "Context manager"

    _queueTokens: bool
    _tokenQueue: list[FlowControlToken]

    forceSerial: bool
    """
    Force tasks to run synchronously on the UI thread.
    Useful for debugging.
    Can be forced with command-line switch "--no-threads".
    """

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self.setObjectName("RepoTaskRunner")
        self._currentTask = None
        self._pendingTask = None
        self._currentTaskBenchmark = Benchmark("???")
        self._interruptCurrentTask = False
        self.repoModel = None
        self.pendingEpilog = TaskEpilog()
        self.forceSerial = APP_NOTHREADS

        self._workerThread = FlowWorkerThread(self)
        self._workerThread.flow = None
        self._workerThread.tokenReady.connect(self._continueFlow)

        self._queueTokens = False
        self._tokenQueue = []

    @property
    def currentTask(self):
        return self._currentTask

    def isBusy(self) -> bool:
        return (self._currentTask is not None
                or self._pendingTask is not None
                or self._workerThread.isRunning())

    def prepareForDeletion(self):
        self.killCurrentTask()
        self.joinKilledTask()
        self.repoModel = None

    def killCurrentTask(self):
        """
        Interrupt current task next time it yields a FlowControlToken.
        Also terminate any running process associated with the current task.

        The task will not die immediately. Use joinKilledTask() after killing
        the task to block the current thread until the task runner is empty.

        Note that this will clear the pending task as well.

        No-op if no task is running.
        """

        # When we want to kill a task, invalidate the pending task as well.
        self._releasePendingTask()

        if self._currentTask:
            self._interruptCurrentTask = True
            ToolCommands.terminatePlus(self._currentTask.currentProcess)

    def killTaskClass(self, taskClass: type[RepoTask]):
        """
        Interrupt any current or pending task of the given class.
        """
        # Purge pending task first
        if isinstance(self._pendingTask, taskClass):
            self._releasePendingTask()
        # Then kill current task
        if isinstance(self._currentTask, taskClass):
            self.killCurrentTask()

    def joinKilledTask(self):
        """
        Block UI thread until the current task that is being interrupted is dead.
        Returns immediately if no task is being interrupted.
        """
        assert onAppThread()
        while self._interruptCurrentTask:
            QThread.yieldCurrentThread()
            QThread.msleep(30)
            flags = QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
            flags |= QEventLoop.ProcessEventsFlag.WaitForMoreEvents
            QApplication.processEvents(flags, 30)
        self.joinWorkerThread()
        assert not self.isBusy(), f"still busy - {self._currentTask} {self._pendingTask} {self._workerThread.isRunning()}"

    def joinWorkerThread(self):
        assert onAppThread()
        if self._workerThread.isRunning():
            self._workerThread.wait()
        assert not self._workerThread.isRunning()
        assert not self._workerThread.flow

    def put(self, call: TaskInvocation):
        assert onAppThread()

        task = call.taskClass(self)
        if self.repoModel:
            task.setRepoModel(self.repoModel)

        # Get flow generator
        task._currentFlow = task.flow(*call.taskArgs, **call.taskKwargs)
        assert isinstance(task._currentFlow, Generator), "flow() must contain at least one yield statement"

        # If there's any pending task, replace it.
        self._releasePendingTask()
        assert not self._pendingTask

        if not self._currentTask:
            # We'll be able to start immediately.
            pass
        elif self._currentTask.isFreelyInterruptible() or task.canKill(self._currentTask):
            # Interrupt the current task.
            logger.debug(f"Task {task} killed task {self._currentTask}")
            self.killCurrentTask()
        else:
            # Enqueue after the current task.
            logger.debug(f"Task {task} enqueued after {self._currentTask}")

        # Queue up this task.
        self._pendingTask = task

        # If the current task slot is vacant at this point, start immediately.
        if not self._currentTask:
            self._startPendingTask()

    def _startPendingTask(self):
        task = self._pendingTask
        assert not self._currentTask, f"cannot start pending task {task} while {self._currentTask} is still current"

        if not task:
            return

        assert task._currentIteration == 0, "pending task isn't supposed to have started yet"
        assert task._currentFlow
        assert task.isRootTask
        assert not self._interruptCurrentTask, "interrupt flag not reset"

        self._currentTask = task
        self._pendingTask = None

        logger.debug(f">>> {task}")
        self._currentTaskBenchmark.name = str(task)
        self._currentTaskBenchmark.__enter__()

        # When the task is ready, continue the coroutine
        task.uiReady.connect(self._continueFlow)
        task.hideProcessProgress.connect(self.hideProcessProgress)

        # Check task prerequisites
        try:
            task.checkPrereqs()
        except AbortTask as abort:
            self.reportAbortTask(task, abort)
            self._releaseCurrentTask()
            return

        # Start the coroutine
        self._continueFlow()

    def _continueFlow(self, token: FlowControlToken = FlowControlToken.BootstrapFlow):
        if self._queueTokens:
            self._tokenQueue.append(token)
            return

        while token is not None:
            token = self._processToken(token)

    def _processToken(self, token: FlowControlToken) -> FlowControlToken | None:
        assert not isinstance(token, Generator), \
            "You're trying to yield a nested generator. Did you mean 'yield from'?"
        assert isinstance(token, FlowControlToken), \
            f"In a RepoTask coroutine, you can only yield FlowControlToken. You yielded: {type(token).__name__}"
        assert onAppThread(), "_processToken must be called on UI thread"

        task = self._currentTask
        assert task is not None
        task._currentIteration += 1

        # Let worker thread wrap up
        self.joinWorkerThread()

        # Wrap up if we've been interrupted
        if self._interruptCurrentTask:
            self._interruptCurrentTask = False
            self._onTaskInterrupted(StopIteration("task was killed"))
            return None

        # ---------------------------------------------------------------------
        # Process the token

        flow = task._currentFlow
        assert flow is not None

        tk = token.flowControl
        TK = FlowControlToken.Kind

        if tk == TK.ContinueOnUiThread:
            # Get next continuation token on this thread then loop to beginning of _continueFlow.
            token = RepoTaskRunner._getNextToken(flow)
            assert token is not None, "Do not yield None from a RepoTask coroutine"
            return token

        elif tk == TK.WaitUserReady:
            # When user is ready, task.uiReady will fire, and we'll re-enter _continueFlow.
            self.progress.emit("", False)
            self.requestAttention.emit()

        elif tk == TK.WaitProcessReady:
            busyMessage = _("Busy: {0}…", task.name())
            self.progress.emit(busyMessage, True)

            # Broadcast process start at most once
            if task.broadcastProcesses():
                process = task.currentProcess
                try:
                    _dummy = process._repoTaskBroadcastYet  # type: ignore[attr-defined]
                except AttributeError:
                    process._repoTaskBroadcastYet = True  # type: ignore[attr-defined]
                    self.processStarted.emit(process, task.name())

            if self.forceSerial:  # In unit tests, block until process has completed
                return self._waitForNextToken()

        elif tk == TK.ContinueOnWorkThread:
            busyMessage = _("Busy: {0}…", task.name())
            self.progress.emit(busyMessage, True)

            # FlowWorkerThread.run() is a wrapper around `next(flow)`.
            # It will eventually re-enter _continueFlow.
            assert not self._workerThread.isRunning()
            self._workerThread.flow = flow
            self._workerThread.start()

            if self.forceSerial:  # In unit tests, block until threaded workload has completed
                return self._waitForNextToken()

        elif tk == TK.InterruptedByException:
            exception = token.exception
            assert exception is not None, "FlowControlToken(InterruptedByException) must provide an exception!"

            self._onTaskInterrupted(exception)

        else:
            raise NotImplementedError(f"Unsupported FlowControlToken {token.flowControl}")

        return None

    def _waitForNextToken(self) -> FlowControlToken:
        """
        Block caller until the next FlowControlToken is ready to be processed.
        Useful to wait for a process to complete, etc.

        Used only in forceSerial mode to ease the writing of unit tests in a
        "sequential" style.
        """

        assert onAppThread()
        assert not self._queueTokens
        assert not self._tokenQueue

        self._queueTokens = True
        deadlineMs = 5_000 if not (WINDOWS or CI_TESTMODE) else 20_000
        deadline = QDeadlineTimer(deadlineMs)

        while not self._tokenQueue:
            QApplication.processEvents()
            if deadline.hasExpired():  # pragma: no cover
                raise TimeoutError("timed out while waiting for next token")

        self._queueTokens = False
        token = self._tokenQueue.pop(0)
        assert not self._tokenQueue
        return token

    def _onTaskInterrupted(self, exception: Exception):
        task = self._currentTask
        assert task
        assert not self._workerThread.isRunning()

        # Stop tracking this task
        self._releaseCurrentTask()
        assert self._currentTask is None

        ranToCompletion = False

        if isinstance(exception, StopIteration):
            # No more steps in the flow. Task completed successfully.
            ranToCompletion = True
        elif isinstance(exception, AbortTask):
            # Controlled exit, show message (if any)
            self.reportAbortTask(task, exception)
            task.onError(exception)  # Also let task clean up after itself
        elif isinstance(exception, RepoGoneError):
            # Repo directory vanished
            self.repoGone.emit()
        else:
            # Run task's error callback
            task.onError(exception)

        # Accumulate epilog (give way to task epilog over current epilog)
        task.epilog.status = task.epilog.status or task._transientSubtaskStatus
        self.pendingEpilog = task.epilog | self.pendingEpilog

        if not ranToCompletion:
            # Task aborted before completion, discard pending task
            self._releasePendingTask()
        else:
            # Queue up pending task, if any, before postTask
            self._startPendingTask()

        task.deleteLater()

        if self.isBusy():  # There's a pending task
            return

        # Tell owner we're ready for another task
        self.ready.emit()

        if not self.isBusy():  # Owner hasn't chained some other task
            # End of task chain
            # Manual GC: Now's an opportune time to collect garbage
            gcHint()

            # Consume & report pending status
            status = self.pendingEpilog.status
            if status:
                self.pendingEpilog.status = ""
                self.progress.emit(status, False)

    def consumePendingEffectsAndLocator(self) -> tuple[TaskEffects, NavLocator]:
        effects, jumpTo = self.pendingEpilog.effects, self.pendingEpilog.jumpTo
        self.pendingEpilog.effects = TaskEffects.Nothing
        self.pendingEpilog.jumpTo = NavLocator.Empty
        return effects, jumpTo

    @staticmethod
    def _getNextToken(flow: RepoTask.Flow[Any]) -> FlowControlToken:
        try:
            token = next(flow)
        except BaseException as exception:
            token = FlowControlToken(FlowControlToken.Kind.InterruptedByException, exception)
        return token

    def _releaseCurrentTask(self):
        task = self._currentTask

        logger.debug(f"<<< {task} ({self._currentTaskBenchmark.elapsed()*1000:.1f} ms)")
        self.progress.emit("", False)
        self._currentTaskBenchmark.__exit__(None, None, None)

        assert onAppThread()
        assert task is self._currentTask
        assert task.isRootTask

        # Clean up all tasks in the stack (remember, we're the root stack)
        assert task in task._taskStack
        while task._taskStack:
            task._popSubtask()

        assert task._taskStack is None, "popping all subtasks should have cleared reference to chain"

        task.uiReady.disconnect()
        task.hideProcessProgress.disconnect()

        task._currentFlow = None
        self._currentTask = None

    def _releasePendingTask(self):
        if not self._pendingTask:
            return

        logger.debug(f"Pending task {self._pendingTask} discarded")
        assert self._pendingTask._currentIteration == 0, "pending task isn't supposed to have started yet"
        self._pendingTask.deleteLater()
        self._pendingTask = None

    def reportAbortTask(self, task: RepoTask, exception: AbortTask):
        message = str(exception)

        if not message:
            return

        if exception.asStatusMessage:
            self.progress.emit("\u26a0 " + message, False)
            return

        parentWidget = self.parent()
        assert isinstance(parentWidget, (QWidget, None))

        qmb = asyncMessageBox(parentWidget, exception.icon, task.name(), message)

        if exception.details:
            qmb.setDetailedText(exception.details)

        if exception.setUpGit:
            extraButton = QPushButton(qmb)
            extraButton.setText(_("Change Git executable…"))
            extraButton.setIcon(stockIcon("configure"))
            extraButton.clicked.connect(lambda: GFApplication.instance().openPrefsDialog("gitPath"))
            qmb.addButton(extraButton, QMessageBox.ButtonRole.ResetRole)

        qmb.show()


class ProcessWrapper(QObject):
    continueCoroutine = Signal()

    SynchronousMaxDelay = 30
    """
    Skip the coroutine pause/continuation overhead if the process is able to
    spawn within this delay (in milliseconds). This may reduce the time to
    complete the coroutine, but the UI will freeze during this delay.
    """

    def __init__(self, process: QProcess, parent):
        super().__init__(parent)
        self.process = process
        self._didStart = False

        self.waitForStartedMaxDelay = ProcessWrapper.SynchronousMaxDelay
        self.waitForFinishedMaxDelay = ProcessWrapper.SynchronousMaxDelay
        if WINDOWS:  # On Windows, git needs more time to finish
            self.waitForFinishedMaxDelay = 0

    def _onStarted(self):
        self._didStart = True

    def _boundAskpassServer(self) -> GFIpcServer | None:
        askpassServer = getattr(self.process, RepoTask._boundAskpassServerProcessAttr, None)
        assert isinstance(askpassServer, GFIpcServer | None)
        return askpassServer

    def coWaitStart(self) -> RepoTask.Flow[None]:
        logger.info(self.formatCommand(simple=True))

        # Start askpass server before the process
        askpass = self._boundAskpassServer()
        if askpass is not None:
            askpass.listenOnSocketPath()

        # Start the process
        process = self.process
        process.start()

        # Attempt synchronous start
        if process.waitForStarted(self.waitForStartedMaxDelay):
            self._didStart = True
            return

        with QSignalConnectContext(process.started, self._onStarted):
            if not self._didStart and process.state() == QProcess.ProcessState.Starting:
                # Pause coroutine until process emits either started or errorOccurred
                with (
                    QSignalConnectContext(process.started, self.continueCoroutine),
                    QSignalConnectContext(process.errorOccurred, self.continueCoroutine),
                ):
                    yield FlowControlToken(FlowControlToken.Kind.WaitProcessReady)

        if not self._didStart:
            processError = f"<i>{escape(process.errorString())}</i>"
            setUpGit = False
            if isinstance(process, GitDriver):
                message = _("Couldn’t start Git ({0}).", processError)
                setUpGit = True
            else:
                message = _("Couldn’t start process ({0}).", processError)
            message += f"<p style='font-size: small'><code>{escape(self.formatCommand(simple=True))}</code><br>"
            raise AbortTask(message, setUpGit=setUpGit)

    def coWaitFinished(self, autoFail=True) -> RepoTask.Flow[None]:
        process = self.process
        assert self._didStart

        if QT5 and process.state() == QProcess.ProcessState.NotRunning:  # pragma: no cover
            # Qt 5 may enter NotRunning immediately in forceSerial mode
            pass
        else:
            assert process.state() == QProcess.ProcessState.Running

            # Attempt synchronous wait
            if not process.waitForFinished(self.waitForFinishedMaxDelay):
                # The process is taking a while to finish.
                # Pause the coroutine until the process exits the Running state.
                with QSignalConnectContext(process.stateChanged, self.continueCoroutine):
                    yield FlowControlToken(FlowControlToken.Kind.WaitProcessReady)

        assert process.state() != QProcess.ProcessState.Running
        exitCode = process.exitCode()

        if autoFail and exitCode != 0:
            if isinstance(process, GitDriver):
                raise AbortTask.fromGitError(process)

            simpleCommandLine = self.formatCommand(simple=True)
            message = _("Process {0} exited with code {1}.", escape(process.program()), exitCode)
            message += f"<p style='font-size: small'>{escape(simpleCommandLine)}</p>"

            stderr = process.readAllStandardError().data().decode(errors="replace")
            if stderr.strip():
                message += f"<p style='white-space: pre-wrap'>{escape(stderr)}</p>"

            raise AbortTask(message, details=self.formatCommand())

    def cleanup(self):
        askpass = self._boundAskpassServer()
        if askpass is not None:
            askpass.close()

    def formatCommand(self, simple=False):
        process = self.process
        base = [process.program()] + process.arguments()
        if simple or FLATPAK:
            return shlex.join(base)
        else:
            envStrs = [f"{k}={v}" for k, v in ToolCommands.filterQProcessEnvironment(process).items()]
            return shlex.join(envStrs + base)


class TaskInvocation:
    invoker: QObject
    taskClass: type[RepoTask]
    taskArgs: tuple
    taskKwargs: dict[str, Any]

    def __init__(self, invoker: QObject, taskClass: type[RepoTask], *args, **kwargs):
        assert issubclass(taskClass, RepoTask)
        self.invoker = invoker
        self.taskClass = taskClass
        self.taskArgs = args
        self.taskKwargs = kwargs

    def __repr__(self):
        return f"{self.__class__.__name__}({self.taskClass.__name__})"

    def run(self) -> RepoTaskRunner | None:
        assert isinstance(self.invoker, QObject)
        if self.invoker.signalsBlocked():
            logger.debug(f"Ignoring {self!r} from invoker with blocked signals: " +
                         (self.invoker.objectName() or self.invoker.__class__.__name__))
            return None

        # Find TaskRunner in QObject hierarchy
        runner: RepoTaskRunner
        obj = self.invoker
        if isinstance(obj, RepoTaskRunner):
            runner = obj
        else:
            while obj is not None:
                try:
                    runner = obj.taskRunner  # type: ignore[attr-defined]
                    assert isinstance(runner, RepoTaskRunner)
                    break
                except AttributeError:
                    obj = obj.parent()
            else:
                raise AssertionError("Could not find RepoTaskRunner")

        runner.put(self)
        return runner
