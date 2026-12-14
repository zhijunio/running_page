"""Serialize TCX with Training Center Database v2 default namespace."""

import xml.etree.ElementTree as ET
from xml.dom import minidom

TCX_NS = "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"
TCX_EXT_NS = "http://www.garmin.com/xmlschemas/ActivityExtension/v2"

TCX_ROOT_ATTRIB = {
    "xmlns": TCX_NS,
    "xmlns:ns5": "http://www.garmin.com/xmlschemas/ActivityGoals/v1",
    "xmlns:ns3": TCX_EXT_NS,
    "xmlns:ns2": "http://www.garmin.com/xmlschemas/UserProfile/v2",
    "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
    "xmlns:ns4": "http://www.garmin.com/xmlschemas/ProfileExtension/v1",
    "xsi:schemaLocation": (
        f"{TCX_NS} http://www.garmin.com/xmlschemas/TrainingCenterDatabasev2.xsd"
    ),
}


def _split_tag(tag: str) -> tuple[str | None, str]:
    if tag.startswith("{"):
        uri, local = tag[1:].split("}", 1)
        return uri, local
    return None, tag


def _clone_subtree(source: ET.Element, parent: ET.Element) -> None:
    uri, local = _split_tag(source.tag)
    if uri == TCX_EXT_NS:
        element = ET.Element(f"{{{TCX_EXT_NS}}}{local}")
    elif uri == TCX_NS or uri is None:
        element = ET.Element(local)
    else:
        element = ET.Element(source.tag)
    element.attrib.update(source.attrib)
    element.text = source.text
    element.tail = source.tail
    parent.append(element)
    for child in source:
        _clone_subtree(child, element)


def normalize_tcx_root(source_root: ET.Element) -> ET.Element:
    """Rebuild tree so core TCX tags use the default namespace (unprefixed)."""
    root = ET.Element("TrainingCenterDatabase", TCX_ROOT_ATTRIB)
    for child in source_root:
        _clone_subtree(child, root)
    return root


def tcx_element_to_pretty_xml(root: ET.Element) -> str:
    uri, _ = _split_tag(root.tag)
    if uri != TCX_NS:
        root = normalize_tcx_root(root)
    elif root.get("xmlns") != TCX_NS:
        normalized = ET.Element("TrainingCenterDatabase", TCX_ROOT_ATTRIB)
        for child in root:
            _clone_subtree(child, normalized)
        root = normalized
    xml_bytes = ET.tostring(root, encoding="unicode")
    return minidom.parseString(xml_bytes).toprettyxml(indent="\t")


def write_tcx_file(path: str, root: ET.Element) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(tcx_element_to_pretty_xml(root))
