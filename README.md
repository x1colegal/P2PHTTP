# P2PHTTP

P2PHTTP is an experimental peer-to-peer transport built on plain HTTP/1.1 and
Python. Peers store full objects, serve byte chunks to each other, and can use a
tracker only for peer discovery. The tracker never sees file or video bytes.

The project also includes HLS tooling:

- publish a local HLS folder into the swarm;
- ingest a remote `.m3u8` into P2PHTTP;
- play HLS through an `ffplay` compatibility proxy;
- play HLS with a native Python/GStreamer player that speaks P2PHTTP directly.

This is a prototype, not a BitTorrent replacement and not a production CDN.

## Architecture

```text
tracker
  -> stores peer URLs only

peer
  -> stores complete objects
  -> serves /meta/<key> and /chunks/<key>

client/player
  -> asks the tracker for peers
  -> asks peers for chunks directly
  -> reassembles locally
```

There is no central server assembling chunks. In the native player path, the
client gets chunks from peers and feeds them directly into GStreamer.

## Requirements

Core P2PHTTP needs only Python 3.11+ standard library.

Optional video tools:

- `ffmpeg` and `ffplay` for HLS generation/proxy playback;
- Python GObject bindings and GStreamer for `p2p_player.py`.

On Debian-like systems the native player usually needs packages like:

```bash
sudo apt install python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-plugins-base \
  gstreamer1.0-plugins-good gstreamer1.0-plugins-bad
```

## Quick Demo

Run a four-peer demo:

```bash
python3 p2p_demo.py --peers 4
```

Run it with a tracker and keep the services alive:

```bash
python3 p2p_demo.py --peers 4 --tracker --keep-running
```

The demo starts peers, publishes a test object, prints the chunk plan, downloads
through the last peer, verifies the bytes, and stops everything unless
`--keep-running` is used.

## Manual Peers

Start peers in one terminal with `&`:

```bash
python3 p2phttp.py --port 8001 &
python3 p2phttp.py --port 8002 --peer http://127.0.0.1:8001 &
python3 p2phttp.py --port 8003 --peer http://127.0.0.1:8001 --peer http://127.0.0.1:8002 &
python3 p2phttp.py --port 8004 --peer http://127.0.0.1:8001 --peer http://127.0.0.1:8002 --peer http://127.0.0.1:8003 &
```

Publish an object:

```bash
curl -X PUT http://127.0.0.1:8001/objects/hello -d "hello p2p"
```

Download it through another peer:

```bash
curl http://127.0.0.1:8004/objects/hello
```

Inspect the chunk plan:

```bash
curl http://127.0.0.1:8004/plan/hello
```

Stop local peers:

```bash
pkill -f p2phttp.py
```

## Tracker

Start a tracker:

```bash
python3 p2p_tracker.py --port 7999
```

Start peers that announce to it:

```bash
python3 p2phttp.py --port 8001 --tracker http://127.0.0.1:7999 &
python3 p2phttp.py --port 8002 --tracker http://127.0.0.1:7999 &
python3 p2phttp.py --port 8003 --tracker http://127.0.0.1:7999 &
python3 p2phttp.py --port 8004 --tracker http://127.0.0.1:7999 &
```

List tracker peers:

```bash
curl http://127.0.0.1:7999/peers
```

## HLS From The Internet

Ingest a remote HLS stream and play it through the native Python player:

```bash
python3 p2p_hls_demo.py \
  --peers 4 \
  --url "https://example.com/stream.m3u8" \
  --segment-limit 12 \
  --workers 16 \
  --python-player
```

The ingestor snapshots live playlists into a small VOD-like playlist by taking
the latest segments and appending `#EXT-X-ENDLIST`.

## Native P2PHTTP Player

If peers and tracker are already running and an HLS manifest is already
published:

```bash
python3 p2p_player.py \
  --tracker http://127.0.0.1:7999 \
  --key live/index.m3u8 \
  --workers 16
```

This player does not use `ffplay` and does not run an HTTP compatibility proxy.
It fetches chunks from peers directly and feeds GStreamer through `appsrc`.

## ffplay Compatibility Proxy

For compatibility with existing players:

```bash
python3 p2p_hls_client.py \
  --tracker http://127.0.0.1:7999 \
  --key live/index.m3u8 \
  --workers 16 \
  --prefetch 8
```

Then open the printed local URL with `ffplay` or let the script start it.

## Import HLS Manually

Publish a local HLS directory:

```bash
python3 p2p_publish_hls.py \
  --node http://127.0.0.1:8001 \
  --dir ./video \
  --prefix live
```

Ingest a remote HLS manifest into an already running node:

```bash
python3 p2p_ingest_hls.py \
  --node http://127.0.0.1:8001 \
  --url "https://example.com/stream.m3u8" \
  --prefix live \
  --segment-limit 12
```

## API

- `GET /health` returns node status.
- `GET /peers` lists known peers.
- `POST /peers` adds a peer: `{"url":"http://127.0.0.1:8001"}`.
- `GET /objects` lists local object keys.
- `PUT /objects/<key>` stores an object locally and replicates it to peers.
- `GET /objects/<key>` downloads an object through the swarm.
- `GET /meta/<key>` returns local object metadata.
- `GET /chunks/<key>?index=0&total=4` returns a local chunk.
- `GET /plan/<key>` shows the preferred peer for each chunk.
- `DELETE /objects/<key>` removes a local object.

## Publishing To GitHub

Suggested first publish flow:

```bash
git init
git add .
git commit -m "Initial P2PHTTP prototype"
git branch -M main
git remote add origin https://github.com/YOUR_USER/P2PHTTP.git
git push -u origin main
```
