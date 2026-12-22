"""Parse JOSM's native Validation errors XML export.

JOSM owns validation. QA Buddy only translates the native export into the
existing point-based GeoJSON finding shape used by task/grid attribution.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path


_LEVEL_TO_SEVERITY = {
    "1": "ERROR",
    "2": "WARNING",
    "3": "OTHER",
}


def _local_name(tag: str) -> str:
    """Return an XML tag name without a namespace, if one is present."""
    return tag.rsplit("}", 1)[-1]


def _josm_zoom_url(object_id: str, coordinates: list[float]) -> str:
    """Build a JOSM Remote Control link, or "" for objects not yet uploaded to OSM."""
    match = re.fullmatch(r"(node|way|relation)/([1-9]\d*)", object_id)
    if not match:
        return ""
    lon, lat = coordinates
    buffer = 0.0003
    return (
        f"http://127.0.0.1:8111/zoom?left={lon - buffer}&right={lon + buffer}"
        f"&top={lat + buffer}&bottom={lat - buffer}&select={match[1]}{match[2]}"
    )


def _text_value(element: ET.Element, attribute: str, default: str = "") -> str:
    value = element.get(attribute)
    return value.strip() if value else default


def _primitive_id(element: ET.Element) -> str | None:
    kind = _local_name(element.tag)
    if kind not in {"node", "way", "relation"}:
        return None
    object_id = element.get("id")
    if not object_id:
        return None
    return f"{kind}/{object_id}"


def _class_map(analyser: ET.Element) -> dict[str, dict[str, str]]:
    classes: dict[str, dict[str, str]] = {}
    for element in analyser:
        if _local_name(element.tag) != "class":
            continue
        class_id = element.get("id")
        if not class_id:
            continue
        level = element.get("level", "")
        title = ""
        for child in element:
            if _local_name(child.tag) == "classtext":
                title = _text_value(child, "title")
                if title:
                    break
        classes[class_id] = {
            "severity": _LEVEL_TO_SEVERITY.get(level, f"LEVEL_{level or 'UNKNOWN'}"),
            "class_title": title or f"JOSM class {class_id}",
        }
    return classes


def parse_josm_validation_xml(path: str | Path, skipped: list[str] | None = None) -> list[dict]:
    """Parse a JOSM ``Validation errors`` XML export.

    Returns one normalized finding per ``<error>`` element. All affected OSM
    primitives embedded by JOSM are retained in ``object_ids`` while
    ``object_id`` preserves the first primitive for compatibility with the
    existing QA Buddy aggregation/ranking code.

    A record without a location or an affected primitive cannot be placed on
    the task grid. Its reason is appended to ``skipped``; if no record in the
    export is usable, the first reason is raised instead.
    """
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"JOSM validation XML not found: {source}")

    try:
        root = ET.parse(source).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"Invalid JOSM Validation errors XML: {source}: {exc}") from exc
    if _local_name(root.tag) != "analysers" or root.get("generator") != "JOSM":
        raise ValueError("Not a JOSM Validation errors XML file: expected <analysers generator='JOSM'> root")

    skipped = [] if skipped is None else skipped
    findings: list[dict] = []
    seen_findings: set[tuple] = set()
    for analyser in root:
        if _local_name(analyser.tag) != "analyser":
            continue
        analyser_name = _text_value(analyser, "name")
        if not analyser_name:
            raise ValueError("Invalid JOSM Validation errors XML: analyser is missing its name")
        classes = _class_map(analyser)

        for error_number, error in enumerate(analyser, start=1):
            if _local_name(error.tag) != "error":
                continue
            class_id = error.get("class", "")
            if class_id not in classes:
                raise ValueError(
                    f"Invalid JOSM Validation errors XML: {analyser_name} error {error_number} "
                    f"references unknown class {class_id or 'UNKNOWN'}"
                )
            error_class = classes[class_id]
            severity = error_class["severity"]
            class_title = error_class["class_title"]

            location = None
            message = ""
            object_ids: list[str] = []
            for child in error:
                name = _local_name(child.tag)
                if name == "location":
                    try:
                        lat = float(child.get("lat"))
                        lon = float(child.get("lon"))
                        location = [lon, lat]
                    except (TypeError, ValueError):
                        location = None
                elif name in {"node", "way", "relation"}:
                    object_id = _primitive_id(child)
                    if object_id and object_id not in object_ids:
                        object_ids.append(object_id)
                elif name == "text":
                    message = _text_value(child, "value")

            if location is None:
                skipped.append(f"{analyser_name} error {error_number} is missing a valid location")
                continue
            if not object_ids:
                skipped.append(f"{analyser_name} error {error_number} has no affected OSM primitive")
                continue

            finding = {
                "severity": severity,
                "rule": analyser_name,
                "rule_detail": class_title,
                "message": message,
                "object_id": object_ids[0],
                "object_ids": object_ids,
                "coordinates": location,
                "analyser": analyser_name,
                "class_id": class_id,
            }
            finding_key = (
                severity,
                analyser_name,
                class_id,
                class_title,
                message,
                tuple(object_ids),
                tuple(location),
            )
            if finding_key not in seen_findings:
                findings.append(finding)
                seen_findings.add(finding_key)

    if skipped and not findings:
        raise ValueError(f"Invalid JOSM Validation errors XML: no usable records; {skipped[0]}")
    return findings


def write_geojson(findings: list[dict], output_path: str | Path) -> Path:
    """Write normalized findings using QA Buddy's existing GeoJSON shape."""
    import json

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    features = []
    for finding in findings:
        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": finding["coordinates"]},
                "properties": {
                    "rule": finding["rule"],
                    "rule_detail": finding["rule_detail"],
                    "message": finding["message"],
                    "severity": finding["severity"],
                    "object_id": finding["object_id"],
                    "object_ids": finding["object_ids"],
                    "analyser": finding["analyser"],
                    "class_id": finding["class_id"],
                    "josm_remote_url": _josm_zoom_url(finding["object_id"], finding["coordinates"]),
                },
            }
        )
    output.write_text(json.dumps({"type": "FeatureCollection", "features": features}, indent=2), encoding="utf-8")
    return output

