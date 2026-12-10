#!/usr/bin/env python3
"""Import a Wincan Vx project into TWW (or QGEP) without QGIS Desktop.

Drives the plugin's own dialog off screen, on a project made of the PostgreSQL layers
of the database: "Search" matches the sections to the reaches, "Import" writes the
examinations, damages, files and their links. The questions of the dialog are answered
by the options below and listed; its messages are printed.

Needs QGIS (e.g. the image qgis/qgis-slim) and pypdf for the pages of the PDF report:

    QT_QPA_PLATFORM=offscreen python3 scripts/import_headless.py \\
        --db3 "/data/Project/DB/Project.db3" \\
        --pg "host=... port=5432 dbname=... user=... password=..." --log-dir /out
"""

import argparse
import logging
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qgis.core import Qgis, QgsApplication, QgsDataSourceUri, QgsProject, QgsVectorLayer  # noqa: E402
from qgis.gui import QgsGui, QgsMapCanvas  # noqa: E402
from qgis.PyQt.QtWidgets import QMessageBox  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

# layers of TWW given to the plugin, by setting: schema, table, key, geometry
TWW_LAYERS = {
    "channel_layer": ("tww_app", "vw_tww_reach", "obj_id", "progression3d_geometry"),
    "cover_layer": ("tww_app", "vw_tww_wastewater_structure", "obj_id", "situation3d_geometry"),
    "maintenance_layer": ("tww_app", "vw_tww_maintenance_event", "obj_id", None),
    "damage_layer": ("tww_app", "vw_tww_damage", "obj_id", None),
    "file_layer": ("tww_od", "file", "obj_id", None),
    "organisation_layer": ("tww_od", "organisation", "obj_id", None),
    "join_maintence_wastewaterstructure_layer": (
        "tww_od",
        "re_maintenance_event_wastewater_structure",
        "id",
        None,
    ),
    "wastewater_structure_layer": ("tww_od", "wastewater_structure", "obj_id", None),
    "vl_damage_channel_layer": ("tww_vl", "damage_channel_channel_damage_code", "code", None),
    "vl_damage_single_class": ("tww_vl", "damage_single_damage_class", "code", None),
    "vl_wastewater_structure_structure_condition": (
        "tww_vl",
        "wastewater_structure_structure_condition",
        "code",
        None,
    ),
}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db3", required=True, help="Wincan database of the project")
    parser.add_argument(
        "--project-root",
        help="folder of the project (with DB, Picture, Video); default: parent of the db3 folder",
    )
    parser.add_argument("--pg", required=True, help="libpq connection string of the database")
    parser.add_argument("--channel", default="", help="prefix of the reach point identifiers")
    parser.add_argument(
        "--assign",
        action="append",
        default=[],
        metavar="SECTION=OBJ_ID",
        help="reach of a section the search does not find, as picked in the dialog (repeatable)",
    )
    parser.add_argument("--log-dir", required=True, help="folder for the import log")
    parser.add_argument("--search-only", action="store_true", help="match, do not import")
    parser.add_argument(
        "--invalid-codes",
        choices=("insert", "skip", "abort"),
        default="insert",
        help="damages with an unknown code or class: insert without value (default), skip, abort",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    app = QgsApplication([], True)
    app.initQgis()
    QgsGui.editorWidgetRegistry().initEditors()

    from wincan2teksi.core.read_data import read_data
    from wincan2teksi.core.settings import Settings
    from wincan2teksi.gui.databrowserdialog import DataBrowserDialog

    project = QgsProject.instance()
    project.setFlag(Qgis.ProjectFlag.EvaluateDefaultValuesOnProviderSide, True)
    settings = Settings()
    for setting, (schema, table, key, geometry) in TWW_LAYERS.items():
        uri = QgsDataSourceUri(args.pg)
        uri.setDataSource(schema, table, geometry, "", key)
        layer = QgsVectorLayer(uri.uri(False), f"{schema}.{table}", "postgres")
        if not layer.isValid():
            sys.exit(f"cannot open {schema}.{table}")
        project.addMapLayer(layer)
        getattr(settings, setting).setValue(layer.id())
    settings.import_log_dir.setValue(args.log_dir)

    questions = []
    first_choice = {
        "Invalid damage data": {
            "insert": QMessageBox.StandardButton.Yes,
            "skip": QMessageBox.StandardButton.YesToAll,
            "abort": QMessageBox.StandardButton.No,
        }[args.invalid_codes],
        "Media file not found": QMessageBox.StandardButton.YesToAll,
    }

    def answer(parent, title, text, *rest, **kwargs):
        reply = first_choice.get(title, QMessageBox.StandardButton.Yes)
        questions.append((title, text.replace("\n", " "), reply.name))
        return reply

    QMessageBox.question = answer
    QMessageBox.warning = answer

    data = read_data(args.db3)
    project_root = args.project_root or os.path.dirname(os.path.dirname(os.path.abspath(args.db3)))

    canvas = QgsMapCanvas()

    class Iface:
        def mapCanvas(self):
            return canvas

        def vectorLayerTools(self):
            return None

    dialog = DataBrowserDialog(Iface(), data, project_root)
    messages = []
    push_message = dialog.message_bar.pushMessage

    def log_message(title, text, level=Qgis.MessageLevel.Info, *rest):
        messages.append((title, text))
        print(f"MESSAGE {title}: {text}")
        return push_message(title, text, level, *rest)

    dialog.message_bar.pushMessage = log_message
    dialog.channelNameEdit.setText(args.channel)

    dialog.on_searchButton_clicked()
    assigned = dict(a.split("=", 1) for a in args.assign)
    for wincan_project in data.projects.values():
        for section in wincan_project.sections.values():
            if section.name in assigned:
                if section.teksi_channel_id_1 is not None:
                    sys.exit(f"section {section.name} is already matched")
                section.teksi_channel_id_1 = assigned.pop(section.name)
    if assigned:
        sys.exit(f"no such section: {', '.join(assigned)}")
    reach_layer = project.mapLayer(settings.channel_layer.value())
    print("\nMATCHING")
    print(
        "section\tfrom\tto\tlength\tinspections\tobservations\treach\treach from\treach to\treach length"
    )
    for wincan_project in data.projects.values():
        for section in wincan_project.sections.values():
            reach = None
            if section.teksi_channel_id_1:
                reach = next(
                    reach_layer.getFeatures(f"\"obj_id\" = '{section.teksi_channel_id_1}'"), None
                )
            observations = sum(len(i.observations) for i in section.inspections.values())
            print(
                "\t".join(
                    str(v)
                    for v in (
                        section.name,
                        section.from_node,
                        section.to_node,
                        section.section_length,
                        len(section.inspections),
                        observations,
                        reach["obj_id"] if reach else "",
                        reach["rp_from_identifier"] if reach else "",
                        reach["rp_to_identifier"] if reach else "",
                        reach["length_effective"] if reach else "",
                    )
                )
            )

    if not args.search_only:
        # sections without a reach cannot be imported: leave them out, as the user would
        for wincan_project in data.projects.values():
            for section in wincan_project.sections.values():
                if section.teksi_channel_id_1 is None:
                    section.import_ = False
        dialog.on_importButton_clicked()
        print("\nIMPORTED")
        for layer_id, obj_ids in getattr(dialog, "added_features", {}).items():
            print(f"{project.mapLayer(layer_id).name()}\t{len(obj_ids)}")
        # the dialog leaves the worse structure conditions in the edit buffer of the layer
        # of the structures, for the user to save: save them
        structures = project.mapLayer(settings.wastewater_structure_layer.value())
        if structures.isEditable():
            changed = len(structures.editBuffer().changedAttributeValues())
            if not structures.commitChanges():
                sys.exit(f"cannot save the structure conditions: {structures.commitErrors()}")
            print(f"{structures.name()}\t{changed} structure conditions updated")

    print("\nQUESTIONS")
    for title, text, reply in questions:
        print(f"{reply}\t{title}: {text}")
    # the log handlers of the dialog are Qt objects, gone before Python's logging shutdown
    for name in list(logging.root.manager.loggerDict) + [""]:
        logging.getLogger(name).handlers.clear()
    app.exitQgis()


if __name__ == "__main__":
    main()
