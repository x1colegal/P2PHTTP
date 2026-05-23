#!/usr/bin/env python3
import argparse
import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


REQUEST_TIMEOUT = 5


def wait_for_peer(url, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urlopen(f"{url}/health", timeout=1) as response:
                if response.status == 200:
                    return True
        except (HTTPError, URLError, TimeoutError):
            time.sleep(0.15)
    return False


def is_port_free(port, host="127.0.0.1"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((host, port)) != 0


def find_free_range(start, count, host="127.0.0.1"):
    port = start
    while port < 65000 - count:
        ports = range(port, port + count)
        if all(is_port_free(candidate, host) for candidate in ports):
            return port
        port += count + 1
    raise SystemExit("could not find a free port range")


def request_json(url):
    with urlopen(url, timeout=REQUEST_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def put_object(node, key, body):
    req = Request(
        f"{node}/objects/{quote(key)}",
        data=body,
        method="PUT",
        headers={"Content-Type": "application/octet-stream"},
    )
    with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def get_object(node, key):
    with urlopen(f"{node}/objects/{quote(key)}", timeout=REQUEST_TIMEOUT) as response:
        return response.read()


def start_peer(script, port, peers, tracker=None):
    cmd = [sys.executable, str(script), "--port", str(port)]
    for peer in peers:
        cmd.extend(["--peer", peer])
    if tracker:
        cmd.extend(["--tracker", tracker])
    return subprocess.Popen(cmd)


def start_tracker(script, port):
    return subprocess.Popen([sys.executable, str(script), "--port", str(port)])


def build_payload(size):
    seed = b"P2PHTTP-demo-"
    return (seed * ((size // len(seed)) + 1))[:size]


def parse_args():
    parser = argparse.ArgumentParser(description="Automated P2PHTTP demo")
    parser.add_argument("--peers", type=int, default=4, help="Number of peers")
    parser.add_argument("--base-port", type=int, default=8001)
    parser.add_argument("--tracker-port", type=int, default=7999)
    parser.add_argument("--tracker", action="store_true", help="Start and use a local tracker")
    parser.add_argument("--manual-peers", action="store_true", help="Connect peers with --peer instead of tracker-only discovery")
    parser.add_argument("--no-auto-port", action="store_true", help="Fail if the requested ports are busy")
    parser.add_argument("--key", default="demo-object")
    parser.add_argument("--size", type=int, default=220000, help="Object size in bytes")
    parser.add_argument("--startup-timeout", type=float, default=8)
    parser.add_argument("--keep-running", action="store_true")
    parser.add_argument("--leave-running", action="store_true", help="Do not terminate child processes on exit")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.peers < 1:
        raise SystemExit("--peers must be at least 1")

    root = Path(__file__).resolve().parent
    server_script = root / "p2phttp.py"
    tracker_script = root / "p2p_tracker.py"

    needed_ports = args.peers + (1 if args.tracker else 0)
    if args.no_auto_port:
        ports = [args.base_port + i for i in range(args.peers)]
        if args.tracker:
            ports.append(args.tracker_port)
        busy = [port for port in ports if not is_port_free(port)]
        if busy:
            raise SystemExit(f"busy ports: {busy}. Stop old peers or change --base-port.")
        base_port = args.base_port
        tracker_port = args.tracker_port
    else:
        search_start = min(args.tracker_port, args.base_port) if args.tracker else args.base_port
        first_port = find_free_range(search_start, needed_ports)
        tracker_port = first_port if args.tracker else args.tracker_port
        base_port = first_port + 1 if args.tracker else first_port

    tracker_url = f"http://127.0.0.1:{tracker_port}" if args.tracker else None
    nodes = [f"http://127.0.0.1:{base_port + i}" for i in range(args.peers)]
    processes = []

    try:
        if args.tracker:
            tracker_process = start_tracker(tracker_script, tracker_port)
            processes.append(tracker_process)
            if not wait_for_peer(tracker_url, args.startup_timeout):
                raise SystemExit(f"tracker did not start: {tracker_url}")
            print(f"tracker: {tracker_url}")

        for index, node in enumerate(nodes):
            peers = [] if args.tracker and not args.manual_peers else nodes[:index]
            port = base_port + index
            process = start_peer(server_script, port, peers, tracker_url)
            processes.append(process)
            time.sleep(0.1)
            if process.poll() is not None:
                raise SystemExit(f"peer exited before startup: {node}")
            if not wait_for_peer(node, args.startup_timeout):
                raise SystemExit(f"peer did not start: {node}")
            print(f"peer {index + 1}: {node}")

        payload = build_payload(args.size)
        print(f"\npublishing {len(payload)} bytes to {nodes[0]}/objects/{args.key}")
        result = put_object(nodes[0], args.key, payload)
        print(json.dumps(result, indent=2))

        downloader = nodes[-1]
        print(f"\nchunk plan seen by {downloader}:")
        plan = request_json(f"{downloader}/plan/{quote(args.key)}")
        print(json.dumps(plan, indent=2))

        print(f"\ndownloading from {downloader}/objects/{args.key}")
        downloaded = get_object(downloader, args.key)
        print(f"downloaded: {len(downloaded)} bytes")

        if downloaded != payload:
            raise SystemExit("downloaded object differs from published object")

        print("verification: OK")

        if args.keep_running:
            print("\npeers are still running. Press Ctrl+C to stop.")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                print("\nstopping demo processes")
    finally:
        if not args.leave_running:
            for process in processes:
                process.terminate()
            for process in processes:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()


if __name__ == "__main__":
    main()
