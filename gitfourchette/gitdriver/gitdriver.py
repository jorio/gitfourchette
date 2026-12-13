# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

from __future__ import annotations

import html
import io
import logging
import os
import re
import shlex
import signal
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path
from typing import ClassVar

from gitfourchette import settings
from gitfourchette.exttools.toolcommands import ToolCommands
from gitfourchette.gitdriver.gitdelta import GitDelta, GitStatus
from gitfourchette.gitdriver.gitdeltafile import GitDeltaSource
from gitfourchette.gitdriver.lfspointer import LfsObjectCacheMissingError
from gitfourchette.gitdriver.parsers import parseGitStatus, parseGitDiffRawZ
from gitfourchette.porcelain import versiontuple, Oid, EMPTYTREE_OID
from gitfourchette.qt import *
from gitfourchette.settings import WhitespaceMode

logger = logging.getLogger(__name__)


def argsIf(condition: bool, *args: str) -> tuple[str, ...]:
    if condition:
        return args
    else:
        return ()


class VanillaFetchStatusFlag(StrEnum):
    FastForward = " "
    ForcedUpdate = "+"
    PrunedRef = "-"
    TagUpdate = "t"
    NewRef = "*"
    Rejected = "!"
    UpToDate = "="


class GitDriver(QProcess):
    # Until the app applies the prefs (e.g. while pytest evaluates skipif conditions), use the default git path
    _commandStem            : ClassVar[list[str]] = ToolCommands.splitCommandTokens(settings.prefs.gitPath)
    _cachedGitVersionValid  : ClassVar[bool] = False
    _cachedGitVersion       : ClassVar[str] = ""
    _cachedGitVersionTuple  : ClassVar[tuple[int, ...]] = (0,)
    _cachedLfsVersionValid  : ClassVar[bool] = False
    _cachedLfsVersion       : ClassVar[str] = ""

    progressMessage = Signal(str)
    progressFraction = Signal(int, int)

    @classmethod
    def runSync(
            cls,
            *args: str,
            directory: str = "",
            strict: bool = False
    ):
        return ToolCommands.runSync(*cls.commandTokens(*args), directory=directory, strict=strict)

    @classmethod
    def commandTokens(cls, *args: str) -> list[str]:
        """
        Command line that runs `git <args>` with the configured Git program,
        before any Flatpak wrapping. With Git <= 2.45, "git config" subcommands
        are translated to the older syntax.
        """
        tokens = list(args)

        # Patch "git config" commands for the older syntax of git <= 2.45
        if tokens[0] == "config" and not cls.supportsConfigSubcommands():  # pragma: no cover
            if tokens[1] == "get" and {"--all", "--show-names", "--regexp"} <= set(tokens):
                # git <= 2.45 only has the old syntax "--get-regexp" for "get --all --show-names --regexp"
                # (man git-config, DEPRECATED MODES)
                tokens = [t for t in tokens if t not in ["--all", "--show-names", "--regexp"]]
                tokens[1] = "--get-regexp"
            elif tokens[1:3] == ["get", "--all"]:
                tokens[1:3] = ["--get-all"]
            elif tokens[1:3] == ["set", "--all"]:
                tokens[1:3] = ["--replace-all"]
            elif tokens[1:3] == ["unset", "--all"]:
                tokens[1:3] = ["--unset-all"]
            elif tokens[1] in ["get", "set"]:
                tokens.pop(1)
            elif tokens[1] in ["unset", "edit", "rename-section", "remove-section", "list"]:
                tokens[1] = f"--{tokens[1]}"
            else:
                raise NotImplementedError(f"unsupported git config subcommand {tokens[1]}")

        return cls._commandStem + tokens

    @classmethod
    def setGitPath(cls, gitPath: str):
        cls._commandStem = ToolCommands.splitCommandTokens(gitPath)
        cls._cachedGitVersionValid = False

    @classmethod
    def _cacheGitVersion(cls, rawVersionText: str = ""):
        if cls._cachedGitVersionValid:
            return

        if not rawVersionText:
            rawVersionText = cls.runSync("version")
        text = rawVersionText.removeprefix("git version").strip()

        try:
            numberStr = text.split(maxsplit=1)[0]
        except IndexError:
            numberStr = "0"

        cls._cachedGitVersionValid = True
        cls._cachedGitVersion = text
        cls._cachedGitVersionTuple = versiontuple(numberStr)

    @classmethod
    def gitVersion(cls) -> str:
        cls._cacheGitVersion()
        return cls._cachedGitVersion

    @classmethod
    def gitVersionTuple(cls) -> tuple[int, ...]:
        cls._cacheGitVersion()
        return cls._cachedGitVersionTuple

    @classmethod
    def _cacheLfsVersion(cls):
        if cls._cachedLfsVersionValid:
            return

        # strict=False because it doesn't have to be installed
        rawVersionText = cls.runSync("lfs", "version", strict=False)
        text = rawVersionText.removeprefix("git-lfs/").strip()
        text = text.split(' ', 1)[0]

        cls._cachedLfsVersion = text
        cls._cachedLfsVersionValid = True

    @classmethod
    def lfsVersion(cls) -> str:
        cls._cacheLfsVersion()
        return cls._cachedLfsVersion

    @classmethod
    def supportsFetchPorcelain(cls) -> bool:
        # fetch --porcelain is only available since git 2.41 (June 2023)
        # Ubuntu 22.04 LTS ships with git 2.34.1.
        # Debian 12 and macOS 15 ship with git 2.39.5.
        return cls.gitVersionTuple() >= (2, 41)

    @classmethod
    def supportsDashDashBeforePositionalArgs(cls) -> bool:
        """
        True if git commands that ONLY take positional arguments (no switches)
        will accept a double dash before the argument list.
        Example: 'git remote remove -- <name>'
        (Note: Commands that accept switches always accept '--')
        """
        # Note: I haven't bothered bisecting the exact version of git that
        # introduced support for this. It appeared somewhere between 2.34 and
        # 2.39 (the next version above 2.34 that I easily had access to).
        return cls.gitVersionTuple() >= (2, 39)

    @classmethod
    def supportsConfigSubcommands(cls) -> bool:
        """
        git config's subcommand syntax (list, get, set, unset, edit, etc.)
        appeared in git 2.46.0 (July 2024).
        Reference for older syntax: https://git-scm.com/docs/git-config/2.45.3
        """
        return cls.gitVersionTuple() >= (2, 46)

    @classmethod
    def supportsMergeFileObjectId(cls) -> bool:
        """
        merge-tree --object-id appeared in git 2.43.0 (November 2023)
        Source: look for "merge-file" in https://gitlab.com/git-scm/git/-/blob/HEAD/Documentation/RelNotes/2.43.0.adoc
        """
        return cls.gitVersionTuple() >= (2, 43)

    @classmethod
    def parseTable(cls, pattern: str, stdout: str, linesep="\n", strict=True) -> list:
        table = []

        stdout = stdout.removesuffix(linesep)

        for line in stdout.split(linesep):
            match = re.match(pattern, line)

            if match is None:
                if strict:
                    raise ValueError("table line does not match pattern: " + line)
                else:
                    continue

            table.append(match.groups())

        return table

    def __init__(self, *args: str, parent: QObject | None = None):
        super().__init__(parent)

        self.setObjectName("GitDriver")

        tokens = self.commandTokens(*args)
        self.setProgram(tokens[0])
        self.setArguments(tokens[1:])

        self.readyReadStandardError.connect(self._onReadyReadStandardError)
        self._stderrScrollback = io.BytesIO()
        self._stdout: str | None = None

    def stdoutTable(self, pattern: str, linesep="\n", strict=True) -> list:
        stdout = self.stdoutScrollback()
        return self.parseTable(pattern, stdout, linesep, strict)

    def stdoutTableNumstatZ(self, strict=True) -> list[tuple[str, str, str]]:
        pattern = r"^(-|\d+)\t(-|\d+)\t(.+)$"
        stdout = self.stdoutScrollback()
        return self.parseTable(pattern, stdout, "\0", strict)

    @classmethod
    def parseProgress(cls, stderr: bytes | str) -> tuple[str, int, int]:
        text = ""
        num = -1
        denom = -1

        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        lines = stderr.splitlines()

        if lines:
            # Report last line
            text = lines[-1]

            # Look for a fraction, e.g. "(50/1000)"
            for line in lines:
                fractionMatch = re.search(r"\((\d+)/(\d+)\)", line)
                if fractionMatch:
                    num = int(fractionMatch.group(1))
                    denom = int(fractionMatch.group(2))

        return text, num, denom

    @classmethod
    def reformatHintText(cls, stderr: str):
        previousTag = ""
        parts: list[str] = []

        for stderrLine in stderr.splitlines():
            try:
                tag, text = stderrLine.split(":", 1)
                tag = html.escape(tag)
                text = html.escape(text)
            except ValueError:
                tag, text = "", stderrLine

            if tag != previousTag:
                if parts:
                    parts.append("<br>")
                if tag:
                    parts.append(f"<b>{tag}:</b>")

            parts.append(text)
            previousTag = tag

        return "".join(parts)

    def _onReadyReadStandardError(self):
        raw = self.readAllStandardError().data()
        self._stderrScrollback.write(raw)

        text, num, denom = GitDriver.parseProgress(raw)
        if text:
            self.progressMessage.emit(text)
        if num >= 0 and denom >= 0:
            self.progressFraction.emit(num, denom)

    def stderrScrollback(self) -> str:
        return '\n'.join(
            line.rstrip().decode("utf-8", errors="replace")
            for line in self._stderrScrollback.getvalue().splitlines(keepends=True)
            if not line.endswith(b"\r")
        )

    def stdoutScrollback(self) -> str:
        if self._stdout is None:
            self._stdout = self.readAllStandardOutput().data().decode("utf-8", errors="replace")
        return self._stdout

    def readPostCommitInfo(self) -> tuple[str, str]:
        # [master 123abc]
        # [master (root-commit) 123abc]
        # [detached HEAD 123abc]
        stdout = self.stdoutScrollback()
        match = re.match(r"^\[(.+)\s+([\da-f]+)]", stdout, re.IGNORECASE)
        if not match:
            raise ValueError("couldn't parse post-commit stdout: " + stdout.splitlines()[0])
        branchName = match.group(1)
        commitHash = match.group(2)
        return branchName, commitHash

    def readFetchPorcelainUpdatedRefs(self) -> dict[str, tuple[str, Oid, Oid]]:
        """
        Read a table of updated refs from the output of "git fetch --porcelain".
        Requires git 2.41.
        """
        assert self.supportsFetchPorcelain(), "did you forget to gate this call with GitDriver.supportsFetchPorcelain()?"

        table = self.stdoutTable(r"^(.) ([\da-f]+) ([\da-f]+) (.+)$", strict=False)

        return {
            localRef: (flag, Oid(hex=oldHex), Oid(hex=newHex))
            for flag, oldHex, newHex, localRef in table
        }

    def readStatusPorcelainV2Z(self, sourceCommit: Oid | None) -> tuple[int, list[GitDelta], list[GitDelta]]:
        stdout = self.stdoutScrollback()
        parser = parseGitStatus(stdout, self.workingDirectory())
        stagedDeltas = []
        unstagedDeltas = []
        numEntries = 0
        for staged, unstaged in parser:
            numEntries += 1
            if staged is not None:
                staged.old.sourceCommit = sourceCommit
                stagedDeltas.append(staged)
            if unstaged is not None:
                unstagedDeltas.append(unstaged)
        return numEntries, stagedDeltas, unstagedDeltas

    @classmethod
    def buildDiffRawCommand(cls, delta: tuple[Oid | None, Oid | None]) -> list[str]:
        assert isinstance(delta, tuple)
        a, b = delta
        a = a if a is not None else EMPTYTREE_OID
        b = b if b is not None else EMPTYTREE_OID

        return [
            "-c", "core.abbrev=no",
            "diff", "--raw", "-z",
            str(a),
            str(b),
        ]

    def readDiffRawZ(self) -> list[GitDelta]:
        stdout = self.stdoutScrollback()
        deltas = list(parseGitDiffRawZ(stdout))
        return deltas

    def readLines(self) -> list[str]:
        return self.stdoutScrollback().strip().split()

    @staticmethod
    def diffFormattingArgs() -> list[str]:
        """
        Extra `git diff` arguments for line-ending / whitespace handling.
        Only applied when generating patches for on-screen display so exports,
        revert, and trash backups stay exact.
        """
        m = settings.prefs.whitespaceMode
        if m == WhitespaceMode.Strict:
            return []
        if m == WhitespaceMode.IgnoreChange:
            return ["--ignore-space-change"]
        if m == WhitespaceMode.IgnoreAll:
            return ["--ignore-all-space"]
        if m == WhitespaceMode.IgnoreCrAtEol:
            return ["--ignore-cr-at-eol"]
        raise NotImplementedError(f"unsupported WhitespaceMode {m}")

    @staticmethod
    def commitArg(oid: Oid) -> str:
        """
        A commit as a revision argument that no ref can shadow. Some commands
        (git branch, git checkout --detach, git restore --source) take a ref
        named like a full hash over the hash itself.
        """
        return f"{oid}^{{commit}}"

    @staticmethod
    def literalPathspecs(paths: Iterable[str]) -> list[str]:
        """ Pathspecs that git matches as-is, not as globs. """
        # With GIT_LITERAL_PATHSPECS=1 in the user's environment, git already takes paths as-is
        # and would read ":(literal)" as part of the name. (Not --literal-pathspecs: hooks inherit it.)
        if os.environ.get("GIT_LITERAL_PATHSPECS", "").strip().lower() not in ("", "0", "false", "no", "off"):
            return list(paths)
        return [":(literal)" + path for path in paths]

    @classmethod
    def buildDiffCommand(
            cls,
            delta: GitDelta | tuple[Oid | None, Oid | None] | None,
            binary=True,
            forDisplay: bool = False,
    ) -> list[str]:
        tokens = [
            "-c", "core.abbrev=no",
            "-c", f"diff.context={settings.prefs.contextLines}",
            "diff",
            *argsIf(forDisplay, *cls.diffFormattingArgs()),
            *argsIf(binary, "--binary"),
        ]

        if isinstance(delta, GitDelta):
            if delta.source == GitDeltaSource.Index:
                tokens.append("--staged")
            elif delta.source == GitDeltaSource.Commit:
                # Append treeishes being compared
                assert delta.new.sourceCommit
                compareB = delta.new.sourceCommit
                compareA = delta.old.sourceCommit or EMPTYTREE_OID  # emptytree if root commit
                tokens += [str(compareA), str(compareB)]

            # Append paths
            if delta.status == GitStatus.Untracked:  # untracked, compare to nothing
                # --no-index is mandatory on Windows here.
                # With --no-index, diff takes straight paths, not pathspecs, so don't use literalPathspecs.
                tokens += ["--no-index", "--", "/dev/null", delta.new.path]
            elif delta.old.path != delta.new.path:
                tokens += ["--", *cls.literalPathspecs([delta.old.path, delta.new.path])]
            else:
                tokens += ["--", *cls.literalPathspecs([delta.new.path])]

        elif isinstance(delta, tuple):
            a, b = delta
            a = a if a is not None else EMPTYTREE_OID
            b = b if b is not None else EMPTYTREE_OID
            tokens.append(str(a))
            tokens.append(str(b))

        else:
            assert delta is None  # type: ignore[unreachable]

        return tokens

    @classmethod
    def buildDiffCommandLFS(cls, delta: GitDelta) -> list[str]:
        # Check that both LFS object paths are available
        missing = [
            p for p in (delta.old.lfs, delta.new.lfs)
            if p.objectPath != "/dev/null" and not Path(p.objectPath).exists()
        ]
        if missing:
            raise LfsObjectCacheMissingError(*missing)

        # Empty --git-dir argument: Prevent loading LFS attributes from the repo
        # to get a raw diff, not a diff of LFS pointers.
        tokens = [
            "--git-dir=",
            "-c", "core.abbrev=no",
            "-c", f"diff.context={settings.prefs.contextLines}",
            "diff",
            *cls.diffFormattingArgs(),
            "--no-index", "--",
            delta.old.lfs.objectPath,
            delta.new.lfs.objectPath,
        ]

        return tokens

    def formatExitCode(self) -> str:
        code = self.exitCode()

        if WINDOWS:
            code32 = code & 0xFFFFFFFF
            if code32 == 0xC000013A:
                return f"SIGTERM equivalent (0x{code32:08X})"
            elif code32 == 0xF291:
                return f"SIGKILL equivalent (0x{code32:08X})"
            else:
                return f"{code}"

        if FLATPAK and code > 129 and self.program() == "flatpak-spawn":
            # flatpak-spawn may shift SIG numbers by 128
            # (for example: 143-128=15, a.k.a. SIGTERM).
            # 129 is git's usage error (e.g. an option the host's git lacks), not SIGHUP.
            codeForName = code - 128
        elif self.exitStatus() == QProcess.ExitStatus.CrashExit:
            # Qt reports the signal number as the exit code of a killed process
            codeForName = code
        else:
            # A regular exit code, even if it matches a signal number (e.g. git's 1 isn't SIGHUP)
            return f"{code}"

        try:
            s = signal.Signals(codeForName)
            return f"{code} ({s.name})"
        except ValueError:
            pass

        return f"{code}"

    def formatCommandLine(self):
        return shlex.join([self.program()] + self.arguments())

    def htmlErrorText(self, subtitle: str = "", reformatHintText=False) -> str:
        from gitfourchette.localization import _
        from gitfourchette.toolbox import escape

        stderr = self.stderrScrollback().strip()
        if reformatHintText:
            stderr = self.reformatHintText(stderr)
        elif stderr:
            stderr = "<pre style='white-space: pre-wrap;'>" + escape(stderr)

        if subtitle:
            subtitle = f"<p>{subtitle}</p>"

        exitText = self.formatExitCode()
        if self.exitCode() == 0:
            exitText = f"<b><add>{exitText}</b></add>"
        else:
            exitText = f"<b><del>{exitText}</b></del>"

        return "".join([
            "<html style='white-space: pre-wrap;'>",
            settings.prefs.addDelColorsStyleTag(),
            "<p>",
            _("Git command exited with code {0}.", exitText),
            "</p>",
            subtitle,
            "<small>",
            stderr,
            "</html>"
        ])
