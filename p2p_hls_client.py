#!/usr/bin/env python3
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import posixpath
import subprocess
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen


REQUEST_TIMEOUT = 10
MAX_BODY_BYTES = 25 * 1024 * 1024
CHUNK_SIZE = 256 * 1024
DEFAULT_WORKERS = 8
DEFAULT_PREFETCH = 4


class P2PSource:
    def fetch_object(self, key):
        raise NotImplementedError


class CachedSource(P2PSource):
    def __init__(self, source, max_items=128):
        self.source = source
        self.max_items = max_items
        self.cache = {}
        self.order = []
        self.inflight = set()
        self.lock = threading.RLock()

    def fetch_object(self, key):
        if self.max_items <= 0:
            return self.source.fetch_object(key)

        with self.lock:
            cached = self.cache.get(key)
            if cached is not None:
                return cached

        value = self.source.fetch_object(key)

        with self.lock:
            if key not in self.cache:
                self.cache[key] = value
                self.order.append(key)
                while len(self.order) > self.max_items:
                    old_key = self.order.pop(0)
                    self.cache.pop(old_key, None)
        return value

    def prefetch(self, key):
        if self.max_items <= 0:
            return
        with self.lock:
            if key in self.cache or key in self.inflight:
                return
            self.inflight.add(key)

        def run():
            try:
                self.fetch_object(key)
                print(f"prefetch ok key={key}")
            except Exception as exc:
                print(f"prefetch failed key={key}: {exc}")
            finally:
                with self.lock:
                    self.inflight.discard(key)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()


class NodeSource(P2PSource):
    def __init__(self, node):
        self.node = node.rstrip("/")

    def fetch_object(self, key):
        req = Request(f"{self.node}/objects/{quote(key)}")
        with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
            body = response.read(MAX_BODY_BYTES + 1)
            if len(body) > MAX_BODY_BYTES:
                raise ValueError("object is too large for the HLS proxy")
            return body, response.headers.get_content_type()


class DirectSwarmSource(P2PSource):
    def __init__(self, peers, trackers, workers):
        self.peers = []
        self.workers = workers
        for peer in peers:
            self.add_peer(peer)
        for tracker in trackers:
            for peer in fetch_tracker_peers(tracker):
                self.add_peer(peer)

    def add_peer(self, peer):
        peer = peer.strip().rstrip("/")
        if peer and peer not in self.peers:
            self.peers.append(peer)

    def fetch_object(self, key):
        if not self.peers:
            raise ValueError("no peers configured")

        meta = None
        for peer in self.peers:
            meta = fetch_peer_meta(peer, key)
            if meta:
                break
        if not meta:
            raise FileNotFoundError(key)

        size = int(meta["bytes"])
        total = max(1, math.ceil(size / CHUNK_SIZE))
        chunks = [None] * total

        max_workers = min(self.workers, total)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(self.fetch_chunk, key, index, total): index
                for index in range(total)
            }
            for future in as_completed(futures):
                index = futures[future]
                chunk = future.result()
                if chunk is None:
                    raise FileNotFoundError(f"chunk {index} de {key}")
                chunks[index] = chunk

        body = b"".join(chunks)
        if len(body) != size:
            raise ValueError(f"invalid size for {key}: {len(body)} != {size}")
        return body, meta.get("content_type", "application/octet-stream")

    def fetch_chunk(self, key, index, total):
        owner = self.peers[index % len(self.peers)]
        order = [owner] + [peer for peer in self.peers if peer != owner]

        for peer in order:
            chunk = fetch_peer_chunk(peer, key, index, total)
            if chunk is not None:
                print(
                    f"hls chunk key={key} index={index}/{total} "
                    f"preferred={owner} served_by={peer}"
                )
                return chunk
            print(
                f"hls chunk key={key} index={index}/{total} "
                f"preferred={owner} failed_peer={peer}"
            )
        return None


def fetch_tracker_peers(tracker):
    tracker = tracker.rstrip("/")
    try:
        with urlopen(f"{tracker}/peers", timeout=REQUEST_TIMEOUT) as response:
            payload = json.loads(response.read(MAX_BODY_BYTES).decode("utf-8"))
            return payload.get("peers", [])
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
        return []


def fetch_peer_meta(peer, key):
    try:
        with urlopen(f"{peer}/meta/{quote(key)}", timeout=REQUEST_TIMEOUT) as response:
            return json.loads(response.read(MAX_BODY_BYTES).decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
        return None


def fetch_peer_chunk(peer, key, index, total):
    url = f"{peer}/chunks/{quote(key)}?index={index}&total={total}"
    try:
        with urlopen(url, timeout=REQUEST_TIMEOUT) as response:
            body = response.read(MAX_BODY_BYTES + 1)
            if len(body) > MAX_BODY_BYTES:
                return None
            return body
    except (HTTPError, URLError, TimeoutError):
        return None


def is_playlist(key, content_type):
    return key.endswith(".m3u8") or content_type in {
        "application/vnd.apple.mpegurl",
        "application/x-mpegurl",
        "audio/mpegurl",
    }


def rewrite_playlist(body, key):
    text = body.decode("utf-8")
    base = posixpath.dirname("/" + key)
    rewritten = []

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            rewritten.append(line)
            continue
        if stripped.startswith("/hls/"):
            rewritten.append(stripped)
            continue
        parsed = urlparse(stripped)
        if parsed.scheme in {"http", "https"}:
            rewritten.append(line)
            continue
        child_key = posixpath.normpath(posixpath.join(base, stripped)).lstrip("/")
        rewritten.append(f"/hls/{child_key}")

    return ("\n".join(rewritten) + "\n").encode("utf-8")


def playlist_keys(body):
    keys = []
    for line in body.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped.startswith("/hls/"):
            continue
        key = unquote(urlparse(stripped).path[len("/hls/") :])
        if key:
            keys.append(key)
    return keys


def make_handler(source, prefetch_count):
    class HLSProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "P2PHLS/0.1"

        def do_GET(self):
            parsed = urlparse(self.path)
            if not parsed.path.startswith("/hls/"):
                self.write_bytes(HTTPStatus.NOT_FOUND, b"not found\n", "text/plain")
                return

            key = unquote(parsed.path[len("/hls/") :])
            try:
                body, content_type = source.fetch_object(key)
                if is_playlist(key, content_type):
                    body = rewrite_playlist(body, key)
                    content_type = "application/vnd.apple.mpegurl"
                    self.prefetch_playlist(body)
                self.write_bytes(HTTPStatus.OK, body, content_type)
            except HTTPError as exc:
                status = HTTPStatus.NOT_FOUND if exc.code == 404 else HTTPStatus.BAD_GATEWAY
                self.write_bytes(status, f"p2phttp error: {exc}\n".encode(), "text/plain")
            except (URLError, TimeoutError, ValueError, FileNotFoundError) as exc:
                self.write_bytes(
                    HTTPStatus.BAD_GATEWAY,
                    f"p2phttp unavailable: {exc}\n".encode(),
                    "text/plain",
                )

        def prefetch_playlist(self, body):
            if prefetch_count <= 0 or not hasattr(source, "prefetch"):
                return
            count = 0
            for key in playlist_keys(body):
                source.prefetch(key)
                count += 1
                if count >= prefetch_count:
                    break

        def write_bytes(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            print(
                f"{self.address_string()} - - [{self.log_date_time_string()}] "
                + fmt % args
            )

    return HLSProxyHandler


def parse_args():
    parser = argparse.ArgumentParser(description="HLS client for P2PHTTP via ffplay")
    parser.add_argument("--node", help="Local or remote aggregator P2PHTTP node")
    parser.add_argument("--peer", action="append", default=[], help="Direct P2PHTTP peer")
    parser.add_argument("--tracker", action="append", default=[], help="Tracker used for peer discovery")
    parser.add_argument("--key", required=True, help="P2PHTTP key of the .m3u8 manifest")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--ffplay", default="ffplay")
    parser.add_argument("--no-ffplay", action="store_true")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--cache-items", type=int, default=128)
    parser.add_argument("--prefetch", type=int, default=DEFAULT_PREFETCH)
    return parser.parse_args()


def main():
    args = parse_args()
    if args.peer or args.tracker:
        source = DirectSwarmSource(args.peer, args.tracker, max(1, args.workers))
        print(f"mode: direct P2P client ({len(source.peers)} peers)")
        for peer in source.peers:
            print(f"peer: {peer}")
    elif args.node:
        source = NodeSource(args.node)
        print(f"mode: via aggregator P2PHTTP node {args.node.rstrip('/')}")
    else:
        raise SystemExit("use --tracker/--peer for direct mode, or --node for aggregator mode")

    source = CachedSource(source, max_items=max(0, args.cache_items))
    server = ThreadingHTTPServer(
        (args.host, args.port),
        make_handler(source, max(0, args.prefetch)),
    )
    url = f"http://{args.host}:{args.port}/hls/{args.key.strip('/')}"
    print(f"HLS proxy: {url}")

    player = None
    if not args.no_ffplay:
        try:
            player = subprocess.Popen([args.ffplay, "-autoexit", url])
        except FileNotFoundError:
            print(f"{args.ffplay} not found; run manually: ffplay {url}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        server.server_close()
        if player and player.poll() is None:
            player.terminate()


if __name__ == "__main__":
    main()
