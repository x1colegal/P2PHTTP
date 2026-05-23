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

from p2p_ingest_hls import HLSIngestor
from p2p_publish_hls import iter_files, put_object


REQUEST_TIMEOUT = 10


def is_port_free(port, host="127.0.0.1"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((host, port)) != 0


def find_free_range(start, count, host="127.0.0.1"):
    port = start
    while port < 65000 - count:
        if all(is_port_free(candidate, host) for candidate in range(port, port + count)):
            return port
        port += count + 1
    raise SystemExit("could not find a free port range")


def wait_for_http(url, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urlopen(f"{url}/health", timeout=1) as response:
                if response.status == 200:
                    return True
        except (HTTPError, URLError, TimeoutError):
            time.sleep(0.15)
    return False


def request_json(url):
    with urlopen(url, timeout=REQUEST_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def start_tracker(script, port):
    return subprocess.Popen([sys.executable, str(script), "--port", str(port)])


def start_peer(script, port, tracker_url):
    return subprocess.Popen(
        [sys.executable, str(script), "--port", str(port), "--tracker", tracker_url]
    )


def generate_hls(out_dir, duration):
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = out_dir / "index.m3u8"
    segment_pattern = str(out_dir / "segment_%03d.ts")
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=640x360:rate=30",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000",
        "-t",
        str(duration),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-g",
        "60",
        "-sc_threshold",
        "0",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-f",
        "hls",
        "-hls_time",
        "2",
        "-hls_list_size",
        "0",
        "-hls_segment_filename",
        segment_pattern,
        str(manifest),
    ]
    subprocess.run(cmd, check=True)
    return manifest


def publish_hls(node, root, prefix):
    published = []
    for path in iter_files(root):
        rel = path.relative_to(root).as_posix()
        key = f"{prefix}/{rel}" if prefix else rel
        status = put_object(node, key, path)
        published.append((status, key))
        print(f"{status} {key}")
    return published


def publish_remote_hls(node, url, prefix, segment_limit):
    ingestor = HLSIngestor(url, prefix, segment_limit)
    root_key, resources = ingestor.ingest()
    published = []
    for resource in resources:
        status = put_bytes(node, resource.key, resource.body, resource.content_type)
        published.append((status, resource.key))
        print(f"{status} {resource.key} {len(resource.body)} bytes")
    return root_key, published


def put_bytes(node, key, body, content_type):
    req = Request(
        f"{node}/objects/{quote(key)}",
        data=body,
        method="PUT",
        headers={"Content-Type": content_type},
    )
    with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
        response.read()
        return response.status


def start_hls_client(script, node, key, port, no_ffplay, tracker_url=None, workers=8, prefetch=4):
    cmd = [
        sys.executable,
        str(script),
        "--key",
        key,
        "--port",
        str(port),
        "--workers",
        str(workers),
        "--prefetch",
        str(prefetch),
    ]
    if tracker_url:
        cmd.extend(["--tracker", tracker_url])
    else:
        cmd.extend(["--node", node])
    if no_ffplay:
        cmd.append("--no-ffplay")
    return subprocess.Popen(cmd)


def start_python_player(script, key, tracker_url, workers):
    return subprocess.Popen(
        [
            sys.executable,
            str(script),
            "--tracker",
            tracker_url,
            "--key",
            key,
            "--workers",
            str(workers),
        ]
    )


def parse_args():
    parser = argparse.ArgumentParser(description="Complete HLS demo over P2PHTTP")
    parser.add_argument("--peers", type=int, default=4)
    parser.add_argument("--base-port", type=int, default=8000)
    parser.add_argument("--tracker-port", type=int, default=7999)
    parser.add_argument("--proxy-port", type=int, default=9000)
    parser.add_argument("--workdir", default="/tmp/p2phttp-hls-demo")
    parser.add_argument("--url", help="Remote .m3u8 URL to ingest")
    parser.add_argument("--prefix", default="live")
    parser.add_argument("--duration", type=int, default=12)
    parser.add_argument("--segment-limit", type=int, default=24)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--prefetch", type=int, default=8)
    parser.add_argument("--startup-timeout", type=float, default=8)
    parser.add_argument("--no-ffplay", action="store_true")
    parser.add_argument("--python-player", action="store_true")
    parser.add_argument("--keep-running", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.peers < 2:
        raise SystemExit("--peers must be at least 2 for the P2P HLS test")

    root = Path(__file__).resolve().parent
    tracker_script = root / "p2p_tracker.py"
    peer_script = root / "p2phttp.py"
    hls_client_script = root / "p2p_hls_client.py"
    p2p_player_script = root / "p2p_player.py"
    hls_dir = Path(args.workdir).resolve()

    first_port = find_free_range(min(args.tracker_port, args.base_port), args.peers + 2)
    tracker_port = first_port
    base_port = first_port + 1
    proxy_port = args.proxy_port if is_port_free(args.proxy_port) else first_port + args.peers + 1

    tracker_url = f"http://127.0.0.1:{tracker_port}"
    nodes = [f"http://127.0.0.1:{base_port + index}" for index in range(args.peers)]
    processes = []

    try:
        if args.url:
            print(f"using remote HLS: {args.url}")
        else:
            print(f"generating HLS in {hls_dir}")
            manifest = generate_hls(hls_dir, args.duration)
            segments = sorted(path for path in hls_dir.glob("*.ts"))
            if not manifest.exists() or not segments:
                raise SystemExit("ffmpeg did not generate an HLS manifest/segments")

        tracker = start_tracker(tracker_script, tracker_port)
        processes.append(tracker)
        if not wait_for_http(tracker_url, args.startup_timeout):
            raise SystemExit(f"tracker did not start: {tracker_url}")
        print(f"tracker: {tracker_url}")

        for index, node in enumerate(nodes):
            port = base_port + index
            process = start_peer(peer_script, port, tracker_url)
            processes.append(process)
            time.sleep(0.1)
            if process.poll() is not None:
                raise SystemExit(f"peer exited before startup: {node}")
            if not wait_for_http(node, args.startup_timeout):
                raise SystemExit(f"peer did not start: {node}")
            print(f"peer {index + 1}: {node}")

        print(f"\npublishing HLS to {nodes[0]} with prefix {args.prefix}")
        if args.url:
            manifest_key, published = publish_remote_hls(
                nodes[0],
                args.url,
                args.prefix.strip("/"),
                args.segment_limit,
            )
        else:
            published = publish_hls(nodes[0], hls_dir, args.prefix.strip("/"))
            manifest_key = f"{args.prefix.strip('/')}/index.m3u8"

        first_segment_key = None
        for _, key in published:
            if key.endswith(".ts"):
                first_segment_key = key
                break

        if first_segment_key:
            print(f"\nchunk plan for segment {first_segment_key}:")
            plan = request_json(f"{nodes[-1]}/plan/{quote(first_segment_key)}")
            print(json.dumps(plan, indent=2))

        proxy_url = f"http://127.0.0.1:{proxy_port}/hls/{manifest_key}"
        if args.python_player:
            print("\nopening Python P2PHTTP player...")
            client = start_python_player(
                p2p_player_script,
                manifest_key,
                tracker_url,
                args.workers,
            )
        else:
            print(f"\nHLS proxy: {proxy_url}")
            print("opening ffplay..." if not args.no_ffplay else "ffplay disabled")
            client = start_hls_client(
                hls_client_script,
                nodes[-1],
                manifest_key,
                proxy_port,
                args.no_ffplay,
                tracker_url,
                args.workers,
                args.prefetch,
            )
        processes.append(client)

        if args.keep_running or args.no_ffplay:
            print("\nservices are running. Press Ctrl+C to stop.")
            while True:
                time.sleep(1)

        client.wait(timeout=args.duration + 20)
    except KeyboardInterrupt:
        print("\nshutting down HLS demo")
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == "__main__":
    main()
