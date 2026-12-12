"""Serve a read-only test repository over the disposable engine's bridge."""

import subprocess
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from oduflow.docker_ops.client import get_client


@contextmanager
def serve_repo(repo):
    class UploadPack(BaseHTTPRequestHandler):
        def reply(self, kind, data):
            self.send_response(200)
            self.send_header("Content-Type", "application/x-git-upload-pack-" + kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path != "/fixture.git/info/refs?service=git-upload-pack":
                return self.send_error(404)
            refs = subprocess.check_output(
                [
                    "git",
                    "upload-pack",
                    "--stateless-rpc",
                    "--advertise-refs",
                    str(repo),
                ],
                timeout=10,
            )
            self.reply("advertisement", b"001e# service=git-upload-pack\n0000" + refs)

        def do_POST(self):
            if self.path != "/fixture.git/git-upload-pack":
                return self.send_error(404)
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 65536:
                return self.send_error(413)
            result = subprocess.check_output(
                ["git", "upload-pack", "--stateless-rpc", str(repo)],
                input=self.rfile.read(size),
                timeout=10,
            )
            self.reply("result", result)

    gateway = get_client().networks.get("bridge").attrs["IPAM"]["Config"][0]["Gateway"]
    with ThreadingHTTPServer((gateway, 0), UploadPack) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://{gateway}:{httpd.server_port}/fixture.git"
        finally:
            httpd.shutdown()
            thread.join()
