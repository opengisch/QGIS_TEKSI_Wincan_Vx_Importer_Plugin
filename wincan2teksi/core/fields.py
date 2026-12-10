"""Names and lengths of the fields written by the importer, in QGEP and in TWW.

The importer names the fields as QGEP does. In TEKSI Wastewater (TWW), the attributes
of an examination are prefixed ex_ in tww_app.vw_tww_maintenance_event, the extent of
a channel damage is named channel_* in tww_app.vw_tww_damage, file.class is
file.classname, and VSA-KEK 2020 limits some lengths with CHECK constraints, which the
layer does not show.
"""

TWW_NAMES = {
    "inspected_length": "ex_inspected_length",
    "fk_reach_point": "ex_fk_reach_point",
    "videonumber": "ex_videonumber",
    "distance": "channel_distance",
    "damage_begin": "channel_damage_begin",
    "damage_end": "channel_damage_end",
    "class": "classname",
}

TWW_MAX_LENGTHS = {
    "ex_videonumber": 20,
    "base_data": 50,
    "comments": 100,
    "video_counter": 11,
}


def is_tww(feature) -> bool:
    names = set(feature.fields().names())
    return any(name in names for name in TWW_NAMES.values())


def field_name(feature, name):
    """The name of the field `name` (QGEP name) in the layer of the feature, or None if
    the layer has it under no name (e.g. the kind of an examination in TWW)."""
    fields = feature.fields()
    if fields.indexFromName(name) >= 0:
        return name
    tww_name = TWW_NAMES.get(name)
    if tww_name and fields.indexFromName(tww_name) >= 0:
        return tww_name
    return None


def set_attribute(feature, name, value) -> bool:
    """Set the field `name` (QGEP name) of the feature, under its name in the layer.
    Return False if the layer has no such field."""
    real_name = field_name(feature, name)
    if real_name is None:
        return False
    feature[real_name] = value
    return True


def max_length(feature, name):
    """The maximum length of the field `name` (QGEP name), None if unlimited."""
    real_name = field_name(feature, name)
    if real_name is None:
        return None
    limit = feature.fields().field(real_name).length()
    if limit <= 0:
        limit = TWW_MAX_LENGTHS.get(real_name) if is_tww(feature) else None
    return limit


def fits(feature, name, value) -> bool:
    """Whether the value fits the length of the field `name` (QGEP name)."""
    if field_name(feature, name) is None:
        return False
    limit = max_length(feature, name)
    return value is None or limit is None or len(str(value)) <= limit


def truncated(feature, name, value):
    """The text value, cut to the length of the field `name` (QGEP name)."""
    limit = max_length(feature, name)
    if value is None or limit is None or len(value) <= limit:
        return value
    return value[:limit]
