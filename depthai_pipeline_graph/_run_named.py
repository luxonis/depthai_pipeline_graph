"""Run a script and print the variable name and id of each node it creates.

Usage: python _run_named.py PIPELINE_NAME SCRIPT [ARGS...]
Started by path, so the script's Python does not need this package.
"""
import linecache
import os
import re
import runpy
import sys

pipeline_name = sys.argv[1]
sys.argv = sys.argv[2:]
sys.path[0] = os.path.dirname(os.path.realpath(sys.argv[0]))

import depthai as dai  # Imported here so that it is found the way the script finds it

# A line with two create() calls does not tell which node has the name.
assignment = re.compile(rf"\s*([\w.]+)\s*(?::[^=]*)?=\s*{re.escape(pipeline_name)}\.create\((?!.*\.create\()")
create = dai.Pipeline.create


def named_create(self, *args, **kwargs):
    node = create(self, *args, **kwargs)
    caller = sys._getframe(1)
    match = assignment.match(linecache.getline(caller.f_code.co_filename, caller.f_lineno))
    if match:
        print(f"Node name: {node.id} {match.group(1)}", flush=True)
    return node


dai.Pipeline.create = named_create
runpy.run_path(os.path.abspath(sys.argv[0]), run_name="__main__")
