#!/usr/bin/env python3
"""Serve the staged public Pages payload for browser checks."""
from pathlib import Path
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from tempfile import TemporaryDirectory
import argparse
from stage import stage

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--port', type=int, default=8766)
args = parser.parse_args()
with TemporaryDirectory(prefix='am-browser-e2e-') as tmp:
    output = Path(tmp) / 'public'
    stage(output)
    class QuietHandler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(output), **kw)
        def log_message(self, *args):
            pass
    ThreadingHTTPServer(('127.0.0.1', args.port), QuietHandler).serve_forever()
