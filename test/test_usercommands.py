# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

import dataclasses
import subprocess

from gitfourchette.exttools.usercommand import UserCommand
from gitfourchette.nav import NavLocator
from gitfourchette.sidebar.sidebarmodel import SidebarItem
from .util import *

# Give macOS a very generous timeout because it can take a long time to spawn a
# shell via termcmd.sh, especially when many tests are running in parallel.
TIMEOUT = max(DEFAULT_TIMEOUT, 30_000 if (MACOS or WINDOWS) else 2_500)


@pytest.fixture
def commandsScratchFile(tempDir, mainWindow):
    scratch = qTempDir() + "/scratch.txt"
    wrapper = getShimCommand("editor.py", scratch)

    if not WINDOWS:
        terminalShim = "/bin/sh -c $COMMAND"
    else:  # pragma: no cover
        bash = os.environ.get("TESTWINDOWSBASH", "TESTWINDOWSBASH_was_not_set")
        terminalShim = shlex.quote(bash) + " -c $COMMAND"

    GFApplication.applyPrefs(
        terminal=terminalShim,
        commands=f"""
            {wrapper} 'hello world'
            # ------
            {wrapper} $BADTOKEN         # Bad Token
            {wrapper} $COMMIT           # Sel Commit
            #-
            {wrapper} $FILE             # File Path
            {wrapper} $FILEDIR          # File Dir
            {wrapper} $FILEABS          # Abs File Path
            {wrapper} $FILEDIRABS       # Abs File Dir
            #---------
            {wrapper} $HEAD             # HEA&D Commit
            {wrapper} $HEADBRANCH       # HEAD Branch
            {wrapper} $HEADUPSTREAM     # HEAD Upstream
            # -
            {wrapper} $REF              # Sel Ref
            {wrapper} $REMOTE           # Sel Remote
            {wrapper} $WORKDIR          # Workdir
            {wrapper} $COMMIT..$HEAD    # Diff Commit With HEAD
            #---
            ?{wrapper} confirm1
            ? {wrapper} confirm2
            ?\t{wrapper} confirm3
        """)

    QTest.qWait(0)
    return scratch


@dataclasses.dataclass
class TokenParams:
    menuName: str
    output: str = ""
    locator: NavLocator = NavLocator.Empty
    sidebarNode: tuple[SidebarItem, str] | None = None
    actionSource: str = "menu"

    def __repr__(self):
        return self.menuName + "," + self.actionSource

    @classmethod
    def parametrize(cls, argName: str, *ttp):
        ids = [repr(ttp) for ttp in ttp]
        return pytest.mark.parametrize(argName, ttp, ids=ids)


def testUserCommandsTokenDocumentation():
    docTable = UserCommand.tokenHelpTable()
    callbackPrefix = "eval"

    for token in docTable:
        tokenEnum = UserCommand.Token(token)
        assert hasattr(UserCommand, callbackPrefix + tokenEnum.name), f"{token} is documented but has no callback"

    for callbackName in dir(UserCommand):
        if not callbackName.startswith(callbackPrefix):
            continue
        tokenEnum = UserCommand.Token[callbackName.removeprefix(callbackPrefix)]
        assert tokenEnum in docTable, f"{callbackName} is not documented"


def testUserCommandsMenuHiddenByDefault(tempDir, mainWindow):
    wd = unpackRepo(tempDir)
    _rw = mainWindow.openRepo(wd)

    # No commands with fresh config
    with pytest.raises(KeyError):
        findMenuAction(mainWindow.menuBar(), "commands/edit commands")
    assert mainWindow.mainToolBar.terminalAction.menu() is None

    # Add some commands
    GFApplication.applyPrefs(commands="helloworld")
    QTest.qWait(0)
    assert findMenuAction(mainWindow.menuBar(), "commands/helloworld")
    assert findMenuAction(mainWindow.menuBar(), "commands/edit commands")
    assert findMenuAction(mainWindow.mainToolBar.terminalAction.menu(), "helloworld")
    assert findMenuAction(mainWindow.mainToolBar.terminalAction.menu(), "edit commands")

    # Clear the commands
    GFApplication.applyPrefs(commands="")
    QTest.qWait(0)
    with pytest.raises(KeyError):
        findMenuAction(mainWindow.menuBar(), "commands/edit commands")
    assert mainWindow.mainToolBar.terminalAction.menu() is None


locOriginMaster = NavLocator.inCommit(Oid(hex="49322bb17d3acc9146f98c97d078513228bbf3c0"), "a/a1")
locNoParent = NavLocator.inCommit(Oid(hex="42e4e7c5e507e113ebbb7801b16b52cf867b7ce1"), "c/c1.txt")
locHead = NavLocator.inCommit(Oid(hex="c9ed7bf12c73de26422b7c5a44d74cfce5a8993b"), "c/c2-2.txt")


@TokenParams.parametrize(
    "params",

    TokenParams("hello world", "hello world"),
    TokenParams("hello world", "hello world", actionSource="toolbar"),

    TokenParams("sel commit", locOriginMaster.hash7, locOriginMaster),
    TokenParams("sel commit", locOriginMaster.hash7, locOriginMaster, actionSource="graphview"),

    TokenParams("workdir", "/TestGitRepository"),
    TokenParams("workdir", "/TestGitRepository", actionSource="graphview"),
    TokenParams("workdir", "/TestGitRepository", actionSource="sidebar"),

    TokenParams("head commit", locHead.hash7),
    TokenParams("head branch", "refs/heads/master"),
    TokenParams("head upstream", "refs/remotes/origin/master"),

    TokenParams("head commit", locHead.hash7, locHead, actionSource="sidebar"),
    TokenParams("head branch", "refs/heads/master", locHead, actionSource="sidebar"),

    TokenParams("sel ref", "refs/heads/no-parent", locNoParent),
    TokenParams("sel ref", "refs/heads/no-parent", locNoParent, actionSource="sidebar"),

    TokenParams("sel ref", "refs/remotes/origin/master", locOriginMaster),
    TokenParams("sel ref", "refs/remotes/origin/master", locOriginMaster, actionSource="sidebar"),

    TokenParams("file path", "^a/a1$", locOriginMaster),
    TokenParams("file dir", "^a$", locOriginMaster),
    TokenParams("abs file path", "/TestGitRepository/a/a1$", locOriginMaster),
    TokenParams("abs file dir", "/TestGitRepository/a$", locOriginMaster),

    TokenParams("file path", "^a/a1$", locOriginMaster, actionSource="filelist"),
    TokenParams("file dir", "^a$", locOriginMaster, actionSource="filelist"),
    TokenParams("abs file path", "/TestGitRepository/a/a1$", locOriginMaster, actionSource="filelist"),
    TokenParams("abs file dir", "/TestGitRepository/a$", locOriginMaster, actionSource="filelist"),

    TokenParams("sel remote", "^origin$", locOriginMaster),
    TokenParams("sel remote", "^origin$", locOriginMaster, actionSource="sidebar"),
    TokenParams("sel remote", "^origin$", sidebarNode=(SidebarItem.Remote, "origin")),
    TokenParams("sel remote", "^origin$", sidebarNode=(SidebarItem.Remote, "origin"), actionSource="sidebar"),

    TokenParams("diff commit with head", f"{locOriginMaster.hash7}..{locHead.hash7}", locOriginMaster),
    TokenParams("diff commit with head", f"{locOriginMaster.hash7}..{locHead.hash7}", locOriginMaster, actionSource="graphview"),

    TokenParams("confirm1", "confirm1"),
)
def testUserCommandTokens(tempDir, mainWindow, commandsScratchFile, params):
    wd = unpackRepo(tempDir)
    rw = mainWindow.openRepo(wd)

    if params.locator != NavLocator.Empty:
        rw.jump(params.locator, check=True)
        assert not params.sidebarNode, "define either a locator or a sidebar node, not both!"

    if params.sidebarNode:
        kind, data = params.sidebarNode
        node = rw.sidebar.findNode(lambda n: n.kind == kind and n.data == data)
        rw.sidebar.selectNode(node)

    if params.actionSource == "menu":
        menu = mainWindow.menuBar()
        action = findMenuAction(menu, "commands/" + params.menuName)
    elif params.actionSource == "toolbar":
        menu = mainWindow.mainToolBar.terminalAction.menu()
        action = findMenuAction(menu, params.menuName)
    elif params.actionSource == "graphview":
        menu = summonContextMenu(rw.graphView.viewport())
        action = findMenuAction(menu, r"\(command\) " + params.menuName)
    elif params.actionSource == "filelist":
        menu = summonContextMenu(rw.committedFiles.viewport())
        action = findMenuAction(menu, r"\(command\) " + params.menuName)
    elif params.actionSource == "sidebar":
        node = rw.sidebar.filterIndexToNode(rw.sidebar.selectedIndexes()[0])
        menu = rw.sidebar.makeNodeMenu(node)
        action = findMenuAction(menu, r"\(command\) " + params.menuName)
    else:
        raise NotImplementedError(f"unknown action source {params.actionSource}")

    action.trigger()
    acceptQMessageBox(rw, "do you want to run.+in a terminal.+shim.+")

    output = readTextFile(commandsScratchFile, wait=True).strip()

    if WINDOWS and any(x in params.menuName for x in (" dir", " path")):
        output = output.replace("\\", "/")
    assert re.search(params.output, output)


@pytest.mark.parametrize(["scenario", "menuName", "error"], [
    ("",           "sel commit",       "a commit must be selected"),
    ("",           "sel ref",          "a ref.+must be selected"),
    ("",           "file path",        "a file must be selected"),
    ("",           "file dir",         "a file must be selected"),
    ("",           "abs file path",    "a file must be selected"),
    ("",           "abs file dir",     "a file must be selected"),
    ("",           "sel remote",       "a remote.+must be selected"),
    ("",           "bad token",        "unknown placeholder token.+BADTOKEN"),
    ("detach",     "head branch",      "head cannot be.+detached"),
    ("detach",     "head upstream",    "head cannot be.+detached"),
    ("unborn",     "head commit",      "head cannot be.+unborn"),
    ("unborn",     "head branch",      "head cannot be.+unborn"),
    ("unborn",     "head upstream",    "head cannot be.+unborn"),
    ("noupstream", "head upstream",    "current branch has no upstream"),
])
def testUserCommandTokenPrerequisitesNotMet(tempDir, mainWindow, commandsScratchFile, scenario, menuName, error):
    if scenario == "unborn":
        wd = initEmptyRepo(tempDir)
    else:
        wd = unpackRepo(tempDir)

    if scenario == "noupstream":
        shell("git branch --unset-upstream master", wd)
    elif scenario == "detach":
        shell(f"git checkout {locHead.commit}", wd)

    rw = mainWindow.openRepo(wd)

    action = findMenuAction(mainWindow.menuBar(), "commands/" + menuName)
    action.trigger()
    rejectQMessageBox(rw, "prerequisites for your command are not met.+" + error)


def testUserCommandWithoutConfirmation(tempDir, mainWindow, commandsScratchFile):
    mainWindow.openRepo(unpackRepo(tempDir))
    GFApplication.applyPrefs(confirmCommands=False)
    QTest.qWait(0)

    triggerMenuAction(mainWindow.menuBar(), "commands/hello world")
    output = readTextFile(commandsScratchFile, wait=True, timeout=TIMEOUT).strip()
    assert re.search(r"hello world", output)


def testUserCommandForceConfirmation(tempDir, mainWindow, commandsScratchFile):
    mainWindow.openRepo(unpackRepo(tempDir))
    GFApplication.applyPrefs(confirmCommands=False)
    QTest.qWait(0)

    for name in ["confirm1", "confirm2", "confirm3"]:
        triggerMenuAction(mainWindow.menuBar(), "commands/" + name)
        acceptQMessageBox(mainWindow, "do you want to run")
        output = readTextFile(commandsScratchFile, wait=True, unlink=True, timeout=TIMEOUT).strip()
        assert re.search(name, output)


@pytest.mark.skipif(MACOS, reason="no menu accelerator keys on macOS")
def testUserCommandAcceleratorKeys(tempDir, mainWindow, commandsScratchFile):
    wd = unpackRepo(tempDir)
    mainWindow.openRepo(wd)
    QTest.qWait(0)

    QTest.keySequence(mainWindow, "Alt+C")
    commandsMenu: QMenu = mainWindow.findChild(QMenu, "MWMainMenuCommands")
    assert commandsMenu.title() == "&Commands"
    assert commandsMenu.isVisible()
    QTest.keySequence(commandsMenu, "Alt+D")  # For some reason, Alt+H doesn't work in offscreen tests

    acceptQMessageBox(mainWindow, "do you want to run")

    output = readTextFile(commandsScratchFile, wait=True, timeout=TIMEOUT).strip()
    assert re.search(locHead.hash7, output)


def testUserCommandLeaderKeyShortcuts(tempDir, mainWindow, commandsScratchFile):
    wd = unpackRepo(tempDir)
    mainWindow.openRepo(wd)
    QTest.qWait(0)

    QTest.keySequence(mainWindow, "Ctrl+K, D")
    acceptQMessageBox(mainWindow, "do you want to run")

    readTextFile(commandsScratchFile, wait=True, timeout=TIMEOUT)
    output = readTextFile(commandsScratchFile).strip()
    assert re.search(locHead.hash7, output)


@pytest.mark.parametrize("hostileFileName", [
    "`touch gotcha`",
    "$(touch gotcha)"
])
def testUserCommandHostileTokenSubstitution(tempDir, mainWindow, commandsScratchFile, hostileFileName):
    """Make sure a hostile repo cannot inject a malicious command into the
    terminal kicker script via User Command token substitution."""

    wd = unpackRepo(tempDir)
    writeFile(f"{wd}/{hostileFileName}", "hello")
    mainWindow.openRepo(wd)
    QTest.qWait(0)

    triggerMenuAction(mainWindow.menuBar(), "commands/file path")
    acceptQMessageBox(mainWindow, "do you want to run")

    output = readTextFile(commandsScratchFile, wait=True, timeout=TIMEOUT).strip()
    assert output == hostileFileName
    assert not Path(f"{wd}/gotcha").exists()


def testUserCommandAutoClosePrefixes():
    commands = list(UserCommand.parseCommandBlock(textwrap.dedent("""\
        echo plain
        ? echo confirm
        !echo immediate1
        ! echo immediate2
        !0 echo zero
        !3 echo three1
        !3echo three2
        !10 echo ten
          !5  echo indented
        ?! echo both1
        !? echo both2
        ?!3 echo both3
        !3? echo both4
        ? !3 echo both5 # Title &5
        !3 ? echo both6
        echo !3 ? keep mid-command
        !3 # bare prefix with comment only
    """)))

    expected = [
        ("echo plain", False, None),
        ("echo confirm", True, None),
        ("echo immediate1", False, 0),
        ("echo immediate2", False, 0),
        ("echo zero", False, 0),
        ("echo three1", False, 3),
        ("echo three2", False, 3),
        ("echo ten", False, 10),
        ("echo indented", False, 5),
        ("echo both1", True, 0),
        ("echo both2", True, 0),
        ("echo both3", True, 3),
        ("echo both4", True, 3),
        ("echo both5", True, 3),
        ("echo both6", True, 3),
        ("echo !3 ? keep mid-command", False, None),
    ]

    assert [(c.command, c.alwaysConfirm, c.autoCloseTimeout) for c in commands] == expected
    assert commands[13].userTitle == "Title &5"
    assert commands[13].menuTitle() == "Title &5\u2026"
    assert commands[2].menuTitle().removesuffix("\u2026") == "echo immediate1"
    assert commands[2].menuToolTip() == "echo immediate1"


@pytest.mark.skipif(WINDOWS, reason="bash termcmd.sh test")
def testUserCommandTerminalScriptAutoClose(tempDir, mainWindow):
    wd = unpackRepo(tempDir)

    scriptDefault = Path(ToolCommands.makeTerminalScript(wd, ["true"])).read_text("utf-8")
    assert "_GF_AUTOCLOSE=-1\n" in scriptDefault
    assert "_GF_TIMEOUTPROMPT='Press any key to continue in the shell'\n" in scriptDefault

    scriptZero = Path(ToolCommands.makeTerminalScript(wd, ["true"], autoCloseTimeout=0)).read_text("utf-8")
    assert "_GF_AUTOCLOSE=0\n" in scriptZero

    scriptThree = Path(ToolCommands.makeTerminalScript(wd, ["true"], autoCloseTimeout=3)).read_text("utf-8")
    assert "_GF_AUTOCLOSE=3\n" in scriptThree

    shellStub = Path(tempDir.name) / "shell_stub.sh"
    shellStub.write_text("#!/usr/bin/env bash\necho ENTERED_SHELL\n", "utf-8")
    shellStub.chmod(0o755)
    termcmdPath = Path(qTempDir()) / "termcmd.sh"

    def runTermcmd(command: str, autoClose: int, stdinData: str | None = None):
        launcher = Path(tempDir.name) / f"launch_{abs(hash((command, autoClose, stdinData))):x}.sh"
        launcher.write_text(textwrap.dedent(f"""\
            #!/usr/bin/env bash
            _GF_COMMAND={shlex.quote(command)}
            _GF_APPNAME='GitFourchette'
            _GF_YKEY='y'
            _GF_NKEY='n'
            _GF_EXITMESSAGE='Command exited with code:'
            _GF_KEYPROMPT='Continue in a shell? [Y/n]'
            _GF_TIMEOUTPROMPT='Press any key to continue in the shell'
            _GF_AUTOCLOSE={autoClose}
            _GF_WORKDIR={shlex.quote(wd)}
            _GF_TESTMODE=0
            source {shlex.quote(str(termcmdPath))}
        """), "utf-8")
        launcher.chmod(0o755)
        env = os.environ.copy()
        env["SHELL"] = str(shellStub)
        proc = subprocess.Popen(
            ["bash", str(launcher)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
        )
        if stdinData is not None:
            proc.stdin.write(stdinData)
            proc.stdin.flush()
        returncode = proc.wait(timeout=5)
        proc.stdin.close()
        output = proc.stdout.read()
        proc.stdout.close()
        return returncode, output

    # ! (0s) with exit code 0: closes immediately without prompt or shell
    rc, out = runTermcmd("true", 0)
    assert rc == 0
    assert "Continue in a shell?" not in out
    assert "Press any key" not in out
    assert "ENTERED_SHELL" not in out

    # ! (0s) with exit code 1: falls back to "Continue in a shell?"
    rc, out = runTermcmd("false", 0, "n")
    assert "Continue in a shell?" in out
    assert "ENTERED_SHELL" not in out
    rc, out = runTermcmd("false", 0, "y")
    assert "Continue in a shell?" in out
    assert "ENTERED_SHELL" in out

    # !1 (1s) with exit code 0 and no input: shows timed prompt and closes after timeout
    rc, out = runTermcmd("true", 1)
    assert rc == 0
    assert "Press any key to continue in the shell" in out
    assert "Continue in a shell?" not in out
    assert "ENTERED_SHELL" not in out

    # !1 (1s) with exit code 0 and a key press: enters shell
    rc, out = runTermcmd("true", 1, "a")
    assert rc == 0
    assert "Press any key to continue in the shell" in out
    assert "ENTERED_SHELL" in out

    # !1 (1s) with exit code 0 and Enter: enters shell
    rc, out = runTermcmd("true", 1, "\n")
    assert rc == 0
    assert "ENTERED_SHELL" in out

    # !1 (1s) with exit code 0 and Esc: closes immediately without shell
    rc, out = runTermcmd("true", 1, "\x1b")
    assert rc == 0
    assert "Press any key to continue in the shell" in out
    assert "ENTERED_SHELL" not in out

    # !1 (1s) with exit code 1: falls back to "Continue in a shell?"
    rc, out = runTermcmd("false", 1, "n")
    assert "Continue in a shell?" in out
    assert "Press any key" not in out
    assert "ENTERED_SHELL" not in out
    rc, out = runTermcmd("false", 1, "y")
    assert "Continue in a shell?" in out
    assert "ENTERED_SHELL" in out
