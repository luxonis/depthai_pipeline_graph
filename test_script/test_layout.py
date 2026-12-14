import os
import unittest
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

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
