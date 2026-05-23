#!/usr/bin/env python3
import argparse
import json
import math
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen


MAX_BODY_BYTES = 10 * 1024 * 1024
CHUNK_SIZE = 256 * 1024
REQUEST_TIMEOUT = 2.5


class NodeState:
    def __init__(self, self_url, peers=None):
        self.self_url = normalize_peer(self_url)
        self.peers = set()
        self.objects = {}
        self.lock = threading.RLock()

        for peer in peers or []:
            self.add_peer(peer)

    def add_peer(self, peer):
        peer = normalize_peer(peer)
        if peer and peer != self.self_url:
            with self.lock:
                self.peers.add(peer)

    def peer_list(self):
        with self.lock:
            return sorted(self.peers)

    def put_object(self, key, body, content_type):
        with self.lock:
            self.objects[key] = {
                "body": body,
                "content_type": content_type or "application/octet-stream",
                "updated_at": time.time(),
            }

    def get_object(self, key):
        with self.lock:
            return self.objects.get(key)

    def delete_object(self, key):
        with self.lock:
            return self.objects.pop(key, None) is not None

    def object_keys(self):
        with self.lock:
            return sorted(self.objects)

    def object_meta(self, key):
        obj = self.get_object(key)
        if obj is None:
            return None
        return {
            "key": key,
            "bytes": len(obj["body"]),
            "content_type": obj.get("content_type", "application/octet-stream"),
            "updated_at": obj.get("updated_at"),
        }

    def get_chunk(self, key, index, total):
        obj = self.get_object(key)
        if obj is None:
            return None
        body = obj["body"]
        if total <= 0:
            raise ValueError("invalid chunk total")
        if index < 0 or index >= total:
            raise ValueError("invalid chunk index")
        chunk_size = math.ceil(len(body) / total) if body else 1
        start = index * chunk_size
        end = min(start + chunk_size, len(body))
        return {
            "body": body[start:end],
            "content_type": obj.get("content_type", "application/octet-stream"),
            "start": start,
            "end": end,
            "size": len(body),
        }


def normalize_peer(peer):
    if not peer:
        return ""
    peer = peer.strip().rstrip("/")
    parsed = urlparse(peer)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"invalid peer: {peer}")
    return peer


def read_json(handler):
    raw = read_body(handler)
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc


def read_body(handler):
    length = int(handler.headers.get("Content-Length", "0") or "0")
    if length > MAX_BODY_BYTES:
        raise ValueError("request body too large")
    return handler.rfile.read(length) if length else b""


def fetch_from_peer(peer, key):
    url = f"{peer}/objects/{quote(key)}"
    req = Request(url, headers={"X-P2P-Full": "1"})
    try:
        with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
            body = response.read(MAX_BODY_BYTES + 1)
            if len(body) > MAX_BODY_BYTES:
                return None
            return {
                "body": body,
                "content_type": response.headers.get_content_type(),
                "source": peer,
            }
    except HTTPError as exc:
        if exc.code == HTTPStatus.NOT_FOUND:
            return None
        return None
    except URLError:
        return None
    except TimeoutError:
        return None


def fetch_meta_from_peer(peer, key):
    url = f"{peer}/meta/{quote(key)}"
    try:
        with urlopen(url, timeout=REQUEST_TIMEOUT) as response:
            return json.loads(response.read(MAX_BODY_BYTES).decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
        return None


def fetch_chunk_from_peer(peer, key, index, total):
    url = f"{peer}/chunks/{quote(key)}?index={index}&total={total}"
    try:
        with urlopen(url, timeout=REQUEST_TIMEOUT) as response:
            body = response.read(MAX_BODY_BYTES + 1)
            if len(body) > MAX_BODY_BYTES:
                return None
            return body
    except (HTTPError, URLError, TimeoutError):
        return None


def replicate_to_peer(peer, key, body, content_type):
    url = f"{peer}/objects/{quote(key)}"
    req = Request(
        url,
        data=body,
        method="PUT",
        headers={
            "Content-Type": content_type or "application/octet-stream",
            "X-P2P-No-Replicate": "1",
        },
    )
    try:
        with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
            return 200 <= response.status < 300
    except (HTTPError, URLError, TimeoutError):
        return False


def announce_to_peer(peer, self_url):
    payload = json.dumps({"url": self_url}).encode("utf-8")
    req = Request(
        f"{peer}/peers",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
            return 200 <= response.status < 300
    except (HTTPError, URLError, TimeoutError):
        return False


def fetch_tracker_peers(tracker, self_url):
    tracker = tracker.rstrip("/")
    try:
        with urlopen(f"{tracker}/peers", timeout=REQUEST_TIMEOUT) as response:
            payload = json.loads(response.read(MAX_BODY_BYTES).decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
        return []

    peers = []
    for peer in payload.get("peers", []):
        try:
            peer = normalize_peer(peer)
        except ValueError:
            continue
        if peer != self_url:
            peers.append(peer)
    return peers


def announce_to_tracker(tracker, self_url):
    tracker = tracker.rstrip("/")
    payload = json.dumps({"url": self_url}).encode("utf-8")
    req = Request(
        f"{tracker}/announce",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
            body = response.read(MAX_BODY_BYTES)
            if not 200 <= response.status < 300:
                return []
            payload = json.loads(body.decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
        return []

    peers = []
    for peer in payload.get("peers", []):
        try:
            peer = normalize_peer(peer)
        except ValueError:
            continue
        if peer != self_url:
            peers.append(peer)
    return peers


def start_tracker_loop(state, trackers, interval):
    if not trackers:
        return

    def run():
        while True:
            for tracker in trackers:
                peers = announce_to_tracker(tracker, state.self_url)
                for peer in peers:
                    state.add_peer(peer)
            time.sleep(interval)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()


def make_handler(state):
    class P2PHTTPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "P2PHTTP/0.1"

        def do_GET(self):
            try:
                if self.path == "/health":
                    self.write_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "self": state.self_url,
                            "peers": len(state.peer_list()),
                            "objects": len(state.object_keys()),
                        },
                    )
                    return

                if self.path == "/peers":
                    self.write_json(HTTPStatus.OK, {"peers": state.peer_list()})
                    return

                if self.path == "/objects":
                    self.write_json(HTTPStatus.OK, {"objects": state.object_keys()})
                    return

                meta_key = self.prefixed_key("/meta/")
                if meta_key is not None:
                    meta = state.object_meta(meta_key)
                    if meta is None:
                        self.write_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                        return
                    self.write_json(HTTPStatus.OK, meta)
                    return

                chunk_key = self.prefixed_key("/chunks/")
                if chunk_key is not None:
                    self.write_chunk(chunk_key)
                    return

                plan_key = self.prefixed_key("/plan/")
                if plan_key is not None:
                    self.write_json(HTTPStatus.OK, self.chunk_plan(plan_key))
                    return

                key = self.object_key()
                if key is not None:
                    if self.headers.get("X-P2P-Full") == "1":
                        obj = state.get_object(key)
                    else:
                        obj = self.lookup_swarm_object(key)
                    if obj is None:
                        self.write_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                        return
                    self.write_bytes(
                        HTTPStatus.OK,
                        obj["body"],
                        obj.get("content_type", "application/octet-stream"),
                        extra_headers={"X-P2P-Source": obj.get("source", "local")},
                    )
                    return

                self.write_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
            except ValueError as exc:
                self.write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def do_POST(self):
            try:
                if self.path == "/peers":
                    payload = read_json(self)
                    state.add_peer(payload.get("url", ""))
                    self.write_json(HTTPStatus.CREATED, {"peers": state.peer_list()})
                    return
                self.write_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
            except ValueError as exc:
                self.write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def do_PUT(self):
            try:
                key = self.object_key()
                if key is None:
                    self.write_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
                    return

                body = read_body(self)
                content_type = self.headers.get_content_type()
                state.put_object(key, body, content_type)

                replicated = []
                if self.headers.get("X-P2P-No-Replicate") != "1":
                    for peer in state.peer_list():
                        if replicate_to_peer(peer, key, body, content_type):
                            replicated.append(peer)

                self.write_json(
                    HTTPStatus.CREATED,
                    {"key": key, "bytes": len(body), "replicated_to": replicated},
                )
            except ValueError as exc:
                self.write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def do_DELETE(self):
            key = self.object_key()
            if key is None:
                self.write_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
                return
            deleted = state.delete_object(key)
            status = HTTPStatus.OK if deleted else HTTPStatus.NOT_FOUND
            self.write_json(status, {"key": key, "deleted": deleted})

        def object_key(self):
            return self.prefixed_key("/objects/")

        def prefixed_key(self, prefix):
            parsed = urlparse(self.path)
            if not parsed.path.startswith(prefix):
                return None
            key = unquote(parsed.path[len(prefix) :])
            if not key:
                raise ValueError("empty key")
            return key

        def write_chunk(self, key):
            query = parse_qs(urlparse(self.path).query)
            index = int((query.get("index") or ["-1"])[0])
            total = int((query.get("total") or ["0"])[0])
            chunk = state.get_chunk(key, index, total)
            if chunk is None:
                self.write_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            content_range = f"bytes */{chunk['size']}"
            if chunk["size"]:
                content_range = f"bytes {chunk['start']}-{chunk['end'] - 1}/{chunk['size']}"
            self.write_bytes(
                HTTPStatus.OK,
                chunk["body"],
                chunk["content_type"],
                extra_headers={
                    "X-P2P-Chunk-Index": str(index),
                    "X-P2P-Chunk-Total": str(total),
                    "Content-Range": content_range,
                },
            )

        def chunk_plan(self, key):
            meta = state.object_meta(key)
            if meta is None:
                for peer in state.peer_list():
                    meta = fetch_meta_from_peer(peer, key)
                    if meta is not None:
                        break

            if meta is None:
                return {"key": key, "found": False, "chunks": []}

            size = int(meta["bytes"])
            total = max(1, math.ceil(size / CHUNK_SIZE))
            swarm = [state.self_url] + state.peer_list()
            chunks = []

            for index in range(total):
                chunks.append(
                    {
                        "index": index,
                        "preferred_peer": swarm[index % len(swarm)],
                        "fallbacks": [peer for peer in swarm if peer != swarm[index % len(swarm)]],
                    }
                )

            return {
                "key": key,
                "found": True,
                "bytes": size,
                "chunk_size": CHUNK_SIZE,
                "swarm": swarm,
                "chunks": chunks,
            }

        def lookup_remote_object(self, key):
            for peer in state.peer_list():
                found = fetch_from_peer(peer, key)
                if found is not None:
                    state.put_object(key, found["body"], found["content_type"])
                    return found
            return None

        def lookup_swarm_object(self, key):
            local = state.get_object(key)
            if not state.peer_list():
                return local

            meta = state.object_meta(key)
            if meta is None:
                for peer in state.peer_list():
                    meta = fetch_meta_from_peer(peer, key)
                    if meta is not None:
                        break
            if meta is None:
                return None

            size = int(meta["bytes"])
            total = max(1, math.ceil(size / CHUNK_SIZE))
            swarm = [state.self_url] + state.peer_list()
            chunks = []

            for index in range(total):
                chunk = self.read_swarm_chunk(key, index, total, swarm)
                if chunk is None:
                    return local
                chunks.append(chunk)

            body = b"".join(chunks)
            if len(body) != size:
                return local
            content_type = meta.get("content_type", "application/octet-stream")
            state.put_object(key, body, content_type)
            return {"body": body, "content_type": content_type, "source": "swarm"}

        def read_swarm_chunk(self, key, index, total, swarm):
            owner = swarm[index % len(swarm)]
            order = [owner] + [peer for peer in swarm if peer != owner]

            for peer in order:
                if peer == state.self_url:
                    chunk = state.get_chunk(key, index, total)
                    if chunk is not None:
                        print(
                            f"chunk key={key} index={index}/{total} "
                            f"preferred={owner} served_by={peer}"
                        )
                        return chunk["body"]
                    continue

                chunk = fetch_chunk_from_peer(peer, key, index, total)
                if chunk is not None:
                    print(
                        f"chunk key={key} index={index}/{total} "
                        f"preferred={owner} served_by={peer}"
                    )
                    return chunk
                print(
                    f"chunk key={key} index={index}/{total} "
                    f"preferred={owner} failed_peer={peer}"
                )
            return None

        def write_json(self, status, payload):
            body = json.dumps(payload, ensure_ascii=True, indent=2).encode("utf-8")
            self.write_bytes(status, body, "application/json; charset=utf-8")

        def write_bytes(self, status, body, content_type, extra_headers=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            print(
                f"{self.address_string()} - - [{self.log_date_time_string()}] "
                + fmt % args
            )

    return P2PHTTPHandler


def parse_args():
    parser = argparse.ArgumentParser(description="HTTP/1.1 peer-to-peer in Python")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--peer", action="append", default=[], help="URL of another peer")
    parser.add_argument("--tracker", action="append", default=[], help="Tracker URL")
    parser.add_argument("--tracker-interval", type=float, default=10)
    return parser.parse_args()


def main():
    args = parse_args()
    self_url = f"http://{args.host}:{args.port}"
    tracker_peers = []
    for tracker in args.tracker:
        tracker_peers.extend(fetch_tracker_peers(tracker, self_url))
    state = NodeState(self_url, [*args.peer, *tracker_peers])
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))

    print(f"P2PHTTP listening on {state.self_url}")
    for tracker in args.tracker:
        peers = announce_to_tracker(tracker, state.self_url)
        for peer in peers:
            state.add_peer(peer)
        print(f"tracker: {tracker.rstrip('/')}")
    for peer in state.peer_list():
        print(f"peer: {peer}")
        if announce_to_peer(peer, state.self_url):
            print(f"announced to: {peer}")
    start_tracker_loop(state, args.tracker, args.tracker_interval)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
