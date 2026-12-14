# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

from gitfourchette.forms.brandeddialog import convertToBrandedDialog
from gitfourchette.forms.ui_newbranchdialog import Ui_NewBranchDialog
from gitfourchette.localization import *
from gitfourchette.porcelain import RefPrefix
from gitfourchette.qt import *
from gitfourchette.toolbox import *


class NewBranchDialog(QDialog):
    def __init__(
            self,
            initialName: str,
            target: str,
            targetSubtitle: str,
            upstreams: list[str],
            reservedNames: list[str],
            allowSwitching: bool,
            showSubmoduleControls: bool,
            parent=None):

        super().__init__(parent)

        self.ui = Ui_NewBranchDialog()
        self.ui.setupUi(self)

        self.ui.nameEdit.setText(initialName)
        self.acceptButton.setText(_("&Create"))

        for upstreamRef in upstreams:  # Show the short name, keep the refname as item data
            self.ui.upstreamComboBox.addItem(RefPrefix.split(upstreamRef)[1], upstreamRef)

        # hack to trickle down initial 'toggled' signal to combobox
        self.ui.upstreamCheckBox.setChecked(True)
        self.ui.upstreamCheckBox.setChecked(False)

        if not upstreams:
            self.ui.upstreamCheckBox.setChecked(False)
            self.ui.upstreamCheckBox.setVisible(False)
            self.ui.upstreamComboBox.setVisible(False)

        if not allowSwitching:
            switchCheckBox = self.ui.switchToBranchCheckBox
            switchCheckBox.setEnabled(False)
            switchCheckBox.setChecked(False)
            switchCheckBox.setText(switchCheckBox.text() + "\n" + _("(blocked by conflicts)"))
            self.ui.recurseSubmodulesCheckBox.setChecked(False)

        if not showSubmoduleControls:
            self.ui.recurseSubmodulesCheckBox.setChecked(False)
            self.ui.recurseSubmodulesCheckBox.setVisible(False)

        nameTaken = _("This name is already taken by another local branch.")
        validator = ValidatorMultiplexer(self)
        validator.setGatedWidgets(self.acceptButton)
        validator.connectInput(self.ui.nameEdit, lambda name: nameValidationMessage(name, reservedNames, nameTaken))
        validator.run()

        convertToBrandedDialog(self, _("New branch"),
                               _("Commit at tip:") + " " + target + "\n" + tquo(targetSubtitle))

        self.ui.nameEdit.setFocus()
        self.ui.nameEdit.selectAll()
        self.ui.nameEdit.setValidator(ReplaceSpacesWithDashes())
        self.preSelectLeaf(self.ui.nameEdit)

        packDialog(self, lockHeight=True)

    @property
    def acceptButton(self):
        return self.ui.buttonBox.button(QDialogButtonBox.StandardButton.Ok)

    @staticmethod
    def preSelectLeaf(nameEdit: QLineEdit):
        """
        Pre-select leaf name (e.g. in "folder/leaf" select only "leaf")
        """
        text = nameEdit.text()
        try:
            afterSlash = text.rindex("/") + 1
            nameEdit.setSelection(afterSlash, len(text) - afterSlash)
        except ValueError:
            pass
