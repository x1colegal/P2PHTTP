#!/usr/bin/env python3
import argparse
import mimetypes
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


def content_type_for(path):
    guessed, _ = mimetypes.guess_type(path.name)
    if path.suffix == ".m3u8":
        return "application/vnd.apple.mpegurl"
    if path.suffix == ".ts":
        return "video/mp2t"
    return guessed or "application/octet-stream"


def put_object(node, key, path):
    body = path.read_bytes()
    req = Request(
        f"{node}/objects/{quote(key)}",
        data=body,
        method="PUT",
        headers={"Content-Type": content_type_for(path)},
    )
    with urlopen(req, timeout=10) as response:
        response.read()
        return response.status


def iter_files(root):
    for path in sorted(root.rglob("*")):
        if path.is_file():
            yield path


def parse_args():
    parser = argparse.ArgumentParser(description="Publish an HLS directory into P2PHTTP")
    parser.add_argument("--node", required=True, help="Ex: http://127.0.0.1:8001")
    parser.add_argument("--dir", required=True, help="Directory containing .m3u8 files and segments")
    parser.add_argument("--prefix", default="hls", help="P2P key prefix")
    return parser.parse_args()


def main():
    args = parse_args()
    root = Path(args.dir).resolve()
    if not root.is_dir():
        raise SystemExit(f"directory not found: {root}")

    node = args.node.rstrip("/")
    prefix = args.prefix.strip("/")
    for path in iter_files(root):
        rel = path.relative_to(root).as_posix()
        key = f"{prefix}/{rel}" if prefix else rel
        try:
            status = put_object(node, key, path)
            print(f"{status} {key}")
        except (HTTPError, URLError, TimeoutError) as exc:
            print(f"failed {key}: {exc}")


if __name__ == "__main__":
    main()
