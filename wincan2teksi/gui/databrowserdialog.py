# encoding: utf-8
#
# #-----------------------------------------------------------
#
# QGIS wincan 2 TEKSI Plugin
# Copyright (C) 2016 Denis Rouzaud
#
# -----------------------------------------------------------
#
# licensed under the terms of GNU GPL 2
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along
# with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.
#
# ---------------------------------------------------------------------

import json
import re
import os
from collections import defaultdict
from datetime import datetime

from qgis.PyQt.QtCore import pyqtSlot, QCoreApplication, QUrl, QStandardPaths
from qgis.PyQt.QtGui import QAction, QDesktopServices
from qgis.PyQt.QtWidgets import QDialog, QGroupBox, QMenuBar, QMessageBox, QVBoxLayout
from qgis.PyQt.uic import loadUiType

from qgis.core import Qgis, QgsExpressionContextUtils, QgsProject, QgsFeature, QgsFeatureRequest
from qgis.gui import QgsGui, QgsAttributeEditorContext, QgisInterface, QgsMessageBar

from wincan2teksi.core.settings import Settings
from wincan2teksi.core.exceptions import W2TLayerNotFound
from wincan2teksi.core.fields import fits, set_attribute, truncated
from wincan2teksi.core.section import find_section, section_at_id
from wincan2teksi.core.vsacode import (
    damage_code_to_vl,
    damage_level_to_vl,
    damage_level_2_structure_condition,
    structure_condition_2_damage_level,
)
from wincan2teksi.core.layer_edit import edit
from wincan2teksi.core.objects.observation import vsa_video_counter
from wincan2teksi.core.read_data import WinCanData
from wincan2teksi.gui.logs_widget import LogsWidget
from wincan2teksi.gui.settings_dialog import SettingsDialog
from wincan2teksi.gui.undoimportdialog import UndoImportDialog

import logging

logger = logging.getLogger(__name__)

Ui_DataBrowserDialog, _ = loadUiType(
    os.path.join(os.path.dirname(__file__), "..", "ui", "databrowserdialog.ui")
)


class DataBrowserDialog(QDialog, Ui_DataBrowserDialog):
    def __init__(self, iface: QgisInterface, data: WinCanData, data_path=""):
        logger.debug(f"Initializing DataBrowserDialog with {len(data.projects)} project(s)")
        QDialog.__init__(self)
        self.setupUi(self)
        self.settings = Settings()
        self.projects = data.projects
        self.current_project_id = None
        self.channelNameEdit.setFocus()
        self.cancel = False

        self.data_path_line_edit.setRelativeStorage(
            self.data_path_line_edit.RelativeStorage.Absolute
        )
        self.data_path_line_edit.setStorageMode(self.data_path_line_edit.StorageMode.GetDirectory)

        self.data_path_line_edit.setFilePath(data_path)

        self.meta_file_widget.setDefaultRoot(data_path)
        self.meta_file_widget.setReadOnly(True)

        if data.meta_file:
            self.meta_file_widget.setFilePath(data.meta_file)

        self.pdf_path_widget.setDefaultRoot(data_path)
        if data.pdf_file:
            self.pdf_path_widget.setFilePath(data.pdf_file)

        if data.pdf_file and not any(
            s.pdf_page is not None for p in data.projects.values() for s in p.sections.values()
        ):
            try:
                import pypdf  # noqa: F401
            except ImportError:
                logger.warning(
                    self.tr("pypdf is not installed. PDF page matching is not available.")
                )

        self.messageBar_placeholder.setFixedHeight(60)
        self.message_bar = QgsMessageBar(self)
        self.message_bar.layout().setContentsMargins(2, 2, 2, 2)
        self.message_bar.layout().setSpacing(0)
        # Reduce padding on internal frame and label
        placeholder_layout = QVBoxLayout(self.messageBar_placeholder)
        placeholder_layout.setContentsMargins(0, 0, 0, 0)
        placeholder_layout.addWidget(self.message_bar)

        self.progressBar.setTextVisible(True)
        self.progressBar.hide()
        self.cancelButton.hide()

        self.relationWidgetWrapper = None
        maintenance_layer = QgsProject.instance().mapLayer(self.settings.maintenance_layer.value())
        if maintenance_layer is not None:
            organisation_layer_id = self.settings.organisation_layer.value()
            widget_config = {
                "Layer": organisation_layer_id,
                "Key": "obj_id",
                "Value": "identifier",
                "AllowNull": True,
                "OrderByValue": True,
            }
            editor_context = QgsAttributeEditorContext()
            editor_context.setVectorLayerTools(iface.vectorLayerTools())
            self.relationWidgetWrapper = QgsGui.editorWidgetRegistry().create(
                "ValueRelation",
                maintenance_layer,
                maintenance_layer.fields().indexFromName("fk_operating_company"),
                widget_config,
                self.operatingCompanyComboBox,
                self,
            )

        self.sectionWidget.finish_init(iface, self.projects)

        for project in self.projects.values():
            self.projectCombo.addItem(project.name, project.pk)

        # Logs widget
        self._logs_group_box = QGroupBox(self.tr("Logs"), self)
        self._logs_group_box.setLayout(QVBoxLayout())
        self._logs_widget = LogsWidget(self)
        self._logs_group_box.layout().addWidget(self._logs_widget)
        self.layout().addWidget(self._logs_group_box, 9, 0, 1, 3)
        self._logs_group_box.setVisible(self.settings.show_logs.value())

        menu_bar = QMenuBar(self)
        menu_bar.setNativeMenuBar(False)
        tools_menu = menu_bar.addMenu(self.tr("Tools"))
        tools_menu.addAction(self.tr("Settings..."), self._open_settings)
        tools_menu.addAction(self.tr("Undo import..."), self._open_undo_import)
        tools_menu.addAction(self.tr("Open import logs folder"), self._open_import_logs_folder)

        view_menu = menu_bar.addMenu(self.tr("View"))
        self._toggle_logs_action = QAction(self.tr("Show Logs"), self)
        self._toggle_logs_action.setCheckable(True)
        self._toggle_logs_action.setChecked(self.settings.show_logs.value())
        self._toggle_logs_action.triggered.connect(self._toggle_logs)
        view_menu.addAction(self._toggle_logs_action)

        self.layout().setMenuBar(menu_bar)

        self.channelNameEdit.setText("")
        # self.on_searchButton_clicked()

    @pyqtSlot(str)
    def on_channelNameEdit_textChanged(self, txt):
        if self.current_project_id is not None:
            self.projects[self.current_project_id].channel = txt

    @pyqtSlot(int)
    def on_projectCombo_currentIndexChanged(self, idx):
        self.current_project_id = self.projectCombo.itemData(idx)
        self.channelNameEdit.setText(self.projects[self.current_project_id].channel)
        self.sectionWidget.set_project_id(self.current_project_id)

    @pyqtSlot()
    def on_cancelButton_clicked(self):
        self.cancel = True

    @pyqtSlot()
    def on_searchButton_clicked(self):
        if self.current_project_id is None:
            return

        channel = self.projects[self.current_project_id].channel
        if channel:
            prefix = f"{channel}-"
            duplicated_sections = []
            for section in self.projects[self.current_project_id].sections.values():
                if (section.from_node and section.from_node.startswith(prefix)) or (
                    section.to_node and section.to_node.startswith(prefix)
                ):
                    duplicated_sections.append(f"  {section.from_node} → {section.to_node}")
            if duplicated_sections:
                details = "\n".join(duplicated_sections[:10])
                if len(duplicated_sections) > 10:
                    details += self.tr("\n  ... and {n} more").format(
                        n=len(duplicated_sections) - 10
                    )
                reply = QMessageBox.warning(
                    self,
                    self.tr("Possible duplicate channel prefix"),
                    self.tr(
                        "The channel name '{channel}' is already present in some"
                        " section node names. This will lead to searching for"
                        " '{channel}-{channel}-node' which will likely not find"
                        " any match.\n\n{details}\n\n"
                        "Do you want to continue anyway?"
                    ).format(channel=channel, details=details),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return

        self.sectionWidget.setEnabled(False)

        # init progress bar
        c = 0
        for project in self.projects.values():
            c += len(project.sections)
        self.progressBar.setMaximum(c)
        self.progressBar.setMinimum(0)
        self.progressBar.setValue(0)
        self.progressBar.setFormat(self.tr("Searching channels %v/%m"))
        self.progressBar.show()
        self.cancelButton.show()
        self.importButton.hide()
        self.cancel = False
        i = 0

        logger.info(f"Starting channel search (channel='{channel}', {c} sections)")

        # find sections
        for project in self.projects.values():
            if self.cancel:
                break
            # former cleanup to remove previous search results
            has_channel = False
            for section in project.sections.values():
                if (
                    section.teksi_channel_id_1 is not None
                    or section.teksi_channel_id_2 is not None
                    or section.teksi_channel_id_3 is not None
                ):
                    has_channel = True
            if has_channel:
                reply = QMessageBox.question(
                    self,
                    self.tr("Clear previous search results?"),
                    self.tr(
                        "Performing a new search will remove all previous matching data. Do you want to continue?"
                    ),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    self.progressBar.hide()
                    self.cancelButton.hide()
                    self.importButton.show()
                    self.sectionWidget.setEnabled(True)
                    self.sectionWidget.set_project_id(self.current_project_id)
                    return
                for section in project.sections.values():
                    section.teksi_channel_id_1 = None
                    section.teksi_channel_id_2 = None
                    section.teksi_channel_id_3 = None

            for section in project.sections.values():
                QCoreApplication.processEvents()
                if self.cancel:
                    break
                try:
                    feature = find_section(channel, section.from_node, section.to_node)
                    if not feature.isValid() and self.settings.remove_trailing_chars.value():
                        # try without trailing alpha char
                        feature = find_section(
                            channel,
                            re.sub("\D*$", "", section.from_node),
                            re.sub("\D*$", "", section.to_node),
                        )
                    if feature.isValid():
                        section.teksi_channel_id_1 = feature.attribute("obj_id")
                except W2TLayerNotFound as e:
                    self.message_bar.pushMessage(
                        self.tr("Error"),
                        self.tr("The channel layer is missing in the project: {error}").format(
                            error=str(e)
                        ),
                        Qgis.MessageLevel.Critical,
                    )
                    self.hide_progress()
                    return
                self.progressBar.setValue(i)
                i += 1
        matched = sum(
            1
            for p in self.projects.values()
            for s in p.sections.values()
            if s.teksi_channel_id_1 is not None
        )
        total = sum(len(p.sections) for p in self.projects.values())
        logger.info(f"Channel search completed: {matched}/{total} sections matched")

        self.progressBar.hide()
        self.cancelButton.hide()
        self.importButton.show()

        self.sectionWidget.setEnabled(True)
        self.sectionWidget.set_project_id(self.current_project_id)

    @pyqtSlot()
    def on_importButton_clicked(self):
        self.message_bar.clearWidgets()

        # Warn if some sections are unchecked
        unchecked = sum(
            1 for p in self.projects.values() for s in p.sections.values() if not s.import_
        )
        if unchecked:
            reply = QMessageBox.warning(
                self,
                self.tr("Unchecked sections"),
                self.tr(
                    "{n} section(s) will not be imported because they are unchecked.\n\n"
                    "Do you want to continue?"
                ).format(n=unchecked),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        always_skip_invalid_codes = False

        # init progress bar
        c = 0
        for p_id in self.projects.keys():
            for section in self.projects[p_id].sections.values():
                c += 1
        self.progressBar.setMaximum(c)
        self.progressBar.setMinimum(0)
        self.progressBar.setValue(0)
        self.progressBar.setFormat(self.tr("Checking channels %v/%m"))
        self.progressBar.show()
        self.cancelButton.show()
        self.importButton.hide()
        self.cancel = False
        i = 0

        logger.info(f"Starting import of {c} sections")

        # initialize maintenance and damage layers and features
        maintenance_layer_id = self.settings.maintenance_layer.value()
        maintenance_layer = QgsProject.instance().mapLayer(maintenance_layer_id)
        damage_layer_id = self.settings.damage_layer.value()
        damage_layer = QgsProject.instance().mapLayer(damage_layer_id)
        join_layer_id = self.settings.join_maintence_wastewaterstructure_layer.value()
        join_layer = QgsProject.instance().mapLayer(join_layer_id)
        if join_layer is None:
            self.message_bar.pushMessage(
                self.tr("Error"),
                self.tr("The join layer '{layer_id}' is missing in the project."),
                Qgis.MessageLevel.Critical,
            )
            self.hide_progress()
            return
        features = {}  # dictionnary with waste water structure id (reach) as key, and as values: a dict with maintenance event and damages
        # key in features of the current examination of each structure: another inspection
        # of a structure already examined in this import gets its own key
        current_keys = {}

        for p_id in self.projects.keys():
            previous_section_imported = True
            for s_id, section in self.projects[p_id].sections.items():
                QCoreApplication.processEvents()
                if self.cancel:
                    self.hide_progress()
                    return

                if section.import_ is not True:
                    previous_section_imported = False
                    continue

                for i_id, inspection in self.projects[p_id].sections[s_id].inspections.items():
                    if inspection.import_:
                        # offset in case of several sections in inspection
                        # data correspond to a single section in teksi data
                        distance_offset = 0

                        if section.use_previous_section is not True:
                            previous_section_imported = True
                            # get corresponding reaches in teksi project
                            reach_features = []

                            for fid in [
                                section.teksi_channel_id_1,
                                section.teksi_channel_id_2,
                                section.teksi_channel_id_3,
                            ]:
                                if fid is None:
                                    break
                                f = section_at_id(fid)
                                if f.isValid() is False:
                                    self.message_bar.pushMessage(
                                        self.tr("Error"),
                                        self.tr(
                                            "Inspection {i} from manhole {c1} to {c2}"
                                            " has an non-existent channel assigned."
                                        ).format(
                                            i=section.counter,
                                            c1=section.from_node,
                                            c2=section.to_node,
                                        ),
                                        Qgis.MessageLevel.Critical,
                                    )
                                    self.sectionWidget.select_section(s_id)
                                    self.hide_progress()
                                    return
                                reach_features.append(QgsFeature(f))

                            if len(reach_features) == 0:
                                self.message_bar.pushMessage(
                                    self.tr("Error"),
                                    self.tr(
                                        "Inspection {i} from manhole {c1} to {c2}"
                                        " has no channel assigned."
                                    ).format(
                                        i=section.counter,
                                        c1=section.from_node,
                                        c2=section.to_node,
                                    ),
                                    Qgis.MessageLevel.Critical,
                                )
                                self.sectionWidget.select_section(s_id)
                                self.hide_progress()
                                return

                            # create maintenance/examination event (one per teksi reach feature)
                            for rf in reach_features:
                                # in case several sections in teksi data
                                # correspond to a single section in inspection data
                                mf = QgsFeature()
                                init_fields = maintenance_layer.fields()
                                mf.setFields(init_fields)
                                mf.initAttributes(init_fields.size())
                                mf["obj_id"] = maintenance_layer.dataProvider().defaultValue(
                                    maintenance_layer.fields().indexFromName("obj_id")
                                )
                                # mf['identifier'] = i_id  # use custom id to retrieve feature
                                mf["maintenance_event_type"] = "examination"
                                # vl_maintenance_event_kind: inspection (QGEP only, in TWW
                                # the kind of an examination is its class)
                                set_attribute(mf, "kind", 4564)
                                mf["operator"] = inspection.operator
                                mf["time_point"] = inspection.start_date
                                mf["remark"] = ""
                                mf["status"] = 2550  # vl_maintenance_event: accomplished
                                set_attribute(mf, "inspected_length", section.section_length)
                                pdf_path = self.pdf_path_widget.filePath()
                                page = (
                                    f"#page={section.pdf_page}"
                                    if section.pdf_page is not None
                                    else ""
                                )
                                base_data = f"{pdf_path}{page}"
                                if not fits(mf, "base_data", base_data):
                                    # TWW allows 50 characters: relative to the project folder
                                    data_path = self.data_path_line_edit.filePath()
                                    base_data = os.path.relpath(pdf_path, data_path) + page
                                    if not fits(mf, "base_data", base_data):
                                        base_data = os.path.basename(pdf_path) + page
                                mf["base_data"] = base_data
                                if self.relationWidgetWrapper is not None:
                                    mf["fk_operating_company"] = self.relationWidgetWrapper.value()
                                if inspection.direction == 1:
                                    set_attribute(mf, "fk_reach_point", rf["rp_from_obj_id"])
                                else:
                                    set_attribute(mf, "fk_reach_point", rf["rp_to_obj_id"])

                                key = rf["ws_obj_id"]
                                if key in features:
                                    key = (rf["ws_obj_id"], i_id)
                                current_keys[rf["ws_obj_id"]] = key
                                features[key] = {
                                    "ws_obj_id": rf["ws_obj_id"],
                                    "maintenance": QgsFeature(mf),
                                    "damages": [],
                                    "media": [],
                                    "structure_condition": 4,
                                }

                        else:
                            # in case several sections in inspection data correspond to a single section in teksi data
                            # substract length from previous sections in inspection data
                            if not previous_section_imported:
                                self.message_bar.pushMessage(
                                    self.tr("Error"),
                                    self.tr(
                                        "Inspection {i} from manhole {c1} to {c2}"
                                        " uses previous channel, but it is not defined."
                                    ).format(
                                        i=section.counter,
                                        c1=section.from_node,
                                        c2=section.to_node,
                                    ),
                                    Qgis.MessageLevel.Critical,
                                )
                                self.sectionWidget.select_section(s_id)
                                self.hide_progress()
                                return
                            distance_offset = 0
                            offset_section_id = s_id
                            while (
                                self.projects[p_id].sections[offset_section_id].use_previous_section
                                is True
                            ):
                                # get previous section id
                                offset_section_id_index = list(self.projects[p_id].sections).index(
                                    offset_section_id
                                )
                                assert offset_section_id_index > 0
                                offset_section_id = list(self.projects[p_id].sections)[
                                    offset_section_id_index - 1
                                ]
                                # accumulate offset
                                distance_offset -= (
                                    self.projects[p_id].sections[offset_section_id].section_length
                                )
                                logger.debug(
                                    "using previous section: {} with distance offset {}".format(
                                        offset_section_id, distance_offset
                                    )
                                )

                                # add corresponding damages
                        reach_index = 0
                        structure_condition = 4  # = ok
                        for observation in (
                            self.projects[p_id]
                            .sections[s_id]
                            .inspections[i_id]
                            .observations.values()
                        ):
                            if observation.import_:
                                distance = observation.distance + distance_offset
                                if not observation.force_import:
                                    while (
                                        distance > reach_features[reach_index]["length_effective"]
                                    ):
                                        if reach_index < len(reach_features) - 1:
                                            distance -= reach_features[reach_index][
                                                "length_effective"
                                            ]
                                            reach_index += 1
                                        else:
                                            if (
                                                distance
                                                <= reach_features[reach_index]["length_effective"]
                                                + self.settings.tolerance_channel_length.value()
                                            ):  # add 50cm tolerance
                                                break
                                            else:
                                                self.message_bar.pushMessage(
                                                    self.tr("Error"),
                                                    self.tr(
                                                        "Inspection {i} from manhole {c1} to {c2}"
                                                        " has observations further than the length"
                                                        " of the assigned channels."
                                                    ).format(
                                                        i=section.counter,
                                                        c1=section.from_node,
                                                        c2=section.to_node,
                                                    ),
                                                    Qgis.MessageLevel.Critical,
                                                )
                                                self.sectionWidget.select_section(s_id)
                                                self.hide_progress()
                                                return

                                # create maintenance/examination event
                                single_damage_class = damage_level_to_vl(observation.rate)
                                channel_damage_code = damage_code_to_vl(observation.code)
                                if channel_damage_code is not None:
                                    channel_damage_code = int(channel_damage_code)

                                if single_damage_class is None or channel_damage_code is None:
                                    if always_skip_invalid_codes:
                                        observation.import_ = False
                                        continue
                                    message = ""
                                    if single_damage_class is None:
                                        message = self.tr("Invalid damage level: '{level}'").format(
                                            level=observation.rate
                                        )
                                    if channel_damage_code is None:
                                        message += self.tr("Invalid damage code: '{code}'").format(
                                            code=observation.code
                                        )
                                    reply = QMessageBox.question(
                                        self,
                                        self.tr("Invalid damage data"),
                                        self.tr(
                                            "Inspection {i} from manhole {c1} to {c2} has invalid damage code or level.\n"
                                            "{message}\n"
                                            "Insert without value?"
                                        ).format(
                                            i=section.counter,
                                            c1=section.from_node,
                                            c2=section.to_node,
                                            message=message,
                                        ),
                                        QMessageBox.StandardButton.Yes
                                        | QMessageBox.StandardButton.YesToAll
                                        | QMessageBox.StandardButton.No,
                                    )
                                    if reply == QMessageBox.StandardButton.No:
                                        self.hide_progress()
                                        return
                                    elif reply == QMessageBox.StandardButton.YesToAll:
                                        always_skip_invalid_codes = True

                                    if single_damage_class is None:
                                        # set to unknown
                                        single_damage_class = 4561

                                df = QgsFeature()
                                init_fields = damage_layer.fields()
                                df.setFields(init_fields)
                                df.initAttributes(init_fields.size())
                                df["obj_id"] = damage_layer.dataProvider().defaultValue(
                                    damage_layer.fields().indexFromName("obj_id")
                                )
                                df["damage_type"] = "channel"
                                comments = truncated(df, "comments", observation.text)
                                if comments != observation.text:
                                    logger.warning(
                                        f"Comment cut to {len(comments)} characters: {observation.text}"
                                    )
                                df["comments"] = comments
                                df["single_damage_class"] = single_damage_class
                                df["channel_damage_code"] = channel_damage_code
                                set_attribute(df, "distance", distance)
                                # clock positions: a damage at one position starts and ends there
                                clock_begin = observation.clock_position_1
                                clock_end = observation.clock_position_2
                                if clock_end is None:
                                    clock_end = clock_begin
                                set_attribute(df, "damage_begin", clock_begin)
                                set_attribute(df, "damage_end", clock_end)
                                # time counter of the observation in the video, 00:04:44.46 in
                                # Wincan, 00:04:44:11 (hh:mm:ss:ff, 25 frames/s) in VSA-KEK
                                video_counter = vsa_video_counter(observation.time)
                                if fits(df, "video_counter", video_counter):
                                    df["video_counter"] = video_counter
                                # media files
                                mms = observation.mmfiles
                                # get wastewater structure id
                                ws_obj_id = reach_features[reach_index]["ws_obj_id"]
                                key = current_keys[ws_obj_id]
                                features[key]["damages"].append(df)
                                features[key]["media"].append(mms)
                                if observation.rate is not None:
                                    structure_condition = min(structure_condition, observation.rate)
                                features[key]["structure_condition"] = structure_condition
                self.progressBar.setValue(i)
                i += 1

        self.progressBar.setMaximum(len(features))
        self.progressBar.setMinimum(0)
        self.progressBar.setValue(0)
        self.progressBar.setFormat(self.tr("Importing %v/%m"))
        self.progressBar.show()
        self.cancelButton.show()
        self.importButton.hide()
        self.cancel = False

        file_layer_id = Settings().file_layer.value()
        file_layer = QgsProject.instance().mapLayer(file_layer_id)

        wsl_layer_id = Settings().wastewater_structure_layer.value()
        wsl = QgsProject.instance().mapLayer(wsl_layer_id)

        skip_missing_files = False
        added_features = defaultdict(list)

        try:
            with edit(join_layer):
                with edit(file_layer):
                    with edit(damage_layer):
                        with edit(maintenance_layer):
                            if wsl is not None:
                                wsl.startEditing()
                            i = 0
                            for elements in features.values():
                                QCoreApplication.processEvents()
                                if self.cancel:
                                    raise InterruptedError("Import cancelled by user")

                                ws_obj_id = elements["ws_obj_id"]
                                maintenance = elements["maintenance"]
                                damages = elements["damages"]
                                media = elements["media"]
                                structure_condition = elements["structure_condition"]

                                if len(damages) == 0:
                                    continue

                                # write video for maintenance event
                                videos = []
                                for k, _ in enumerate(damages):
                                    for mf in media[k]:
                                        if mf[1] in videos:
                                            continue
                                        if mf[0] == "video":
                                            # the video is also a file of the examination:
                                            # its name is left out where too long (TWW: 20)
                                            if fits(maintenance, "videonumber", mf[1]):
                                                set_attribute(maintenance, "videonumber", mf[1])

                                            of = QgsFeature()
                                            init_fields = file_layer.fields()
                                            of.setFields(init_fields)
                                            of.initAttributes(init_fields.size())
                                            of["obj_id"] = file_layer.dataProvider().defaultValue(
                                                file_layer.fields().indexFromName("obj_id")
                                            )
                                            # i.e. maintenance event
                                            set_attribute(of, "class", 3825)
                                            of["kind"] = 3775  # i.e. video
                                            of["object"] = maintenance["obj_id"]
                                            of["identifier"] = mf[1]
                                            sep = os.path.sep
                                            of["path_relative"] = of["path_relative"] = (
                                                self.data_path_line_edit.filePath()
                                                + f"{sep}Video{sep}Sec"
                                            )
                                            # Check if file exists
                                            full_path = os.path.join(of["path_relative"], mf[1])
                                            continue_import, skip_missing_files = (
                                                self.check_media_file_exists(
                                                    full_path, skip_missing_files
                                                )
                                            )
                                            if not continue_import:
                                                raise InterruptedError("Import cancelled by user")
                                            ok = file_layer.addFeature(of)
                                            if ok:
                                                added_features[file_layer.id()].append(of["obj_id"])
                                                logger.debug(
                                                    f"adding feature to file layer (fid: {of['obj_id']}): ok"
                                                )
                                                videos.append(mf[1])
                                            else:
                                                _fields = ""
                                                for name, value in zip(
                                                    file_layer.fields().names(), of.attributes()
                                                ):
                                                    _fields += f"{name}: {value}\n"
                                                message = (
                                                    self.tr(
                                                        "error adding feature to file layer (fid: {fid}): error. "
                                                    ).format(fid=of["obj_id"])
                                                    + f"{_fields}"
                                                )
                                                logger.error(message)
                                                self.message_bar.pushMessage(
                                                    self.tr("Error"),
                                                    message,
                                                    Qgis.MessageLevel.Critical,
                                                )
                                                raise InterruptedError("Import failed")

                                # write maintenance feature
                                ok = maintenance_layer.addFeature(maintenance)
                                if ok:
                                    added_features[maintenance_layer.id()].append(
                                        maintenance["obj_id"]
                                    )
                                    logger.debug(
                                        "adding feature to maintenance layer (fid: {}): ok".format(
                                            maintenance["obj_id"]
                                        )
                                    )
                                else:
                                    _fields = ""
                                    for name, value in zip(
                                        maintenance_layer.fields().names(), maintenance.attributes()
                                    ):
                                        _fields += f"{name}: {value}\n"
                                    message = (
                                        self.tr(
                                            "error adding feature to maintenance layer (fid: {fid}): error. "
                                        ).format(fid=maintenance["obj_id"])
                                        + f"{_fields}"
                                    )
                                    self.message_bar.pushMessage(
                                        self.tr("Error"),
                                        message,
                                        Qgis.MessageLevel.Critical,
                                    )
                                    raise InterruptedError("Import failed")

                                # set fkey maintenance event id to all damages
                                for k, _ in enumerate(damages):
                                    damages[k]["fk_examination"] = maintenance["obj_id"]

                                # write damages
                                for k, damage in enumerate(damages):
                                    ok = damage_layer.addFeature(damage)
                                    if ok:
                                        added_features[damage_layer.id()].append(damage["obj_id"])
                                        logger.debug(
                                            f"adding feature to damage layer (fid: {damage['obj_id']}): ok"
                                        )
                                    else:
                                        _fields = ""
                                        for name, value in zip(
                                            damage_layer.fields().names(), damage.attributes()
                                        ):
                                            _fields += f"{name}: {value}\n"
                                        message = (
                                            self.tr(
                                                "error adding feature to damage layer (fid: {fid}): error. "
                                            ).format(fid=damage["obj_id"])
                                            + f"{_fields}"
                                        )
                                        logger.error(message)
                                        self.message_bar.pushMessage(
                                            self.tr("Error"),
                                            message,
                                            Qgis.MessageLevel.Critical,
                                        )
                                        raise InterruptedError("Import failed")

                                    # add media files to od_file with reference to damage
                                    for mf in media[k]:
                                        of = QgsFeature()
                                        init_fields = file_layer.fields()
                                        of.setFields(init_fields)
                                        of.initAttributes(init_fields.size())
                                        of["obj_id"] = file_layer.dataProvider().defaultValue(
                                            file_layer.fields().indexFromName("obj_id")
                                        )
                                        set_attribute(of, "class", 3871)  # i.e. damage
                                        of["kind"] = (
                                            3772 if mf[0] == "picture" else 3775
                                        )  # i.e. video
                                        of["object"] = damage["obj_id"]
                                        of["identifier"] = mf[1]
                                        sep = os.path.sep
                                        if mf[0] == "picture":
                                            of["path_relative"] = (
                                                self.data_path_line_edit.filePath()
                                                + f"{sep}Picture{sep}Sec"
                                            )
                                            # Check if file exists
                                            full_path = os.path.join(of["path_relative"], mf[1])
                                            continue_import, skip_missing_files = (
                                                self.check_media_file_exists(
                                                    full_path, skip_missing_files
                                                )
                                            )
                                            if not continue_import:
                                                raise InterruptedError("Import cancelled by user")
                                        elif mf[0] == "video":
                                            of["path_relative"] = (
                                                self.data_path_line_edit.filePath()
                                                + f"{sep}Video{sep}Sec"
                                            )
                                            # Check if file exists
                                            full_path = os.path.join(of["path_relative"], mf[1])
                                            continue_import, skip_missing_files = (
                                                self.check_media_file_exists(
                                                    full_path, skip_missing_files
                                                )
                                            )
                                            if not continue_import:
                                                raise InterruptedError("Import cancelled by user")
                                        else:
                                            logger.error(
                                                f"unknown media type {mf[0]} for file {mf[1]}"
                                            )
                                            continue
                                        ok = file_layer.addFeature(of)

                                        if ok:
                                            added_features[file_layer.id()].append(of["obj_id"])
                                            logger.debug(
                                                "adding media to file layer (fid: {}): ok".format(
                                                    of["obj_id"]
                                                )
                                            )
                                        else:
                                            _fields = ""
                                            for name, value in zip(
                                                file_layer.fields().names(), of.attributes()
                                            ):
                                                _fields += f"{name}: {value}\n"
                                            message = (
                                                self.tr(
                                                    "error adding media to file layer (fid: {fid}): error. "
                                                ).format(fid=of["obj_id"])
                                                + f"{_fields}"
                                            )
                                            logger.error(message)
                                            self.message_bar.pushMessage(
                                                self.tr("Error"),
                                                message,
                                                Qgis.MessageLevel.Critical,
                                            )
                                            raise InterruptedError("Import failed")

                                # write in relation table (wastewater structure - maintenance events)
                                jf = QgsFeature()
                                init_fields = join_layer.fields()
                                jf.setFields(init_fields)
                                jf.initAttributes(init_fields.size())
                                # the key is obj_id in QGEP, a generated id in TWW
                                join_key = (
                                    join_layer.primaryKeyAttributes()
                                    or [join_layer.fields().indexFromName("obj_id")]
                                )[0]
                                jf[join_key] = join_layer.dataProvider().defaultValue(join_key)
                                jf["fk_wastewater_structure"] = ws_obj_id
                                jf["fk_maintenance_event"] = maintenance["obj_id"]
                                ok = join_layer.addFeature(jf)
                                if ok:
                                    added_features[join_layer.id()].append(jf[join_key])
                                    logger.debug(
                                        "adding feature to join layer (fid: {}): ok".format(
                                            jf[join_key]
                                        )
                                    )
                                else:
                                    _fields = ""
                                    for name, value in zip(
                                        join_layer.fields().names(), jf.attributes()
                                    ):
                                        _fields += f"{name}: {value}\n"
                                    message = (
                                        self.tr(
                                            "error adding feature to join layer (fid: {fid}): error. "
                                        ).format(fid=jf[join_key])
                                        + f"{_fields}"
                                    )
                                    logger.error(message)
                                    self.message_bar.pushMessage(
                                        self.tr("Error"),
                                        message,
                                        Qgis.MessageLevel.Critical,
                                    )
                                    raise InterruptedError("Import failed")

                                # get current reach
                                if wsl is not None:
                                    request = QgsFeatureRequest().setFilterExpression(
                                        "\"obj_id\" = '{}'".format(ws_obj_id)
                                    )
                                    rf = next(wsl.getFeatures(request), QgsFeature())
                                    if rf.isValid():
                                        # update structure condition if worse
                                        old_level = structure_condition_2_damage_level(
                                            rf["structure_condition"]
                                        )
                                        if old_level is None or old_level > "Z{}".format(
                                            structure_condition
                                        ):
                                            rf["structure_condition"] = (
                                                damage_level_2_structure_condition(
                                                    structure_condition
                                                )
                                            )
                                            wsl.updateFeature(rf)

                                i += 1
                                self.progressBar.setValue(i)
                                QCoreApplication.processEvents()

        except InterruptedError:
            self.progressBar.hide()
            self.cancelButton.hide()
            self.importButton.show()
            return

        self.added_features = dict(added_features)
        total_features = 0
        summary_parts = []
        for layer_id, obj_ids in self.added_features.items():
            layer_name = QgsProject.instance().mapLayer(layer_id).name()
            logger.info(f"Added {len(obj_ids)} features to {layer_name}")
            total_features += len(obj_ids)
            summary_parts.append(f"{len(obj_ids)} {layer_name}")

        self._save_import_log(self.added_features)

        self.progressBar.hide()
        self.cancelButton.hide()
        self.importButton.show()

        self.message_bar.pushMessage(
            self.tr("Success"),
            self.tr("Import completed: {details}.").format(details=", ".join(summary_parts)),
            Qgis.MessageLevel.Success,
            15,
        )

    def check_media_file_exists(self, file_path, skip_missing_files):
        """Check if media file exists, prompt user if not.

        Returns:
            tuple: (continue_import, skip_future_checks)
                continue_import: True to continue, False to stop
                skip_future_checks: True to skip all future file checks
        """
        if skip_missing_files or os.path.exists(file_path):
            return True, skip_missing_files

        logger.warning(f"Media file not found: {file_path}")

        reply = QMessageBox.question(
            self,
            self.tr("Media file not found"),
            self.tr("Media file does not exist:\n{file}\n\nDo you want to continue?").format(
                file=file_path
            ),
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.YesToAll
            | QMessageBox.StandardButton.No,
        )

        if reply == QMessageBox.StandardButton.No:
            return False, skip_missing_files
        elif reply == QMessageBox.StandardButton.YesToAll:
            return True, True
        else:  # Yes
            return True, skip_missing_files

    def _get_import_log_dir(self):
        path = self.settings.import_log_dir.value()
        if not path:
            path = os.path.join(
                QStandardPaths.writableLocation(
                    QStandardPaths.StandardLocation.GenericDataLocation
                ),
                "wincan2teksi",
                "import_logs",
            )
        return path

    def _save_import_log(self, added_features):
        log_dir = self._get_import_log_dir()
        os.makedirs(log_dir, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        log_file = os.path.join(log_dir, f"import_{timestamp}.json")
        project_name = ""
        if self.current_project_id and self.current_project_id in self.projects:
            project_name = self.projects[self.current_project_id].name
        data = {
            "project": project_name,
            "timestamp": datetime.now().isoformat(),
            "user": QgsExpressionContextUtils.globalScope().variable("user_full_name") or "",
            "features": {},
        }
        for layer_id, obj_ids in added_features.items():
            layer = QgsProject.instance().mapLayer(layer_id)
            layer_name = layer.name() if layer else layer_id
            data["features"][layer_name] = {"layer_id": layer_id, "obj_ids": obj_ids}
        with open(log_file, "w") as f:
            json.dump(data, f, indent=2, default=str)
        logger.info(f"Import log saved to {log_file}")

    def _open_import_logs_folder(self):
        log_dir = self._get_import_log_dir()
        os.makedirs(log_dir, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(log_dir))

    def _open_settings(self):
        SettingsDialog(self).exec()

    def _open_undo_import(self):
        log_dir = self._get_import_log_dir()
        UndoImportDialog(log_dir, self).exec()

    def _toggle_logs(self, checked):
        self.settings.show_logs.setValue(checked)
        self._logs_group_box.setVisible(checked)

    def close(self):
        self.sectionWidget.cleanup()
        self._logs_widget.close()
        super().close()

    def reject(self):
        self.sectionWidget.cleanup()
        super().reject()

    def hide_progress(self):
        self.progressBar.hide()
        self.cancelButton.hide()
        self.importButton.show()
