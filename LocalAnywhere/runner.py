"""Runs one WSGI app on a local port. Used by LocalAnywhere.

usage: python runner.py <folder> <module[:object]> <port>
"""
import importlib
import os
import sys
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

folder, spec, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
sys.path.insert(0, folder)
os.chdir(folder)
mod, _, attr = spec.partition(":")
attr = attr or "application"
app = getattr(importlib.import_module(mod), attr)


class Threaded(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class Quiet(WSGIRequestHandler):
    def log_message(self, fmt, *args):
        sys.stdout.write("%s - %s\n" % (self.address_string(), fmt % args))
        sys.stdout.flush()


httpd = make_server("127.0.0.1", port, app, server_class=Threaded, handler_class=Quiet)
print("serving %s:%s on http://127.0.0.1:%s/" % (mod, attr, port), flush=True)
httpd.serve_forever()
