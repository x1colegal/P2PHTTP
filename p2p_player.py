#!/usr/bin/env python3
import argparse
import sys
import threading
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from p2p_hls_client import CachedSource, DirectSwarmSource, NodeSource, is_playlist


def playlist_entries(body, base_key):
    entries = []
    for line in body.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("/hls/"):
            entries.append(stripped[len("/hls/") :])
        else:
            prefix = base_key.rsplit("/", 1)[0] if "/" in base_key else ""
            entries.append(f"{prefix}/{stripped}" if prefix else stripped)
    return entries


def resolve_media_playlist(source, key, max_depth=4):
    for _ in range(max_depth):
        body, content_type = source.fetch_object(key)
        if not is_playlist(key, content_type):
            raise ValueError(f"not an HLS playlist: {key}")

        text = body.decode("utf-8", errors="replace")
        entries = playlist_entries(body, key)
        if "#EXTINF" in text:
            return key, body, entries
        if not entries:
            raise ValueError(f"playlist has no entries: {key}")
        key = entries[0]

    raise ValueError("HLS playlist nesting is too deep")


class GstP2PPlayer:
    def __init__(self, source, key, loop_playlist=False):
        self.source = source
        self.key = key
        self.loop_playlist = loop_playlist
        self.loop = GLib.MainLoop()
        self.pipeline = Gst.Pipeline.new("p2p-player")
        self.appsrc = Gst.ElementFactory.make("appsrc", "src")
        self.decodebin = Gst.ElementFactory.make("decodebin", "decode")

        if not self.appsrc or not self.decodebin:
            raise RuntimeError("GStreamer is missing appsrc/decodebin")

        self.appsrc.set_property("is-live", False)
        self.appsrc.set_property("block", True)
        self.appsrc.set_property("format", Gst.Format.BYTES)
        self.appsrc.set_property("stream-type", 0)
        self.appsrc.set_property("caps", Gst.Caps.from_string("video/mpegts, systemstream=(boolean)true"))

        self.pipeline.add(self.appsrc)
        self.pipeline.add(self.decodebin)
        if not self.appsrc.link(self.decodebin):
            raise RuntimeError("could not link appsrc -> decodebin")

        self.decodebin.connect("pad-added", self.on_pad_added)
        self.add_bus_watch()

    def add_bus_watch(self):
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.on_bus_message)

    def on_pad_added(self, decodebin, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        name = caps.to_string()

        if name.startswith("video/"):
            elements = ["queue", "videoconvert", "autovideosink"]
        elif name.startswith("audio/"):
            elements = ["queue", "audioconvert", "audioresample", "autoaudiosink"]
        else:
            return

        previous = None
        first = None
        for factory in elements:
            element = Gst.ElementFactory.make(factory)
            if not element:
                print(f"GStreamer is missing element: {factory}")
                return
            self.pipeline.add(element)
            element.sync_state_with_parent()
            if previous and not previous.link(element):
                print(f"failed to link {previous.name} -> {element.name}")
                return
            previous = element
            if first is None:
                first = element

        sink_pad = first.get_static_pad("sink")
        if pad.link(sink_pad) != Gst.PadLinkReturn.OK:
            print(f"could not link pad {name}")

    def on_bus_message(self, bus, message):
        msg_type = message.type
        if msg_type == Gst.MessageType.ERROR:
            err, debug = message.parse_error()
            print(f"GStreamer error: {err}")
            if debug:
                print(debug)
            self.loop.quit()
        elif msg_type == Gst.MessageType.EOS:
            print("end")
            self.loop.quit()

    def start(self):
        self.pipeline.set_state(Gst.State.PLAYING)
        thread = threading.Thread(target=self.feed_segments, daemon=True)
        thread.start()
        try:
            self.loop.run()
        finally:
            self.pipeline.set_state(Gst.State.NULL)

    def feed_segments(self):
        try:
            media_key, _, segments = resolve_media_playlist(self.source, self.key)
            print(f"playlist: {media_key}")
            print(f"segments: {len(segments)}")

            while True:
                for segment_key in segments:
                    body, content_type = self.source.fetch_object(segment_key)
                    print(f"playing segment {segment_key} ({len(body)} bytes, {content_type})")
                    buffer = Gst.Buffer.new_allocate(None, len(body), None)
                    buffer.fill(0, body)
                    result = self.appsrc.emit("push-buffer", buffer)
                    if result != Gst.FlowReturn.OK:
                        print(f"push-buffer stopped: {result.value_nick}")
                        self.appsrc.emit("end-of-stream")
                        return
                if not self.loop_playlist:
                    break
                time.sleep(0.1)
            self.appsrc.emit("end-of-stream")
        except Exception as exc:
            print(f"P2P player error: {exc}")
            self.appsrc.emit("end-of-stream")


def parse_args():
    parser = argparse.ArgumentParser(description="Python player that speaks P2PHTTP HLS")
    parser.add_argument("--key", required=True, help="P2PHTTP key of the .m3u8 manifest")
    parser.add_argument("--peer", action="append", default=[], help="Direct P2PHTTP peer")
    parser.add_argument("--tracker", action="append", default=[], help="Tracker used for peer discovery")
    parser.add_argument("--node", help="Legacy mode: fetch through an aggregator node")
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--cache-items", type=int, default=128)
    parser.add_argument("--loop", action="store_true", help="Loop the VOD playlist")
    return parser.parse_args()


def main():
    args = parse_args()
    Gst.init(None)

    if args.peer or args.tracker:
        source = DirectSwarmSource(args.peer, args.tracker, max(1, args.workers))
        print(f"mode: direct P2P ({len(source.peers)} peers)")
        for peer in source.peers:
            print(f"peer: {peer}")
    elif args.node:
        source = NodeSource(args.node)
        print(f"mode: via aggregator node {args.node.rstrip('/')}")
    else:
        raise SystemExit("use --tracker/--peer for direct P2P, or --node")

    source = CachedSource(source, max_items=max(0, args.cache_items))
    player = GstP2PPlayer(source, args.key.strip("/"), loop_playlist=args.loop)
    player.start()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
