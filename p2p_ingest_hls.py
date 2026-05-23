#!/usr/bin/env python3
import argparse
import hashlib
import json
import mimetypes
import posixpath
import re
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlparse
from urllib.request import Request, urlopen


REQUEST_TIMEOUT = 15
MAX_OBJECT_BYTES = 50 * 1024 * 1024
URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


@dataclass
class Resource:
    url: str
    key: str
    body: bytes
    content_type: str


class HLSIngestor:
    def __init__(self, root_url, prefix, segment_limit):
        self.root_url = root_url
        self.prefix = prefix.strip("/")
        self.segment_limit = segment_limit
        self.resources = {}
        self.processing = set()
        self.missing = []

    def ingest(self):
        root_key = self.fetch_playlist(self.root_url)
        return root_key, list(self.resources.values())

    def fetch_playlist(self, url):
        url = normalize_url(url)
        if url in self.resources:
            return self.resources[url].key
        if url in self.processing:
            return self.key_for_url(url)

        self.processing.add(url)
        body, content_type = fetch_url(url)
        text = body.decode("utf-8", errors="replace")
        lines = text.splitlines()
        rewritten = []
        pending_media_tags = []
        media_count = 0
        media_seen = 0
        total_media = count_media_lines(url, lines)
        skip_until = 0
        if self.segment_limit and total_media > self.segment_limit:
            skip_until = total_media - self.segment_limit
        saw_media = False
        saw_endlist = False

        for line in lines:
            stripped = line.strip()

            if stripped.startswith("#"):
                if stripped == "#EXT-X-ENDLIST":
                    saw_endlist = True
                rewritten_line = self.rewrite_uri_attributes(url, line)
                if is_media_tag(stripped):
                    pending_media_tags.append(rewritten_line)
                else:
                    if pending_media_tags:
                        rewritten.extend(pending_media_tags)
                        pending_media_tags = []
                    rewritten.append(rewritten_line)
                continue

            if not stripped:
                if pending_media_tags:
                    rewritten.extend(pending_media_tags)
                    pending_media_tags = []
                rewritten.append(line)
                continue

            absolute = normalize_url(urljoin(url, stripped))
            if looks_like_playlist(absolute, None):
                if pending_media_tags:
                    rewritten.extend(pending_media_tags)
                    pending_media_tags = []
                child_key = self.fetch_playlist(absolute)
                if child_key is None:
                    continue
            else:
                saw_media = True
                if media_seen < skip_until:
                    media_seen += 1
                    pending_media_tags = []
                    continue
                child_key = self.fetch_media(absolute)
                media_seen += 1
                if child_key is None:
                    pending_media_tags = []
                    continue
                media_count += 1
            if pending_media_tags:
                rewritten.extend(pending_media_tags)
                pending_media_tags = []
            rewritten.append(f"/hls/{child_key}")

        if self.segment_limit and saw_media and not saw_endlist:
            rewritten.append("#EXT-X-ENDLIST")

        key = self.key_for_url(url, preferred_name="index.m3u8")
        rewritten_body = ("\n".join(rewritten) + "\n").encode("utf-8")
        self.resources[url] = Resource(
            url=url,
            key=key,
            body=rewritten_body,
            content_type="application/vnd.apple.mpegurl",
        )
        self.processing.discard(url)
        return key

    def rewrite_uri_attributes(self, base_url, line):
        def replace(match):
            absolute = normalize_url(urljoin(base_url, match.group(1)))
            if looks_like_playlist(absolute, None):
                key = self.fetch_playlist(absolute)
            else:
                key = self.fetch_media(absolute)
            if key is None:
                return match.group(0)
            return f'URI="/hls/{key}"'

        return URI_ATTR_RE.sub(replace, line)

    def fetch_media(self, url):
        url = normalize_url(url)
        if url in self.resources:
            return self.resources[url].key
        try:
            body, content_type = fetch_url(url)
        except HTTPError as exc:
            if exc.code in {404, 410}:
                self.missing.append(url)
                print(f"skipping expired media ({exc.code}): {url}")
                return None
            raise
        key = self.key_for_url(url)
        self.resources[url] = Resource(
            url=url,
            key=key,
            body=body,
            content_type=content_type_for(url, content_type),
        )
        return key

    def key_for_url(self, url, preferred_name=None):
        parsed = urlparse(url)
        path = unquote(parsed.path)
        name = preferred_name or posixpath.basename(path) or "resource.bin"
        if "." not in name and preferred_name is None:
            name = f"{name}.bin"
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
        safe_name = "".join(ch if ch.isalnum() or ch in ".-_" else "_" for ch in name)
        host = parsed.netloc.replace(":", "_")
        return f"{self.prefix}/{host}/{digest}-{safe_name}" if self.prefix else f"{host}/{digest}-{safe_name}"


def normalize_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"invalid URL: {url}")
    return url


def fetch_url(url):
    req = Request(
        url,
        headers={
            "User-Agent": "P2PHTTP-HLS-Ingest/0.1",
            "Accept": "*/*",
        },
    )
    with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
        body = response.read(MAX_OBJECT_BYTES + 1)
        if len(body) > MAX_OBJECT_BYTES:
            raise ValueError(f"object is too large: {url}")
        return body, response.headers.get_content_type()


def looks_like_playlist(url, content_type):
    if content_type in {"application/vnd.apple.mpegurl", "application/x-mpegurl"}:
        return True
    return urlparse(url).path.lower().endswith(".m3u8")


def count_media_lines(base_url, lines):
    count = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        absolute = normalize_url(urljoin(base_url, stripped))
        if not looks_like_playlist(absolute, None):
            count += 1
    return count


def is_media_tag(stripped):
    return stripped.startswith(
        (
            "#EXTINF",
            "#EXT-X-BYTERANGE",
            "#EXT-X-PROGRAM-DATE-TIME",
            "#EXT-X-DISCONTINUITY",
            "#EXT-X-MAP",
            "#EXT-X-GAP",
        )
    )


def content_type_for(url, content_type):
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8"):
        return "application/vnd.apple.mpegurl"
    if path.endswith(".ts"):
        return "video/mp2t"
    if path.endswith(".m4s"):
        return "video/iso.segment"
    if path.endswith(".mp4") or path.endswith(".cmfv") or path.endswith(".cmfa"):
        return "video/mp4"
    guessed, _ = mimetypes.guess_type(path)
    return content_type or guessed or "application/octet-stream"


def put_object(node, resource):
    req = Request(
        f"{node}/objects/{quote(resource.key)}",
        data=resource.body,
        method="PUT",
        headers={"Content-Type": resource.content_type},
    )
    with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
        response.read()
        return response.status


def parse_args():
    parser = argparse.ArgumentParser(description="Ingest internet HLS into P2PHTTP")
    parser.add_argument("--url", required=True, help="URL of the .m3u8 manifest")
    parser.add_argument("--node", required=True, help="P2PHTTP node that will receive the objects")
    parser.add_argument("--prefix", default="internet-hls")
    parser.add_argument(
        "--segment-limit",
        type=int,
        default=8,
        help="Media segment limit per playlist; 0 downloads all segments",
    )
    parser.add_argument("--json", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    ingestor = HLSIngestor(args.url, args.prefix, args.segment_limit)
    root_key, resources = ingestor.ingest()
    node = args.node.rstrip("/")

    published = []
    for resource in resources:
        status = put_object(node, resource)
        published.append(
            {
                "status": status,
                "key": resource.key,
                "url": resource.url,
                "bytes": len(resource.body),
                "content_type": resource.content_type,
            }
        )
        if not args.json:
            print(f"{status} {resource.key} {len(resource.body)} bytes")

    payload = {"root_key": root_key, "published": published}
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"\nmanifest_key: {root_key}")


if __name__ == "__main__":
    try:
        main()
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        raise SystemExit(f"error: {exc}")
