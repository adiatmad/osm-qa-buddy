import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import random
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


VALIDATION_XML = """<?xml version='1.0' encoding='UTF-8'?>
<analysers generator='JOSM'>
  <analyser name='CrossingWays'>
    <class id='1' level='1'><classtext lang='en' title='Crossing ways'/></class>
    <error class='1'><location lat='0.5' lon='0.5'/><way id='200'/><text lang='en' value='Ways cross'/></error>
  </analyser>
</analysers>
"""


class GuiPipelineTests(unittest.TestCase):
    def test_finalizes_when_xml_is_already_in_output_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work_dir = root / "work"
            output_dir = root / "output"
            work_dir.mkdir()
            output_dir.mkdir()
            tasks_path = root / "tasks.geojson"
            tasks_path.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]},
                    "properties": {"taskId": 1, "taskStatus": "VALIDATED"},
                }],
            }), encoding="utf-8")
            # The XML finding is a generic CrossingWays test. The prepared
            # object must be a highway so the thematic filter keeps it.
            (work_dir / "sample.osm").write_text(
                "<osm version='0.6'><way id='200'><tag k='highway' v='residential'/></way></osm>",
                encoding="utf-8",
            )
            (work_dir / "run_metadata.json").write_text(json.dumps({
                "validation_engine": "JOSM GUI Validator + native Validation errors XML export",
                "human_review_required": True,
            }), encoding="utf-8")
            xml_path = output_dir / "validation_errors.xml"
            xml_path.write_text(VALIDATION_XML, encoding="utf-8")

            sys.modules.pop("orchestrator", None)
            import gui_pipeline

            with patch.dict(os.environ, {"QABOT_WORK_DIR": str(work_dir)}):
                gui_pipeline.finalize_gui_run(tasks_path, xml_path, output_dir)

            self.assertEqual(xml_path.read_text(encoding="utf-8"), VALIDATION_XML)
            for name in (
                "qa_errors.geojson",
                "task_grid_qa_summary.geojson",
                "sample.osm",
                "report.html",
                "map.html",
                "run_metadata.json",
            ):
                self.assertTrue((output_dir / name).is_file(), name)
            errors = json.loads((output_dir / "qa_errors.geojson").read_text(encoding="utf-8"))
            self.assertEqual(errors["features"][0]["properties"]["severity"], "ERROR")

            xml_path.write_text("<analysers generator='JOSM'/>", encoding="utf-8")
            gui_pipeline.finalize_gui_run(tasks_path, xml_path, output_dir)
            empty_errors = json.loads((output_dir / "qa_errors.geojson").read_text(encoding="utf-8"))
            self.assertEqual(empty_errors["features"], [])

    def test_requires_metadata_from_prepare_before_writing_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work_dir = root / "work"
            output_dir = root / "output"
            work_dir.mkdir()
            output_dir.mkdir()
            xml_path = output_dir / "validation_errors.xml"
            xml_path.write_text(VALIDATION_XML, encoding="utf-8")

            sys.modules.pop("orchestrator", None)
            import gui_pipeline

            with patch.dict(os.environ, {"QABOT_WORK_DIR": str(work_dir)}):
                with self.assertRaisesRegex(RuntimeError, "Run 'prepare' first"):
                    gui_pipeline.finalize_gui_run(root / "tasks.geojson", xml_path, output_dir)

            self.assertFalse((work_dir / "qa_errors.geojson").exists())

    def test_finalize_uses_its_own_run_after_a_later_prepare(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work_dir, run_a = root / "work", root / "run_a"
            work_dir.mkdir()
            run_a.mkdir()
            tasks_path = root / "tasks.geojson"
            tasks_path.write_text(json.dumps(grid(1)), encoding="utf-8")
            sample_a = "<osm version='0.6'><way id='200'><tag k='highway' v='residential'/></way></osm>"
            (run_a / "sample.osm").write_text(sample_a, encoding="utf-8")
            (run_a / "run_metadata.json").write_text('{"project_id": "A"}', encoding="utf-8")
            (work_dir / "sample.osm").write_text("<osm version='0.6'/>", encoding="utf-8")
            (work_dir / "sample.osm.ready.json").write_text("{}", encoding="utf-8")
            (work_dir / "run_metadata.json").write_text('{"project_id": "B"}', encoding="utf-8")
            xml_path = root / "errors.xml"
            unplaceable = "<error class='1'><location lat='0.5' lon='0.5'/><text value='x'/></error>"
            xml_path.write_text(VALIDATION_XML.replace("</analyser>", unplaceable + "</analyser>"), encoding="utf-8")

            sys.modules.pop("orchestrator", None)
            import gui_pipeline

            log = io.StringIO()
            with patch.dict(os.environ, {"QABOT_WORK_DIR": str(work_dir)}), contextlib.redirect_stdout(log):
                gui_pipeline.finalize_gui_run(tasks_path, xml_path, run_a)

            features = json.loads((run_a / "qa_errors.geojson").read_text(encoding="utf-8"))["features"]
            metadata = json.loads((run_a / "run_metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(len(features), 1)
            self.assertEqual((run_a / "sample.osm").read_text(encoding="utf-8"), sample_a)
            self.assertFalse((run_a / "sample.osm.ready.json").exists())
            self.assertEqual(metadata["project_id"], "A")
            self.assertTrue(features[0]["properties"]["josm_remote_url"].endswith("&select=way200"))
            # The record without an OSM object is skipped, but never silently.
            self.assertEqual(metadata["josm_skipped_record_count"], 1)
            self.assertIn("no affected OSM primitive", log.getvalue())
            self.assertIn("<b>1</b> JOSM record(s)", (run_a / "report.html").read_text(encoding="utf-8"))

    def test_new_objects_get_no_josm_link(self):
        from josm_validation_xml import _josm_zoom_url

        self.assertEqual(_josm_zoom_url("way/-5", [0.5, 0.5]), "")
        self.assertEqual(_josm_zoom_url('way/1"><script>', [0.5, 0.5]), "")

    def test_indexed_aggregation_matches_direct_geometry_checks(self):
        from shapely.geometry import Point, shape
        import orchestrator

        rng = random.Random(7)
        tasks = grid(6)
        # Include points on shared edges and corners, and points outside the grid.
        coordinates = [[rng.randint(-2, 14) / 12, rng.randint(-2, 14) / 12] for _ in range(300)]
        errors = {"features": [
            {"geometry": {"coordinates": xy}, "properties": {"object_id": f"way/{i}", "severity": "ERROR"}}
            for i, xy in enumerate(coordinates)
        ]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tasks.geojson").write_text(json.dumps(tasks), encoding="utf-8")
            (root / "errors.geojson").write_text(json.dumps(errors), encoding="utf-8")
            with patch.object(orchestrator, "WORK_DIR", str(root)), contextlib.redirect_stdout(io.StringIO()):
                summary = orchestrator.aggregate_errors_to_tasks(root / "tasks.geojson", root / "errors.geojson")
            result = json.loads(Path(summary).read_text(encoding="utf-8"))

        points = [Point(xy) for xy in coordinates]
        polygons = [shape(feature["geometry"]) for feature in tasks["features"]]
        expected = [sum(polygon.covers(point) for point in points) for polygon in polygons]
        self.assertEqual([f["properties"]["qa_finding_count"] for f in result["features"]], expected)
        outside = sum(not any(polygon.covers(point) for polygon in polygons) for point in points)
        self.assertGreater(outside, 0)
        self.assertEqual(result["qa_summary"]["unassigned_finding_count"], outside)


class GuiWindowTests(unittest.TestCase):
    def setUp(self):
        self.gui = load_gui()

    def test_all_actions_are_disabled_while_a_run_is_active(self):
        window = MagicMock()
        for busy, state in ((True, "disabled"), (False, "normal")):
            self.gui.QABuddyApp._set_busy(window, busy)
            for button in (window.prepare_button, window.open_josm_button, window.finalize_button):
                button.config.assert_called_with(state=state)

    def test_start_failure_shows_the_real_reason(self):
        window, callbacks = MagicMock(), []
        window.after.side_effect = lambda _delay, callback, *args: callbacks.append((callback, args))
        started = []
        self.gui.threading = types.SimpleNamespace(
            Thread=lambda target, daemon: types.SimpleNamespace(start=lambda: started.append(target))
        )
        self.gui.find_osmium = lambda: None
        with patch.object(self.gui.subprocess, "Popen", side_effect=OSError("disk is full")):
            self.gui.QABuddyApp._run_pipeline(window, [], MagicMock(), MagicMock())
            started[0]()
        for callback, args in callbacks:
            callback(*args)
        self.gui.messagebox.showerror.assert_called_once_with("QA Buddy", "disk is full")


def grid(size):
    step = 1 / size
    return {"type": "FeatureCollection", "features": [
        {
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [[
                [x * step, y * step], [(x + 1) * step, y * step], [(x + 1) * step, (y + 1) * step],
                [x * step, (y + 1) * step], [x * step, y * step],
            ]]},
            "properties": {"taskId": x * size + y},
        }
        for x in range(size) for y in range(size)
    ]}


def load_gui():
    """Load the desktop frontend with a stand-in for Tk, so no display is needed."""
    tk = types.ModuleType("tkinter")
    tk.Tk = type("Tk", (), {})
    tk.Text, tk.TclError = object, Exception
    tk.filedialog, tk.messagebox, tk.ttk = MagicMock(), MagicMock(), MagicMock()
    path = Path(__file__).resolve().parents[1] / "OSM_QA_Buddy_GUI.pyw"
    loader = importlib.machinery.SourceFileLoader("qa_buddy_gui_under_test", str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    with patch.dict(sys.modules, {"tkinter": tk}):
        loader.exec_module(module)
    return module


if __name__ == "__main__":
    unittest.main()
