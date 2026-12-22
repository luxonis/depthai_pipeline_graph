import json
import os
import subprocess
import sys
import tempfile
import unittest
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from depthai_pipeline_graph.pipeline_graph import PipelineGraph


def pipeline(names, edges, bridges=()):
    nodes = []
    for i, name in enumerate(names):
        ports = [
            [key, dict(name=key, type=kind, id=4 * i + kind, group="", blocking=True, queueSize=1)]
            for key, kind in (("in", 3), ("out", 0))
        ]
        nodes.append([i, dict(id=i, name=name, ioInfo=ports)])
    connections = [
        dict(node1Id=src, node1Output="out", node1OutputGroup="",
             node2Id=dst, node2Input="in", node2InputGroup="")
        for src, dst in edges
    ]
    return dict(nodes=nodes, connections=connections, bridges=bridges)


FAKE_DEPTHAI = """
import itertools, types
class Pipeline:
    ids = itertools.count()
    def create(self, kind): return types.SimpleNamespace(id=next(self.ids))
"""


class LayoutTest(unittest.TestCase):
    def setUp(self):
        self.viewer = PipelineGraph()
        self.addCleanup(self.viewer.graph_widget.close)

    def assert_layout(self, node_count, pipe_count):
        nodes = self.viewer.graph.all_nodes()
        self.assertEqual(len(nodes), node_count)
        self.assertEqual(len(self.viewer.graph.viewer().all_pipes()), pipe_count)
        for a, b in combinations(nodes, 2):
            self.assertFalse(a.view.sceneBoundingRect().intersects(b.view.sceneBoundingRect()),
                             (a.name(), b.name()))

    def test_feedback_with_source(self):
        self.viewer.create_graph(pipeline(
            ["Camera", "Gate", "AutoCalibration"], [(0, 1), (1, 2), (2, 1)]
        ))
        self.viewer.update()
        self.assert_layout(3, 3)
        source, gate, control = (self.viewer.nodes[i] for i in range(3))
        self.assertLess(source.x_pos(), gate.x_pos())
        self.assertLess(gate.x_pos(), control.x_pos())
        self.assertIn(gate, control.connected_output_nodes()[control.get_output(0)])

    def test_source_connected_after_cycle(self):
        self.viewer.create_graph(pipeline(
            ["Camera", "Gate", "AutoCalibration"], [(1, 2), (2, 1), (0, 1)]
        ))
        self.viewer.update()
        self.assert_layout(3, 3)

    def test_disconnected_cycles_and_bridge(self):
        self.viewer.create_graph(pipeline(
            ["Script", "XLinkOut", "XLinkIn", "Script", "Camera"],
            [(0, 1), (2, 0), (3, 3)], bridges=[(1, 2)]
        ))
        self.viewer.update()
        self.assert_layout(5, 4)

    def test_spatial_detection_with_early_state_update(self):
        trace = Path(__file__).with_name("spatial_detection_output.txt")
        self.viewer.cmd_tool(SimpleNamespace(action="from_file", schema_file=trace))
        for node in self.viewer.graph.all_nodes():
            for destinations in node.connected_output_nodes().values():
                for dst in destinations:
                    self.assertLess(node.x_pos(), dst.x_pos())
        with trace.open() as lines:
            for line in lines:
                self.viewer.new_trace_text(line)
        self.viewer.update()
        self.assertTrue(any(node.updated for node in self.viewer.nodes.values()))
        self.assert_layout(16, 19)

    def test_saved_session_keeps_links_and_names(self):
        trace = Path(__file__).with_name("spatial_detection_output.txt")
        self.viewer.node_names = {0: "camRgb"}
        self.viewer.cmd_tool(SimpleNamespace(action="from_file", schema_file=trace))
        self.viewer.update()
        with trace.open() as lines:
            for line in lines:
                self.viewer.new_trace_text(line)
        self.viewer.update()
        nodes = self.viewer.graph.all_nodes()
        self.assertTrue(any(node.view.text_item.toPlainText().endswith(("[G]", "[P]", "[S]")) for node in nodes))
        self.viewer.nodes[0].set_name("renamed")
        for node in nodes:  # Clicking a title must not add the shown state to the name
            node.view.text_item.set_editable(True)
            node.view.text_item.setFocus()
            node.view.text_item.clearFocus()
        for node in self.viewer.nodes.values():
            node.update_node_state = True
        self.viewer.update()
        names = {node.name() for node in nodes}
        self.assertIn("renamed", names)
        self.assertFalse([name for name in names if name.endswith("]")])
        positions = {node.name(): node.pos() for node in nodes}
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "graph.json")
            self.viewer.graph.save_session(path)
            self.viewer.load_session(path)
        self.viewer.update()
        self.assertEqual({node.name(): node.pos() for node in self.viewer.graph.all_nodes()}, positions)
        self.assert_layout(16, 19)

    def test_load_before_first_update_keeps_positions(self):
        self.viewer.create_graph(pipeline(["Camera", "Gate"], [(0, 1)]))
        self.viewer.nodes[0].set_pos(-1000, 50)
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "graph.json")
            self.viewer.graph.save_session(path)
            self.viewer.load_session(path)
        self.viewer.update()
        self.assertIn([-1000, 50], [node.pos() for node in self.viewer.graph.all_nodes()])

    def test_menu_and_properties_window(self):
        self.viewer.create_graph(pipeline(["Camera", "Gate"], [(0, 1)]))
        for name in ("Save graph...", "Load graph..."):
            self.assertIsNotNone(self.viewer.graph.context_menu().get_command(name))
        node = self.viewer.nodes[0]
        self.viewer.graph.node_double_clicked.emit(node)
        self.assertTrue(self.viewer.properties_bin.isVisible())
        self.assertIsNotNone(self.viewer.properties_bin.get_property_editor_widget(node))

    def test_bad_session_keeps_open_graph(self):
        self.viewer.create_graph(pipeline(["Camera", "Gate"], [(0, 1)]))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "graph.json"
            self.viewer.graph.save_session(str(path))
            saved = path.read_text()
            node = self.viewer.graph.all_nodes()[0].id
            broken = [json.loads(saved) for _ in range(3)]
            del broken[0]["nodes"][node]["input_ports"]
            broken[1]["nodes"][node]["type_"] = "other.Node"
            broken[2]["nodes"][node]["custom"] = 1
            for content in ("not json", "[" * 100000, "[]", "{}", '{"nodes": [1, 2]}', saved[:-9], *map(json.dumps, broken)):
                path.write_text(content)
                with self.subTest(content=content[-60:]), self.assertRaises(ValueError):
                    self.viewer.load_session(str(path))
        self.assert_layout(2, 1)
        self.assertEqual(len(self.viewer.nodes), 2)

    def test_run_shows_variable_names(self):
        schema = json.dumps(pipeline(["Camera", "Gate"], [(0, 1)]))
        with tempfile.TemporaryDirectory(prefix="python") as folder:
            Path(folder, "depthai.py").write_text(FAKE_DEPTHAI)
            script = Path(folder, "python_app.py")
            script.write_text(
                "import depthai as dai, time\n"
                "p = dai.Pipeline()\n"
                "cam = p.create(1)\n"
                "gate = p.create(1)\n"
                f"print('[debug] Full schema dump:', {schema!r}, flush=True)\n"
                "time.sleep(10)\n")
            Path(folder, "python").symlink_to(sys.executable)
            for command in (f"{sys.executable} {script}", str(script)):
                with self.subTest(command=command), mock.patch.dict(os.environ, PATH=folder):
                    viewer = PipelineGraph()
                    viewer.cmd_tool(SimpleNamespace(
                        action="run", command=command, use_variable_names=True, pipeline_name="p", verbose=False))
                    viewer.process.kill()
                    viewer.graph_widget.close()
                    self.assertEqual([node.name() for node in viewer.nodes.values()], ["Camera(cam)", "Gate(gate)"])


class VariableNamesTest(unittest.TestCase):
    def test_runner_prints_id_and_variable(self):
        import depthai_pipeline_graph
        runner = Path(depthai_pipeline_graph.__file__).with_name("_run_named.py")
        with tempfile.TemporaryDirectory() as folder:
            # The fake depthai and the symlink check that imports resolve like in "python app.py".
            Path(folder, "src").mkdir()
            Path(folder, "src", "depthai.py").write_text(FAKE_DEPTHAI)
            Path(folder, "app.py").symlink_to(Path(folder, "src", "app.py"))
            Path(folder, "src", "app.py").write_text(
                "import depthai as dai, os, sys\n"
                "p = dai.Pipeline()\n"
                "for _ in range(2):\n"
                "    mono = p.create(1)\n"
                "split = p.create(\n"
                "    1)\n"
                "typed: object = p.create(1)\n"
                "a, b = p.create(1), p.create(1)\n"
                "x = p.create(1); y = p.create(1)\n"
                "p.create(1)\n"
                "last = p.create(1)\n"
                "print(sys.argv[1:], os.path.isabs(__file__))\n")
            out = subprocess.run([sys.executable, str(runner), "p", "app.py", "--flag"], cwd=folder,
                                 capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.splitlines(), [
            "Node name: 0 mono", "Node name: 1 mono", "Node name: 2 split", "Node name: 3 typed",
            "Node name: 9 last", "['--flag'] True"])
