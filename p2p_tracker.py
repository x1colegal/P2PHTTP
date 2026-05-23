#!/usr/bin/env python3
import argparse
import json
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse


PEER_TTL = 60
MAX_BODY_BYTES = 64 * 1024


class TrackerState:
    def __init__(self, ttl):
        self.ttl = ttl
        self.peers = {}
        self.lock = threading.RLock()

    def announce(self, peer):
        peer = normalize_peer(peer)
        with self.lock:
            self.peers[peer] = time.time()
            self.prune_locked()
            return self.peer_list_locked(exclude=peer)

    def peer_list(self):
        with self.lock:
            self.prune_locked()
            return self.peer_list_locked()

    def prune_locked(self):
        now = time.time()
        expired = [peer for peer, seen in self.peers.items() if now - seen > self.ttl]
        for peer in expired:
            self.peers.pop(peer, None)

    def peer_list_locked(self, exclude=None):
        return sorted(peer for peer in self.peers if peer != exclude)


def normalize_peer(peer):
    if not peer:
        raise ValueError("empty peer")
    peer = peer.strip().rstrip("/")
    parsed = urlparse(peer)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"invalid peer: {peer}")
    return peer


def read_json(handler):
    length = int(handler.headers.get("Content-Length", "0") or "0")
    if length > MAX_BODY_BYTES:
        raise ValueError("request body too large")
    raw = handler.rfile.read(length) if length else b"{}"
    return json.loads(raw.decode("utf-8"))


def make_handler(state):
    class TrackerHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "P2PTracker/0.1"

        def do_GET(self):
            if self.path == "/health":
                self.write_json(HTTPStatus.OK, {"ok": True, "peers": len(state.peer_list())})
                return
            if self.path == "/peers":
                self.write_json(HTTPStatus.OK, {"peers": state.peer_list()})
                return
            self.write_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})

        def do_POST(self):
            if self.path != "/announce":
                self.write_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
                return
            try:
                payload = read_json(self)
                peers = state.announce(payload.get("url", ""))
                self.write_json(HTTPStatus.OK, {"peers": peers})
            except (ValueError, json.JSONDecodeError) as exc:
                self.write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def write_json(self, status, payload):
            body = json.dumps(payload, ensure_ascii=True, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            print(
                f"{self.address_string()} - - [{self.log_date_time_string()}] "
                + fmt % args
            )

    return TrackerHandler


def parse_args():
    parser = argparse.ArgumentParser(description="Simple tracker for P2PHTTP")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7999)
    parser.add_argument("--ttl", type=float, default=PEER_TTL)
    return parser.parse_args()


def main():
    args = parse_args()
    state = TrackerState(args.ttl)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print(f"P2P tracker listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
