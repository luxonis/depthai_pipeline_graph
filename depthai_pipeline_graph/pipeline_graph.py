#!/usr/bin/env python3
from argparse import ArgumentParser
try:
    import depthai as dai
except ImportError:  # depthai is optional unless live device tracing is used
    dai = None
import subprocess
import os, signal
import re
from pathlib import Path
from Qt import QtWidgets, QtCore
from NodeGraphQt import NodeGraph, PropertiesBinWidget
import json
import time
from threading import Thread
from typing import Any, Dict, List
import collections
from .node_structs import *


def _layout_columns(nodes: List[DepthaiNode]) -> List[List[DepthaiNode]]:
    """Order a pipeline from left to right, allowing feedback connections."""
    outputs = {
        node: [dst for group in node.connected_output_nodes().values() for dst in group]
        for node in nodes
    }
    # Iterative depth-first traversal from sources, then any source-free components.
    destinations = {dst for children in outputs.values() for dst in children}
    sources = [node for node in nodes if node not in destinations]
    visited = set()
    postorder = []
    for root in sources + nodes:
        if root in visited:
            continue
        stack = [(root, False)]
        while stack:
            node, expanded = stack.pop()
            if expanded:
                postorder.append(node)
            elif node not in visited:
                visited.add(node)
                stack.append((node, True))
                stack.extend((child, False) for child in outputs[node])

    # In reverse postorder, edges to already placed nodes are feedback.
    # They stay connected but do not contribute to the longest path.
    ranks = dict.fromkeys(nodes, 0)
    columns = collections.defaultdict(list)
    for node in reversed(postorder):
        rank = ranks.pop(node)
        columns[rank].append(node)
        for child in outputs[node]:
            if child in ranks:
                ranks[child] = max(ranks[child], rank + 1)
    return [columns[i] for i in range(len(columns))]


class PipelineGraph:

    node_color = {
        "ColorCamera": (241, 148, 138),
        "MonoCamera": (243, 243, 243),
        "ImageManip": (174, 214, 241),
        "VideoEncoder": (190, 190, 190),

        "NeuralNetwork": (171, 235, 198),
        "DetectionNetwork": (171, 235, 198),
        "MobileNetDetectionNetwork": (171, 235, 198),
        "MobileNetSpatialDetectionNetwork": (171, 235, 198),
        "YoloDetectionNetwork": (171, 235, 198),
        "YoloSpatialDetectionNetwork": (171, 235, 198),
        "SpatialDetectionNetwork": (171, 235, 198),

        "SPIIn": (242, 215, 213),
        "XLinkIn": (242, 215, 213),

        "SPIOut": (230, 176, 170),
        "XLinkOut": (230, 176, 170),

        "Script": (249, 231, 159),

        "StereoDepth": (215, 189, 226),
        "SpatialLocationCalculator": (215, 189, 226),

        "EdgeDetector": (248, 196, 113),
        "FeatureTracker": (248, 196, 113),
        "ObjectTracker": (248, 196, 113),
        "IMU": (248, 196, 113)
    }
    default_node_color = (190, 190, 190)  # For node types that does not appear in 'node_color'
    process = None
    links: Dict[str, Dict[str, Any]]

    def __init__(self):
        # handle SIGINT to make the app terminate on CTRL+C
        signal.signal(signal.SIGINT, signal.SIG_DFL)

        QtCore.QCoreApplication.setAttribute(QtCore.Qt.AA_EnableHighDpiScaling)

        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(["DepthAI Pipeline Graph"])

        # create node graph controller.
        self.graph = NodeGraph()
        self.graph.set_background_color(255,255,255)

        self.graph.register_node(DepthaiNode)

        self.properties_bin = PropertiesBinWidget(node_graph=self.graph)
        self.properties_bin.setWindowFlags(QtCore.Qt.Tool)
        self.graph.node_double_clicked.connect(lambda node: self.properties_bin.show())

        menu = self.graph.context_menu()
        menu.add_command('Save graph...', self._save_dialog, 'Ctrl+S')
        menu.add_command('Load graph...', self._load_dialog, 'Ctrl+O')

        # show the node graph widget.
        self.graph_widget = self.graph.widget
        self.graph_widget.resize(1100, 800)
        self.lazy_updated = False
        self.nodes = {}
        self.node_names = {}  # Node id -> variable name, filled by "run -var"

    def _save_dialog(self, graph):
        path = graph.save_dialog()
        if path:
            try:
                graph.save_session(path)
            except OSError as e:  # An exception in a Qt slot aborts the program
                graph.message_dialog(str(e), "Could not save the graph")

    def _load_dialog(self, graph):
        path = graph.load_dialog()
        if path:
            try:
                self.load_session(path)
            except (OSError, ValueError) as e:
                graph.message_dialog(str(e), "Could not load the graph")

    def load_session(self, path):
        text = Path(path).read_text()
        # Loading clears the open graph, so try the file on a spare graph first.
        trial = NodeGraph()
        trial.register_node(DepthaiNode)
        try:
            session = json.loads(text)
            trial.deserialize_session(session)
            valid = 0 < len(session['nodes']) == len(trial.all_nodes())  # Nodes of unknown types are skipped
        except Exception:  # NodeGraphQt does not validate: a bad file can raise anything
            valid = False
        if not valid:
            raise ValueError(f"{path} is not a saved graph. Open schema and log files with 'pipeline_graph from_file'.")
        # A saved graph is static: stop updating the nodes it replaces, and keep the saved positions.
        self.nodes = {}
        self.lazy_updated = True
        for node in self.graph.all_nodes():
            for port in node.input_ports() + node.output_ports():
                port.unlock()  # NodeGraphQt cannot clear locked ports
        self.graph.deserialize_session(session)
        self._reset_view()

    def _reset_view(self):
        self.graph.fit_to_selection()
        self.graph.set_zoom(-0.9)
        self.graph.clear_selection()
        self.graph.clear_undo_stack()

    def cmd_tool(self, args):
        if args.action == "load":
            self.graph_widget.show()
            try:
                self.load_session(args.json_file)
            except (OSError, ValueError) as e:
                exit(str(e))
            exit(self.app.exec_())

        else:
            if args.action == "run":
                os.environ["PYTHONUNBUFFERED"] = "1"
                os.environ["DEPTHAI_PIPELINE_DEBUGGING"] = "1"
                os.environ["DEPTHAI_LEVEL"] = "trace"

                command = args.command.split()
                if args.use_variable_names:
                    has_python = re.fullmatch(r"python[\d.]*(\.exe)?", Path(command[0]).name)
                    python = command.pop(0) if has_python else "python"
                    runner = str(Path(__file__).with_name("_run_named.py"))
                    command = [python, runner, args.pipeline_name] + command

                self.process = subprocess.Popen(command, shell=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

                schema_str = None
                record_output = "" # Save the output and print it in case something went wrong
                while True:
                    if self.process.poll() is not None: break
                    line = self.process.stdout.readline()
                    record_output += line
                    if args.verbose:
                        print(line.rstrip('\n'))
                    # we are looking for  a line:  ... [debug] Schema dump: {"connections":[{"node1Id":1...
                    match = re.match(r'.* Full schema dump: (.*)', line)
                    if match:
                        schema_str = match.group(1)
                        print("Pipeline schema retrieved")
                        break
                        # TODO(themarpe) - expose "do kill" now
                        # # print(schema_str)
                        # if not args.do_not_kill:
                        #     print("Terminating program...")
                        #     process.terminate()
                    elif args.use_variable_names:
                        match = re.match(r'Node name: (\d+) ([\w.]+)', line)
                        if match:
                            self.node_names[int(match.group(1))] = match.group(2)
                print("Program exited.")
                if schema_str is None:
                    if not args.verbose:
                        print(record_output)
                    print("\nSomething went wrong, the schema could not be extracted")
                    exit(1)
                schema = json.loads(schema_str)

            elif args.action == "from_file":
                with open(args.schema_file, "r") as schema_file:
                    # schema_file is either:
                    # 1) a Json file generated by a call to pipeline.serializeToJson(),
                    # 2) a log file generated by running the user program with DEPTHAI_LEVEL set to debug

                    # Are we in case 1) ?
                    try:
                        schema = json.load(schema_file)
                        if 'pipeline' not in schema:
                            print(f"Json file '{args.schema_file}' is missing 'pipeline' key")
                            exit(1)
                        schema = schema['pipeline']
                        print("Pipeline schema retrieved")
                    except json.decoder.JSONDecodeError:
                        # schema_file is not a Json file, so we are probably in case 2)
                        # we are looking for  a line:  ... [debug] Schema dump: {"connections":[{"node1Id":1...
                        schema_file.seek(0) # Rewind the file
                        while True:
                            line = schema_file.readline()
                            if len(line) == 0:
                                # End of file
                                print("\nSomething went wrong, the schema could not be extracted")
                                exit(1)
                            match = re.match(r'.* Full schema dump: (.*)', line)
                            if match:
                                schema_str = match.group(1)
                                print("Pipeline schema retrieved")
                                break
                        schema = json.loads(schema_str)

            if args.action == "run" and args.verbose:
                print('Schema:', schema)

            self.create_graph(schema)

    def new_trace_log(self, msg):
        self.new_trace_text(msg.payload)

    def new_trace_text(self, txt):
        # we are looking for  a line: EV:  ...
        match = re.search(r'Pipeline state update: ({.*})', txt.rstrip('\n'))
        if match:
            new_state_str = match.group(1)
            new_state = PipelineState.fromJSON(json.loads(new_state_str))
            for node_id, node_state in new_state.nodeStates.items():
                node = self.nodes.get(node_id)  # Loading a graph can replace self.nodes meanwhile
                if node:
                    node.new_state(node_state)

    def traceEventReader(self):
        # local_event_buffer = []
        while self.process.poll() is None:
            line = self.process.stdout.readline()
            self.new_trace_text(line)

    def create_graph(self, schema: Dict, device=None):

        dai_connections = schema['connections']
        dai_bridges = schema['bridges']

        # A pipeline may already contain a cycle when another link is added.
        # NodeGraphQt's default connection check can loop in that case.
        self.graph.set_acyclic(False)
        self.ports: List[NodePort] = []
        for n in schema['nodes']:
            node_id = n[0]
            dict_n = n[1]

            if dict_n['name'] in ['NodeGroup', 'DeviceNodeGroup']:
                continue

            dict_n['ioInfo'] = [el[1] for el in dict_n['ioInfo']]

            node_name = f"{dict_n['name']}({self.node_names.get(node_id, node_id)})"

            # Create the node
            qt_node = self.graph.create_node('dai.DepthaiNode',
                                             name=node_name,
                                             selected=False,
                                             color=self.node_color.get(dict_n['name'], self.default_node_color),
                                             text_color=(0,0,0),
                                             push_undo=False)
            self.nodes[node_id] = qt_node

            # Alphabetic order
            ioInfo = list(sorted(dict_n['ioInfo'], key = lambda el: el['name']))

            for dict_io in ioInfo:
                p = NodePort()
                p.name = dict_io['name']
                p.type = dict_io['type'] # Input/Output
                p.node = qt_node
                p.dai_node = n[1]
                p.id = str(dict_io['id'])
                p.group_name = dict_io['group']
                p.blocking = dict_io['blocking']
                p.queue_size = dict_io['queueSize']
                self.ports.append(p)

            if 'XLinkIn' in dict_n['name']:
                p = NodePort()
                p.name = 'xlinkIn'
                p.type = NodePort.TYPE_INPUT
                p.node = qt_node
                p.dai_node = n[1]
                p.id = "-1"
                p.group_name = ""
                p.blocking = True
                p.queue_size = 0
                self.ports.append(p)
            elif 'XLinkOut' in dict_n['name']:
                p = NodePort()
                p.name = 'xlinkOut'
                p.type = NodePort.TYPE_OUTPUT
                p.node = qt_node
                p.dai_node = n[1]
                p.id = "-1"
                p.group_name = ""
                p.blocking = True
                p.queue_size = 0
                self.ports.append(p)


        self.links = dict()
        for i, c in enumerate(dai_connections):
            src_node_id = c["node1Id"]
            src_name = c["node1Output"]
            src_group = c["node1OutputGroup"]
            dst_node_id = c["node2Id"]
            dst_name = c["node2Input"]
            dst_group = c["node2InputGroup"]

            src_port = [p for p in self.ports if p.find_node(src_node_id, src_group, src_name)][0]
            dst_port = [p for p in self.ports if p.find_node(dst_node_id, dst_group, dst_name)][0]

            if src_port.create():  # Output
                new_port_index = len(src_port.node.output_ports())
                port_label = f"[  ?   | {src_port.nice_name()}]"
                src_port.port = src_port.node.add_output(name=port_label, color=(204, 204, 204), painter_func=draw_circle_port)
                src_port.index = new_port_index
                src_port.node.out_ports.append(src_port)
            if dst_port.create(): # Input
                port_color = (204, 204, 204)
                port_shape_func = draw_square_port if dst_port.blocking else draw_circle_port
                port_label = f"[  ?   | ?/{dst_port.queue_size}] {dst_port.nice_name()}"
                new_port_index = len(dst_port.node.input_ports())
                dst_port.port = dst_port.node.add_input(name=port_label, color=port_color, multi_input=True, painter_func=port_shape_func)
                dst_port.index = new_port_index
                dst_port.node.in_ports.append(dst_port)

            link = src_port.port.connect_to(dst_port.port, push_undo=False)

            if dst_port.id not in self.links:
                self.links[dst_port.id] = {}
            self.links[dst_port.id][src_port.id] = link

        for n1, n2 in dai_bridges:
            src_ports = [p for p in self.ports if p.id == "-1" and p.type == p.TYPE_OUTPUT and p.dai_node['id'] == n1]
            dst_ports = [p for p in self.ports if p.id == "-1" and p.type == p.TYPE_INPUT and p.dai_node['id'] == n2]
            if src_ports and dst_ports:
                src_port = src_ports[0]
                dst_port = dst_ports[0]
                if src_port.create():  # Output
                    src_port.port = src_port.node.add_output(name=src_port.nice_name(), color=(50,225,50))
                if dst_port.create(): # Input
                    port_color = (50, 255, 50)
                    dst_port.port = dst_port.node.add_input(name=dst_port.nice_name(), color=port_color, multi_input=True)

                link = src_port.port.connect_to(dst_port.port, push_undo=False)

                if dst_port.id not in self.links:
                    self.links[dst_port.id] = {}
                self.links[dst_port.id][src_port.id] = link

        # Lock the ports
        for node in self.graph.all_nodes():
            for p in node.input_ports() + node.output_ports():  # BaseNode.*_ports() 
                p.lock()  # Port.lock(): prevent connect/disconnect

        self.graph_widget.show()
        self._position_nodes()
        self._reset_view()
        self.graph.set_grid_mode(False)

        self.app.processEvents()

        if self.process is not None: # Arg tool
            reading_thread = Thread(target=self.traceEventReader, args=())
            reading_thread.start()
        elif device is not None:
            if dai is None:
                raise RuntimeError(
                    "depthai is required for live device tracing; install depthai or use 'run'/'from_file'."
                )
            # device.setLogOutputLevel(dai.LogLevel.TRACE)
            device.setLogLevel(dai.LogLevel.TRACE)
            device.addLogCallback(self.new_trace_log)

    def _position_nodes(self):
        x = 0
        for column in _layout_columns(self.graph.all_nodes()):
            y = 0
            for node in column:
                node.set_property('pos', [x, y], push_undo=False)
                y += node.view.height + 60
            x += max(node.view.width for node in column) + 100

    def update(self): # Called by main loop (on main Thread)
        for _, node in self.nodes.items():
            node.update_state()

        self.app.processEvents()
        if not self.lazy_updated:
            self.lazy_updated = True
            self._position_nodes()

def main():
    parser = ArgumentParser()
    subparsers = parser.add_subparsers(help="Action", required=True, dest="action")

    run_parser = subparsers.add_parser("run",
                                       help="Run your depthai program to create the corresponding pipeline graph")
    run_parser.add_argument('command', type=str,
                            help="The command with its arguments between ' or \" (ex: python script.py -i file)")
    run_parser.add_argument("-dnk", "--do_not_kill", action="store_true",
                            help="Don't terminate the command when the schema string has been retrieved")
    run_parser.add_argument("-var", "--use_variable_names", action="store_true",
                            help="Use the variable names from the python code to name the graph nodes")
    run_parser.add_argument("-p", "--pipeline_name", type=str, default="pipeline",
                            help="Name of the pipeline variable in the python code (default=%(default)s)")
    run_parser.add_argument('-v', '--verbose', action="store_true",
                            help="Show on the console the command output")

    from_file_parser = subparsers.add_parser("from_file",
                                             help="Create the pipeline graph by parsing a file containing the schema (log file generated with DEPTHAI_LEVEL=debug or Json file generated by pipeline.serializeToJSon())")
    from_file_parser.add_argument("schema_file",
                                  help="Path of the file containing the schema")

    load_parser = subparsers.add_parser("load", help="Load a previously saved pipeline graph")
    load_parser.add_argument("json_file",
                             help="Path of the .json file")
    args = parser.parse_args()

    p = PipelineGraph()
    p.cmd_tool(args)

    while True:
        p.update()
        time.sleep(0.001)

# Run as standalone tool
if __name__ == "__main__":
    main()
