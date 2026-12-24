"""Steps shared by the GUI pipeline: clip the data, match findings to tasks, record the run."""
import hashlib
import json
import os
import subprocess
from pathlib import Path

from shapely import STRtree
from shapely.geometry import Point, shape

from preflight import normalize_task_grid_for_osmium, validate_inputs  # noqa: F401 (validate_inputs and generate_report: used by gui_pipeline)
from report import generate_report
from osmium_tool import resolve_osmium

QA_BUDDY_VERSION = "0.1.0"
REPO_DIR = Path(__file__).resolve().parent
WORK_DIR = os.environ.get("QABOT_WORK_DIR", str(REPO_DIR / "work"))


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _command_version(command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        output = (result.stdout or result.stderr).strip()
        return output.splitlines()[0] if output else "unknown"
    except Exception as exc:
        return f"unavailable: {exc}"


def write_run_metadata(tasks_path, pbf_path, output_path, run_started_utc, project_id=None, osmium_path=None):
    inputs = {}
    for label, path in (("task_grid", tasks_path), ("geofabrik_pbf", pbf_path)):
        stat = os.stat(path)
        inputs[label] = {"filename": os.path.basename(path), "size_bytes": stat.st_size, "sha256": _sha256(path)}
    resolved_project_id = str(project_id).strip() if project_id is not None else os.environ.get("QABOT_PROJECT_ID") or None
    metadata = {
        "qa_buddy_version": QA_BUDDY_VERSION,
        "project_id": resolved_project_id,
        "run_started_utc": run_started_utc,
        "extraction_geometry": "union_of_task_grid",
        "toolchain": {
            "osmium_version": _command_version([osmium_path or resolve_osmium(), "--version"]),
        },
        "inputs": inputs,
        "human_review_required": True,
    }
    Path(output_path).write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    print(f"  -> Run metadata saved to: {output_path}")
    return output_path


def _update_run_metadata(path, **updates):
    try:
        metadata = json.loads(Path(path).read_text(encoding="utf-8"))
        metadata.update(updates)
        Path(path).write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"  -> Warning: could not update run metadata: {exc}")


def _osmium_fileinfo(path, osmium_path=None):
    osmium_path = osmium_path or resolve_osmium()
    result = subprocess.run([osmium_path, "fileinfo", "-e", path], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"Osmium could not inspect the extracted dataset:\n{result.stderr or result.stdout}")
    return result.stdout or result.stderr


def clip_pbf_with_osmium(tasks_geojson_path, regional_pbf_path, osmium_path=None):
    osmium_path = osmium_path or resolve_osmium()
    output_osm_path = os.path.join(WORK_DIR, "sample.osm")
    normalized_tasks_path = os.path.join(WORK_DIR, "osmium_task_grid_union.geojson")
    ready_marker = os.path.join(WORK_DIR, "sample.osm.ready.json")
    if os.path.exists(ready_marker):
        os.remove(ready_marker)
    normalize_task_grid_for_osmium(tasks_geojson_path, normalized_tasks_path)
    print(f"[*] Clipping PBF ({os.path.basename(regional_pbf_path)}) using the full HOT Task Grid union...")
    result = subprocess.run([osmium_path, "extract", "-p", normalized_tasks_path, regional_pbf_path, "-o", output_osm_path, "--overwrite"], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Osmium extraction failed:\n{result.stderr or result.stdout}")
    fileinfo = _osmium_fileinfo(output_osm_path, osmium_path)
    print("  -> Extracted Task Grid dataset:")
    print(fileinfo)
    print(f"  -> Saved to {output_osm_path}")
    marker = {"ready": True, "dataset": os.path.basename(output_osm_path), "size_bytes": os.path.getsize(output_osm_path), "sha256": _sha256(output_osm_path), "osmium_fileinfo": fileinfo}
    Path(ready_marker).write_text(json.dumps(marker, indent=2), encoding="utf-8")
    print(f"  -> JOSM handoff ready marker: {ready_marker}")
    return output_osm_path


def _normalize_severity(value):
    value = str(value or "UNKNOWN").upper()
    if value in {"ERROR", "ERRORS"}: return "ERROR"
    if value in {"WARNING", "WARN", "WARNINGS"}: return "WARNING"
    return value


def _finding_key(finding):
    return (str(finding.get("severity") or "UNKNOWN"), str(finding.get("rule") or "Unknown"), str(finding.get("message") or ""), str(finding.get("object_id") or ""), tuple(finding.get("coordinates") or ()))


def _priority_for_task(finding_count, unique_finding_count, unique_object_count, badimagery):
    if badimagery or unique_object_count >= 5 or unique_finding_count >= 5: return "HIGH"
    if unique_object_count >= 2 or unique_finding_count >= 2: return "MEDIUM"
    if finding_count >= 1: return "LOW"
    return "NONE"


def aggregate_errors_to_tasks(tasks_geojson_path, errors_geojson_path):
    with open(tasks_geojson_path, "r", encoding="utf-8") as f: tasks_data = json.load(f)
    with open(errors_geojson_path, "r", encoding="utf-8") as f: errors_data = json.load(f)
    error_points = []
    for feature in errors_data.get("features", []):
        coords = feature.get("geometry", {}).get("coordinates")
        if not coords: continue
        props = feature.get("properties", {})
        error_points.append({"point": Point(coords[0], coords[1]), "coordinates": coords, "severity": props.get("severity", "UNKNOWN"), "object_id": props.get("object_id", ""), "rule": props.get("rule", "Unknown"), "message": props.get("message", "")})
    assigned_count = 0; assigned_indexes = set()
    point_tree = STRtree([error["point"] for error in error_points])
    for task_feat in tasks_data.get("features", []):
        indexes = sorted(point_tree.query(shape(task_feat["geometry"]), predicate="covers").tolist())
        assigned_indexes.update(indexes)
        findings = [error_points[index] for index in indexes]
        assigned_count += len(findings)
        error_count = sum(1 for x in findings if _normalize_severity(x["severity"]) == "ERROR")
        warning_count = sum(1 for x in findings if _normalize_severity(x["severity"]) == "WARNING")
        unique_objects = {x["object_id"] for x in findings if x["object_id"]}; rules = {x["rule"] for x in findings if x["rule"]}; unique_findings = {_finding_key(x) for x in findings}
        props = task_feat.setdefault("properties", {}); task_status = str(props.get("taskStatus") or "").strip().upper(); badimagery = task_status == "BADIMAGERY"
        props.update({"qa_task_status": task_status or "UNKNOWN", "qa_badimagery": badimagery, "qa_finding_count": len(findings), "qa_unique_finding_count": len(unique_findings), "qa_unique_osm_object_count": len(unique_objects), "qa_rules_involved": sorted(rules), "qa_error_count": error_count, "qa_warning_count": warning_count, "qa_unknown_severity_count": len(findings) - error_count - warning_count, "qa_total_issues": len(findings), "qa_priority": _priority_for_task(len(findings), len(unique_findings), len(unique_objects), badimagery)})
    tasks_data["qa_summary"] = {"raw_josm_finding_count": len(error_points), "task_associated_finding_count": assigned_count, "unassigned_finding_count": len(error_points) - len(assigned_indexes), "task_associated_unique_finding_count": len({_finding_key(error_points[index]) for index in assigned_indexes}), "priority_definition": {"HIGH": "BADIMAGERY or at least 5 unique findings or 5 unique OSM objects", "MEDIUM": "2-4 unique findings or 2-4 unique OSM objects", "LOW": "1 raw finding with no HIGH/MEDIUM signal", "NONE": "No QA finding signal and not BADIMAGERY"}, "human_review_required": True}
    summary_path = os.path.join(WORK_DIR, "task_grid_qa_summary.geojson")
    with open(summary_path, "w", encoding="utf-8") as f: json.dump(tasks_data, f, indent=2)
    badimagery_count = sum(1 for feature in tasks_data.get("features", []) if feature.get("properties", {}).get("qa_badimagery"))
    print(f"  -> BADIMAGERY tasks detected: {badimagery_count}")
    print(f"  -> Raw JOSM findings: {len(error_points)}")
    print(f"  -> Task-associated findings: {assigned_count}")
    print(f"  -> Unassigned findings: {len(error_points) - len(assigned_indexes)}")
    print(f"  -> Final Task Grid QA Summary saved to: {summary_path}")
    return summary_path
