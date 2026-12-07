# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

from __future__ import annotations

import dataclasses
import enum
import re
import traceback
from pathlib import Path

from gitfourchette import settings
from gitfourchette.appconsts import *
from gitfourchette.localization import _, _p
from gitfourchette.nav import NavContext
from gitfourchette.porcelain import RefPrefix, split_remote_branch_shorthand
from gitfourchette.sidebar.sidebarmodel import SidebarItem
from gitfourchette.toolbox import escamp
from gitfourchette.exttools.toolcommands import ToolCommands

if TYPE_CHECKING:
    from gitfourchette.repowidget import RepoWidget


@dataclasses.dataclass
class UserCommand:
    LeaderKey = "Ctrl+K"
    AcceleratorPattern = re.compile(r"(?<![^&]&)&([^&])")
    SeparatorDash = "-"
    AlwaysConfirmPrefix = "?"
    AutoClosePrefix = "!"
    PrefixPattern = re.compile(
        rf"(?P<q1>{re.escape(AlwaysConfirmPrefix)})(?:\s*(?P<b1>{re.escape(AutoClosePrefix)}(?P<n1>\d*)))?"
        r"|"
        rf"(?P<b2>{re.escape(AutoClosePrefix)}(?P<n2>\d*))(?:\s*(?P<q2>{re.escape(AlwaysConfirmPrefix)}))?"
    )

    class Token(enum.StrEnum):
        Commit          = "$COMMIT"
        File            = "$FILE"
        FileAbs         = "$FILEABS"
        FileDir         = "$FILEDIR"
        FileDirAbs      = "$FILEDIRABS"
        Head            = "$HEAD"
        HeadBranch      = "$HEADBRANCH"
        HeadUpstream    = "$HEADUPSTREAM"
        Ref             = "$REF"
        Remote          = "$REMOTE"
        Workdir         = "$WORKDIR"

    class MultiTokenError(ValueError):
        tokenErrors: dict[str, Exception]

        def __init__(self, errors):
            self.tokenErrors = errors

    command: str
    userTitle: str = ""
    placeholderTokens: set[str] = dataclasses.field(default_factory=set)
    isSeparator: bool = False
    shortcut: str = ""
    alwaysConfirm: bool = False
    autoCloseTimeout: int | None = None

    def menuTitle(self) -> str:
        if not self.userTitle:
            title = escamp(self.command)
        else:
            # Don't escamp the user-defined title!
            # Let them define their own accelerator keys.
            title = self.userTitle

        # Qt interprets tabs as separators for keyboard shortcuts.
        # QTextEdit may insert tabs in commands, so override those.
        title = title.replace('\t', ' ')

        if self.alwaysConfirm or settings.prefs.confirmCommands:
            title += "\u2026"  # Add ellipsis character

        return title

    def menuToolTip(self) -> str:
        return self.command if not self.userTitle else ""

    def matchesContext(self, tokenSet: set[str]):
        if self.isSeparator:
            return False
        return any(t in tokenSet for t in self.placeholderTokens)

    def compile(self, context: RepoWidget) -> list[str]:
        tokens = ToolCommands.splitCommandTokens(self.command)
        placeholders = set(ToolCommands.findPlaceholderTokens(tokens))

        replacements = {}
        errors = {}
        for token in placeholders:
            assert token.startswith("$")
            try:
                try:
                    internalIdentifier = UserCommand.Token(token)
                except ValueError as unknownTokenError:
                    raise KeyError(_("Unknown placeholder token")) from unknownTokenError
                callback = getattr(self, f"eval{internalIdentifier.name}")
                replacements[token] = callback(context)
            except Exception as exc:
                errors[token] = exc
                traceback.print_exc()

        if errors:
            raise UserCommand.MultiTokenError(errors)

        tokens = ToolCommands.injectReplacements(tokens, replacements)
        return tokens

    @classmethod
    def evalWorkdir(cls, context: RepoWidget):
        repo = context.repo
        return repo.workdir

    @classmethod
    def evalCommit(cls, context: RepoWidget) -> str:
        repo = context.repo
        locator = context.navLocator

        if locator.context != NavContext.COMMITTED:
            raise ValueError(_("A commit must be selected in the history"))
        commit = repo[locator.commit]
        return str(commit.short_id)

    @classmethod
    def evalHead(cls, context: RepoWidget) -> str:
        repo = context.repo

        if repo.head_is_unborn:
            raise ValueError(_("HEAD cannot be unborn"))
        commit = repo.head_commit
        return str(commit.short_id)

    @classmethod
    def evalRef(cls, context: RepoWidget) -> str:
        sidebarNode = context.sidebar.selectedNode()

        refKinds = {
            SidebarItem.LocalBranch,
            SidebarItem.RemoteBranch,
            SidebarItem.Tag,
        }

        if sidebarNode.kind not in refKinds:
            raise ValueError(_("A ref (local branch, remote branch, or tag) must be selected in the sidebar"))
        return sidebarNode.data

    @classmethod
    def evalHeadBranch(cls, context: RepoWidget) -> str:
        repo = context.repo
        if repo.head_is_unborn or repo.head_is_detached:
            raise ValueError(_("HEAD cannot be unborn or detached"))
        return repo.head_branch_fullname

    @classmethod
    def evalHeadUpstream(cls, context: RepoWidget) -> str:
        repo = context.repo
        if repo.head_is_unborn or repo.head_is_detached:
            raise ValueError(_("HEAD cannot be unborn or detached"))
        branch = repo.branches.local[repo.head_branch_shorthand]
        try:
            return branch.upstream_name
        except KeyError as exc:
            raise ValueError(_("Current branch has no upstream")) from exc

    @classmethod
    def evalFile(cls, context: RepoWidget) -> str:
        locator = context.navLocator
        if not locator.path:
            raise ValueError(_("A file must be selected"))
        return locator.path

    @classmethod
    def evalFileAbs(cls, context: RepoWidget) -> str:
        repo = context.repo
        return repo.in_workdir(cls.evalFile(context))

    @classmethod
    def evalFileDir(cls, context: RepoWidget) -> str:
        path = Path(cls.evalFile(context))
        return path.parent.as_posix()

    @classmethod
    def evalFileDirAbs(cls, context: RepoWidget) -> str:
        path = Path(cls.evalFileAbs(context))
        return path.parent.as_posix()

    @classmethod
    def evalRemote(cls, context: RepoWidget) -> str:
        node = context.sidebar.selectedNode()
        if node.kind == SidebarItem.Remote:
            return node.data
        elif node.kind == SidebarItem.RemoteBranch:
            _prefix, shorthand = RefPrefix.split(node.data)
            remoteName, _branch = split_remote_branch_shorthand(shorthand)
            return remoteName
        raise ValueError(_("A remote or a remote branch must be selected"))

    @staticmethod
    def tokenHelpTable():
        Token = UserCommand.Token
        relSuffix = " " + _p("relative path", "(relative)")
        absSuffix = " " + _p("absolute path", "(absolute)")
        return {
            Token.Commit        : _("Hash of the selected commit in the history"),
            Token.File          : _("Path to the selected file") + relSuffix,
            Token.FileAbs       : _("Path to the selected file") + absSuffix,
            Token.FileDir       : _("Path to the selected file’s parent directory") + relSuffix,
            Token.FileDirAbs    : _("Path to the selected file’s parent directory") + absSuffix,
            Token.Head          : _("Hash of the HEAD commit"),
            Token.HeadBranch    : _("Ref name of the HEAD branch"),
            Token.HeadUpstream  : _("Ref name of the HEAD branch’s upstream"),
            Token.Ref           : _("Name of the selected ref in the sidebar (local branches, remote branches, tags)"),
            Token.Remote        : _("Name of the selected remote in the sidebar"),
            Token.Workdir       : _("Path to the repository’s working directory") + absSuffix,
        }

    @classmethod
    def parsePrefixes(cls, command: str) -> tuple[str, bool, int | None]:
        alwaysConfirm = False
        autoCloseTimeout: int | None = None

        match = cls.PrefixPattern.match(command)
        if match:
            alwaysConfirm = bool(match.group("q1") or match.group("q2"))
            if match.group("b1") is not None or match.group("b2") is not None:
                digits = match.group("n1") if match.group("b1") is not None else match.group("n2")
                autoCloseTimeout = int(digits) if digits else 0
            command = command[match.end():].lstrip()

        return command, alwaysConfirm, autoCloseTimeout

    @classmethod
    def parseCommandBlock(cls, commandBlock: str):
        for line in commandBlock.splitlines(keepends=False):
            split = line.split("#", 1)

            if len(split) == 1:
                command = line
                comment = ""
            else:
                command, comment = split

            command = command.strip()
            comment = comment.strip()

            if not command:
                # If the comment is all dashes, that's a separator
                if comment and comment == cls.SeparatorDash * len(comment):
                    yield UserCommand("", isSeparator=True)
                continue

            # Parse command modifiers (?, !, !N)
            command, alwaysConfirm, autoCloseTimeout = cls.parsePrefixes(command)
            if not command:
                continue

            # Find placeholder tokens
            tokens = ToolCommands.splitCommandTokens(command)
            placeholders = set(ToolCommands.findPlaceholderTokens(tokens))

            # Find accelerator key and derive shortcut from it
            accelMatch = UserCommand.AcceleratorPattern.search(comment)
            if accelMatch:
                accelKey = accelMatch.group(1)
                shortcut = f"{cls.LeaderKey}, {accelKey}"
            else:
                shortcut = ""

            yield UserCommand(
                command=command,
                userTitle=comment,
                placeholderTokens=placeholders,
                shortcut=shortcut,
                alwaysConfirm=alwaysConfirm,
                autoCloseTimeout=autoCloseTimeout)
