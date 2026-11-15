#!/usr/bin/env python3
"""Plain-HTTP localhost proxy to a bearer-protected HTTPS vLLM endpoint.

The batch runner reaches vLLM at http://localhost:<port>/v1, so a remote
endpoint that needs `Authorization: Bearer <token>` (an Autoresearch node's
exposed port) sits behind this proxy on the same local port:

    TOKEN=... python3 scripts/python/bearer_proxy.py --port 8000 \
        --upstream https://ept-xxxx.givemeanode.io --token-env TOKEN

Responses stream through as they arrive, so SSE (stream=True) works.
"""

import argparse
import http.client
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "authorization",
}


def make_handler(upstream: urllib.parse.SplitResult, token: str, timeout: float):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def _forward(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_HEADERS}
            headers["Authorization"] = f"Bearer {token}"
            conn = http.client.HTTPSConnection(upstream.netloc, timeout=timeout)
            try:
                conn.request(self.command, upstream.path.rstrip("/") + self.path, body, headers)
                resp = conn.getresponse()
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() not in HOP_HEADERS and k.lower() != "content-length":
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                while chunk := resp.read1(65536):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (OSError, http.client.HTTPException) as e:
                try:
                    self.send_error(502, f"upstream error: {e}")
                except OSError:
                    pass
            finally:
                conn.close()

        do_GET = do_POST = do_PUT = do_DELETE = _forward

        def log_message(self, fmt, *args):
            if os.environ.get("BEARER_PROXY_VERBOSE"):
                super().log_message(fmt, *args)

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--upstream", required=True, help="https://host[/prefix]")
    ap.add_argument("--token-env", required=True, help="env var holding the bearer token")
    ap.add_argument("--timeout", type=float, default=900.0)
    args = ap.parse_args()
    token = os.environ.get(args.token_env)
    if not token:
        sys.exit(f"bearer_proxy: ${args.token_env} is empty")
    upstream = urllib.parse.urlsplit(args.upstream)
    if upstream.scheme != "https":
        sys.exit("bearer_proxy: --upstream must be https://")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(upstream, token, args.timeout))
    server.daemon_threads = True
    print(f"bearer_proxy: 127.0.0.1:{args.port} -> {args.upstream}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
