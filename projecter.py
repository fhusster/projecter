"""
Projecter - cast YouTube and web video to the TVs on your network.

Supports DLNA TVs (e.g. Sanyo) and Roku TVs (through the free "Media Assistant"
channel, or Roku's own YouTube app).

Run:   python projecter.py        then open http://localhost:8765
Needs: yt-dlp (pip), ffmpeg + ffprobe on PATH, Node.js (for YouTube).
"""
import bisect
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
import xml.etree.ElementTree as ET
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

import yt_dlp

PORT = 8765
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
WORK = os.path.join(tempfile.gettempdir(), "projecter")
# Identifies this copy of the code. A Projecter already running from older code (e.g. one the
# browser extension started in the background days ago) is replaced instead of reused.
with open(os.path.abspath(__file__), "rb") as _f:
    VERSION = hashlib.sha1(_f.read()).hexdigest()[:12]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

MEDIA_ASSISTANT = "782875"   # free Roku channel that plays a URL sent over the network
ROKU_YOUTUBE = "837"
ROKU_CHANNEL = "dev"         # Projecter's own channel (roku/), sideloaded: draws subtitles live
CHUNK = 4 * 1024 * 1024      # YouTube throttles long single requests; fetch in chunks instead
SIZE_RATIO = 1.07            # MPEG-TS overhead vs. the source files (refined in testing)
NULL_PACKET = b"\x47\x1f\xff\x10" + b"\xff" * 184
NULLS = NULL_PACKET * 348

# "File" mode: the TV sees a seekable file, which enables its own pause/seek (and its remote).
FILE_FLAGS = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
# "Live" mode: an endless stream (live broadcasts).
LIVE_FLAGS = "DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
LIVE_MAX_LAG = 12           # seconds a TV may trail a live broadcast before we skip it ahead

# The highest resolution offered, 4K included (anything the TV can't decode is shrunk to 1080p
# while casting). SDR over HDR: HDR colours look washed out once converted for these TVs.
FORMAT = (
    "bv*[dynamic_range=SDR]+ba/b[dynamic_range=SDR]/bv*+ba/b"
)
YT_ID = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|live/|embed/)|youtu\.be/)([\w-]{11})")


DEBUG = "--debug" in sys.argv
LOG_PATH = os.path.join(HERE, "projecter.log")


def log(*a):
    line = " ".join([time.strftime("%H:%M:%S")] + [str(x) for x in a])
    if sys.stdout:
        print(line, flush=True)
    else:  # started in the background (pythonw, e.g. by the browser extension)
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


# ============================================================================ config

CFG_LOCK = threading.Lock()


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    cfg.pop("tv", None)  # from the first version
    for k in ("names", "youtube_app"):
        cfg.setdefault(k, {})
    return cfg


CONFIG = load_config()


def save_config():
    with CFG_LOCK:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(CONFIG, f, indent=2)


# ============================================================================ helpers

def http_get(url, headers=None, timeout=5, data=None, method=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def local_ip_for(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((ip, 9))
        return s.getsockname()[0]
    finally:
        s.close()


def hms(t):
    t = max(0, int(t))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def hms_to_s(t):
    try:
        h, m, s = t.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    except Exception:
        return 0.0


def tag(xml, name):
    m = re.search(rf"<{name}>(.*?)</{name}>", xml or "", re.S)
    return m.group(1) if m else ""


def fetch_range(url, headers, a, b, timeout=10, deadline=25):
    """Download bytes a..b. A connection that goes quiet or crawls is dropped and retried."""
    h = dict(headers)
    h["Range"] = f"bytes={a}-{b}"
    last = None
    for _ in range(5):
        t0 = time.time()
        try:
            buf = bytearray()
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                while True:
                    c = r.read(256 * 1024)
                    if not c:
                        break
                    buf += c
                    if time.time() - t0 > deadline:
                        raise TimeoutError("download too slow")
            if len(buf) != b - a + 1:
                raise IOError(f"got {len(buf)} of {b - a + 1} bytes")
            return bytes(buf)
        except Exception as e:
            last = e
            log(f"chunk {a}-{b} retry: {e}")
            time.sleep(0.5)
    raise last


def probe_size(url, headers):
    h = dict(headers)
    h["Range"] = "bytes=0-0"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=10) as r:
            m = re.search(r"/(\d+)", r.headers.get("Content-Range") or "")
            return int(m.group(1)) if r.status == 206 and m else None
    except Exception:
        return None


def probe_duration(url, headers):
    cmd = ["ffprobe", "-v", "error"]
    hdr = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    if hdr:
        cmd += ["-headers", hdr]
    cmd += ["-show_entries", "format=duration", "-of", "csv=p=0", url]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW).stdout
        return float(out.strip())
    except Exception:
        return 0.0


# ============================================================================ finding the video

class QuietLogger:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def ydl_opts(**kw):
    o = {"quiet": True, "no_warnings": True, "noplaylist": True, "logger": QuietLogger(),
         # Node solves YouTube's JS challenges; without it only low qualities are offered.
         "js_runtimes": {"node": {}}, "remote_components": ["ejs:github"]}
    o.update(kw)
    return o


RESOLVED = {}


def resolve(url):
    url = url.strip()
    if not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
        url = "https://" + url
    hit = RESOLVED.get(url)
    if hit and time.time() - hit[0] < 3000:  # stream URLs expire after a few hours
        return hit[1]
    try:
        # resolution first, then frame rate; at equal quality prefer what TVs play as-is
        with yt_dlp.YoutubeDL(ydl_opts(format=FORMAT, format_sort=["res", "fps", "vcodec:h264", "acodec:aac"])) as y:
            info = y.extract_info(url, download=False)
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise RuntimeError("No video found on that page.")
            info = entries[0]
        media = media_from_info(info, url)
    except Exception as e:
        log("yt-dlp could not read it:", str(e)[:200])
        media = sniff_page(url)
        if not media:
            if re.search(r"cloudflare|anti-bot|impersonat", str(e), re.I):
                raise RuntimeError("This site only lets web browsers open its pages, so Projecter can't read it from "
                                   "a link. Open the page in your browser, start the video, then use the Project "
                                   "button on it.")
            msg = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?", "", str(e)).split("\n")[0]
            raise RuntimeError(f"Couldn't find a video there. {msg[:180]}")
    RESOLVED[url] = (time.time(), media)
    return media


def media_from_info(info, url):
    fmts = info.get("requested_formats") or [info]
    sources = []
    for f in fmts:
        sources.append({
            "url": f["url"], "headers": f.get("http_headers") or {},
            "protocol": f.get("protocol") or "", "vcodec": f.get("vcodec") or "",
            "acodec": f.get("acodec") or "",
        })
    if len(fmts) == 1 and info.get("vcodec") and not sources[0]["vcodec"]:
        sources[0]["vcodec"] = info.get("vcodec")
    page = info.get("webpage_url") or url
    yt = YT_ID.search(page)
    extractor = (info.get("extractor_key") or "").lower()
    subs = []
    for lang, tracks in (info.get("subtitles") or {}).items():
        if lang == "live_chat":
            continue
        best = next((t for ext in ("vtt", "srt", "ass") for t in tracks if t.get("ext") == ext and t.get("url")), None)
        if best:
            subs.append({"label": best.get("name") or lang, "lang": lang, "url": best["url"],
                         "headers": sources[0]["headers"]})
    return {
        "subtitles": subs, "sub": -1,
        "key": page,
        "title": info.get("title") or "Video",
        "thumb": info.get("thumbnail"),
        "duration": float(info.get("duration") or 0),
        "is_live": bool(info.get("is_live")) or not info.get("duration"),
        "site": {"Youtube": "YouTube"}.get(info.get("extractor_key"), info.get("extractor_key"))
        or urllib.parse.urlparse(page).netloc,
        "youtube_id": yt.group(1) if yt and extractor.startswith("youtube") else None,
        "quality": f"{fmts[0].get('height')}p" if fmts[0].get("height") else "",
        "sources": sources,
    }


def sniff_page(url):
    """Fallback for sites yt-dlp doesn't know: look for a .m3u8 / .mp4 link in the page."""
    try:
        page = http_get(url, headers={"User-Agent": UA}, timeout=12).decode("utf-8", "replace")
    except Exception:
        return None
    text = page.replace("\\/", "/").replace("&amp;", "&")
    found = re.findall(r"https?://[^\s\"'<>()\\]+?\.(?:m3u8|mp4)(?:\?[^\s\"'<>()\\]*)?", text)
    if not found:
        return None
    found.sort(key=lambda u: 0 if ".m3u8" in u else 1)
    src = found[0]
    headers = {"User-Agent": UA, "Referer": url}
    dur = probe_duration(src, headers)
    t = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    og = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', page, re.I)
    return {
        "key": src,
        "title": (t.group(1).strip() if t else urllib.parse.urlparse(url).netloc)[:200],
        "thumb": og.group(1) if og else None,
        "duration": dur, "is_live": not dur,
        "site": urllib.parse.urlparse(url).netloc, "youtube_id": None, "quality": "",
        "sources": [{"url": src, "headers": headers,
                     "protocol": "m3u8" if ".m3u8" in src else "https", "vcodec": "", "acodec": ""}],
    }


def search(q):
    with yt_dlp.YoutubeDL(ydl_opts(extract_flat=True)) as y:
        info = y.extract_info(f"ytsearch16:{q}", download=False)
    out = []
    for e in info.get("entries") or []:
        vid = e.get("id")
        if not vid or e.get("ie_key", "Youtube") not in ("Youtube", None):
            continue
        out.append({
            "url": f"https://www.youtube.com/watch?v={vid}",
            "title": e.get("title"),
            "channel": e.get("channel") or e.get("uploader") or "",
            "duration": e.get("duration") or 0,
            "live": e.get("live_status") == "is_live",
            "views": e.get("view_count") or 0,
            "thumb": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        })
    return out


# ============================================================================ sessions
# A session repackages one video into a local MPEG-TS file (plus an HLS index of it).
# DLNA TVs read that file directly; Rokus read it as HLS. Everything after the first
# download comes from local disk, so pausing and skipping are fast.

SESSIONS = {}
SESS_LOCK = threading.Lock()


# ---- HLS proxy
# ffmpeg and ffprobe read HLS streams through Projecter (/hlsp/...) instead of directly:
#  * Many sites serve segments from URLs with no extension or a fake one (.jpg, .png, .js,
#    .html...). Recent ffmpeg refuses those ("Invalid data found when processing input").
#    The proxy gives every segment a normal name.
#  * Segments disguised as images (a picture header in front of the video) get the junk cut off.
#  * Some live streams number their segments wrongly, so ffmpeg fetches the same ones again and
#    the TV replays the last few seconds over and over. The proxy numbers segments itself:
#    a segment ffmpeg has already seen keeps its number and is never fetched twice.
#  * Segments are downloaded ahead, several at a time. Some servers are slower than real time
#    on a single connection: fetching one piece after another, ffmpeg falls behind a live
#    stream, which then skips (and stutters on the TV).
#  * A live stream that still can't keep up steps down to a lower quality.
HLS_PROXY = {}      # id -> state of one stream (see hls_input)
HLS_POOL = ThreadPoolExecutor(8, thread_name_prefix="hls-prefetch")
HLS_AHEAD = 4       # segments downloaded ahead of the one ffmpeg is reading
MEDIA_EXTS = {"ts", "aac", "ac3", "eac3", "ec3", "mp3", "mp4", "m4s", "m4a", "m4v", "cmfv", "cmfa",
              "fmp4", "vtt", "webvtt", "mpegts", "mpg", "mpeg"}
DROP_HEADERS = {"accept-encoding", "range", "host", "connection", "content-length"}
LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def is_hls(src):
    return src["protocol"].startswith("m3u8") and ".mpd" not in src["url"].lower()


def hls_input(src):
    """The URL ffmpeg/ffprobe should open for an HLS source: Projecter's proxy of it."""
    pid = src.get("pid")
    if not pid or pid not in HLS_PROXY:
        pid = src["pid"] = uuid.uuid4().hex[:10]
        HLS_PROXY[pid] = {
            "headers": {k: v for k, v in src["headers"].items() if k.lower() not in DROP_HEADERS},
            "seq": {}, "next": 0, "lock": threading.Lock(),
            "segs": {},       # our segment number -> (url, duration)
            "cache": {},      # our segment number -> Future of its bytes
            "variants": src.get("variants") or [src["url"]],   # best first; [0] is the source URL
            "level": 0,       # which of them we're actually reading
            "switched": False, "shift": None, "stalls": deque(maxlen=5)}
    return proxy_url(pid, "p", "m3u8", src["url"])


def proxy_url(pid, kind, ext, url, n=None):
    q = f"?u={urllib.parse.quote(url, safe='')}" + (f"&n={n}" if n is not None else "")
    return f"http://127.0.0.1:{PORT}/hlsp/{pid}/{kind}.{ext}{q}"


def media_ext(url, default):
    ext = urllib.parse.urlparse(url).path.rpartition("/")[2].rpartition(".")[2].lower()
    return ext if ext in MEDIA_EXTS else default


def rewrite_playlist(pid, url, text):
    """Point every link in an HLS playlist back at the proxy (see above)."""
    st = HLS_PROXY[pid]
    master = "#EXT-X-STREAM-INF" in text
    ranged = "#EXT-X-BYTERANGE" in text      # one file, read in pieces: no prefetching
    live = not master and "#EXT-X-ENDLIST" not in text
    out, segs, dur = [], [], 0.0

    def attr_uri(line, kind, ext):
        return re.sub(r'URI="([^"]*)"', lambda m: 'URI="%s"' % proxy_url(
            pid, kind, ext or media_ext(m.group(1), "mp4"), urllib.parse.urljoin(url, m.group(1))), line)

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            if line.startswith("#EXTINF:"):
                try:
                    dur = float(line[8:].split(",")[0])
                except ValueError:
                    dur = 0.0
            elif line.startswith(("#EXT-X-KEY", "#EXT-X-SESSION-KEY")):
                line = attr_uri(line, "r", "key")
            elif line.startswith("#EXT-X-MAP"):
                line = attr_uri(line, "r", None)
            elif line.startswith(("#EXT-X-MEDIA:", "#EXT-X-I-FRAME-STREAM-INF")):
                line = attr_uri(line, "p", "m3u8")
            out.append(line)
        elif master:
            out.append(proxy_url(pid, "p", "m3u8", urllib.parse.urljoin(url, line)))
        else:
            segs.append((len(out), urllib.parse.urljoin(url, line), dur or 2.0))
            out.append(None)
    if master or not segs:
        return "\n".join(out) + "\n"
    base = 0
    if live:
        # Number the segments ourselves. Identify them by path (the query part often carries
        # a token that changes on every reload), unless the paths don't tell them apart.
        paths = [urllib.parse.urlparse(u).path for _, u, _ in segs]
        keys = paths if len(set(paths)) == len(paths) else [u for _, u, _ in segs]
        m = re.search(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", text)
        up = int(m.group(1)) if m else None
        with st["lock"]:
            known = st["seq"]
            if st["switched"] and up is not None and st["shift"] is not None:
                # just moved to another quality: its segments line up with the old ones by
                # their sequence numbers, so carry on from where ffmpeg is
                for i, k in enumerate(keys):
                    known.setdefault(k, up + i + st["shift"])
            st["switched"] = False
            base = next((known[k] - i for i, k in enumerate(keys) if k in known), st["next"])
            for i, k in enumerate(keys):
                known.setdefault(k, base + i)
            st["next"] = max(st["next"], base + len(keys))
            if up is not None:
                st["shift"] = base - up
            if len(known) > 5000:
                for k in sorted(known, key=known.get)[:2500]:
                    del known[k]
    for j, (i, u, d) in enumerate(segs):
        n = None if ranged else base + j
        if n is not None:
            st["segs"][n] = (u, d)
        out[i] = proxy_url(pid, "s", media_ext(u, "ts"), u, n)
    if live:
        out = [x for x in out if not x.startswith("#EXT-X-MEDIA-SEQUENCE")]
        out.insert(1, f"#EXT-X-MEDIA-SEQUENCE:{base}")
    if len(st["segs"]) > 20000:
        for n in sorted(st["segs"])[:10000]:
            del st["segs"][n]
    return "\n".join(out) + "\n"


def trim_playlist(text, t0, dur):
    """Cut an HLS media playlist down to the segments that cover [t0, t0 + dur). Returns
    (playlist, start): `start` is where its first segment begins in the whole video.
    Reading such a playlist from its beginning is the one way to get a stretch of a stream
    whose position is known for sure: seeking, ffmpeg lands seconds early in sound-only
    streams."""
    head, segs, tags = [], [], []
    key = init = None
    seq, d, ends = 0, 0.0, {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if not line.startswith("#"):
            segs.append({"tags": tags, "uri": line, "dur": d, "key": key, "init": init})
            tags, d = [], 0.0
        elif line.startswith("#EXTINF:"):
            try:
                d = float(line[8:].split(",")[0])
            except ValueError:
                d = 0.0
            tags.append(line)
        elif line.startswith("#EXT-X-BYTERANGE:"):
            tags.append(line)          # (made explicit below: "n" alone means "after the last one")
        elif line.startswith("#EXT-X-KEY"):
            key = line
        elif line.startswith("#EXT-X-MAP"):
            init = line
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(re.sub(r"\D", "", line) or 0)
        elif line.startswith(("#EXT-X-ENDLIST", "#EXT-X-START")):
            pass
        elif segs or tags or line.startswith(("#EXT-X-DISCONTINUITY", "#EXT-X-PROGRAM-DATE-TIME", "#EXT-X-GAP")):
            if not line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE"):
                tags.append(line)
        else:
            head.append(line)
    for g in segs:
        for i, tag in enumerate(g["tags"]):
            if tag.startswith("#EXT-X-BYTERANGE:"):
                n, _, off = tag[17:].partition("@")
                off = int(off) if off else ends.get(g["uri"], 0)
                ends[g["uri"]] = off + int(n)
                g["tags"][i] = f"#EXT-X-BYTERANGE:{int(n)}@{off}"
    starts, t = [], 0.0
    for g in segs:
        starts.append(t)
        t += g["dur"]
    k = max((i for i, x in enumerate(starts) if x <= t0 + 0.001), default=0)
    m = next((i for i, x in enumerate(starts) if x >= t0 + dur), len(segs))
    out = head + [f"#EXT-X-MEDIA-SEQUENCE:{seq + k}"]
    key = init = None
    for g in segs[k:max(m, k + 1)]:
        if g["key"] != key:
            key = g["key"]
            out.append(key or "#EXT-X-KEY:METHOD=NONE")
        if g["init"] != init and g["init"]:
            init = g["init"]
            out.append(init)
        out += g["tags"] + [g["uri"]]
    return "\n".join(out + ["#EXT-X-ENDLIST"]) + "\n", (starts[k] if segs else 0.0)


def fetch_segment(headers, url):
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as r:
                return strip_disguise(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (403, 404, 410) or attempt == 2:
                raise
        except Exception:
            if attempt == 2:
                raise
        time.sleep(0.5)


def hls_segment(pid, n, url):
    """Bytes of segment n, from the prefetch cache; starts downloading the next few."""
    st = HLS_PROXY[pid]
    with st["lock"]:
        cache = st["cache"]
        for old in [k for k in cache if k < n - 2 or k > n + 50]:
            cache.pop(old).cancel()
        if n not in cache:
            cache[n] = HLS_POOL.submit(fetch_segment, st["headers"], url)
        for k in range(n + 1, n + 1 + HLS_AHEAD):
            if k not in cache and k in st["segs"]:
                cache[k] = HLS_POOL.submit(fetch_segment, st["headers"], st["segs"][k][0])
        fut = cache[n]
    t0 = time.time()
    try:
        return fut.result(timeout=60)
    finally:
        hls_watch_speed(pid, n, time.time() - t0)


def hls_watch_speed(pid, n, waited):
    """A live stream whose segments keep arriving late can't be played at this quality from
    this server: step down to the next lower one."""
    st = HLS_PROXY[pid]
    if not st.get("live") or len(st["variants"]) < 2 or st["level"] >= len(st["variants"]) - 1:
        return
    d = st["segs"].get(n, (None, 2.0))[1]
    st["stalls"].append(waited > max(3.0, 1.5 * d))
    if sum(st["stalls"]) >= 3:
        st["level"] += 1
        st["switched"] = True
        st["stalls"].clear()
        log(f"stream too slow from its server: switching to a lower quality ({st['level'] + 1}/{len(st['variants'])})")


def strip_disguise(data):
    """Cut off whatever sits in front of an MPEG-TS segment (e.g. a fake PNG/JPEG header)."""
    if data[:1] == b"\x47" or data[4:8] in (b"ftyp", b"styp", b"moof", b"sidx", b"moov"):
        return data
    o = data.find(b"\x47")
    while 0 <= o < min(len(data), 1 << 20):
        checks = [o + 188 * j for j in range(1, 8) if o + 188 * j < len(data)]
        if len(checks) >= 3 and all(data[c] == 0x47 for c in checks):
            return data[o:]
        o = data.find(b"\x47", o + 1)
    return data


class Session:
    def __init__(self, media):
        self.id = uuid.uuid4().hex[:8]
        self.media = media
        self.dir = os.path.join(WORK, self.id)
        os.makedirs(self.dir, exist_ok=True)
        self.ts = os.path.join(self.dir, "media.ts")
        self.m3u8 = os.path.join(self.dir, "index.m3u8")
        self.segs = []          # (start_time, duration, byte_offset, byte_length)
        self.starts = []
        self.written = 0
        self.done = False
        self.closed = False
        self.error = None
        self.proc = None
        self.vsize = None
        self.cond = threading.Condition()
        self.start_lock = threading.Lock()
        self.used = time.time()
        self.sub_file = None      # subtitles drawn into the picture (TVs can't load them separately)
        self.sub_error = None
        self.vbitrate = None      # set when re-encoding: makes the final size predictable
        self.base = 0.0           # where in the video this session starts (only >0 when re-encoding)
        # The stream the TV reads can be made of several encodes back to back: changing the
        # subtitles re-encodes from just past what the TV already has (see restyle). Each part
        # covers bytes [start, next part's start) of the stream.
        self.parts = [{"start": 0, "ts": self.ts, "m3u8": self.m3u8, "t0": None}]
        self.kept = []            # segments of the earlier parts
        self.swap = threading.Lock()
        self.watching = False
        self.reading = {}         # pump -> stream position sent so far
        self.last_sent = 0

    # ---- remuxing
    def start(self):
        with self.start_lock:
            if self.proc:
                return
            for s in self.media["sources"]:
                s.pop("pid", None)   # fresh HLS proxy state: back to the best quality
                if s["protocol"] in ("http", "https"):
                    s["size"] = probe_size(s["url"], s["headers"])
                    s["proxy"] = bool(s["size"])
            if sub_on(self.media):
                try:
                    self.sub_file = self.prepare_subtitles()
                except Exception as e:
                    self.sub_error = f"Subtitles couldn't be loaded ({str(e)[:80]}), playing without them."
                    log(self.sub_error)
            self.parts[0]["t0"] = self.base
            cmd = self.ffmpeg_cmd()
            self.errfile = open(os.path.join(self.dir, "ffmpeg.log"), "wb")
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, cwd=self.dir,
                                         stderr=self.errfile, creationflags=NO_WINDOW)
            self.watching = True
            threading.Thread(target=self._watch, daemon=True).start()
            log(f"session {self.id}: {self.media['title'][:60]}")

    def prepare_subtitles(self, media=None, start=None, name="final.srt"):
        """Load the chosen track, apply the timing slider, and save it (as final.srt)."""
        media = media or self.media
        start = self.base if start is None else start
        raw = fetch_subtitle(media["subtitles"][media["sub"]], self.dir)
        if raw.endswith(".ass"):
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", raw, "conv.srt"],
                           cwd=self.dir, capture_output=True, timeout=30, creationflags=NO_WINDOW, check=True)
            raw = "conv.srt"
        with open(os.path.join(self.dir, raw), encoding="utf-8", errors="replace") as f:
            cues = parse_cues(f.read())
        if not cues:
            raise RuntimeError("no subtitle lines found in it")
        style = dict(SUB_STYLE, **(media.get("sub_style") or {}))
        # The encode starts at `start` (where you're watching), so shift too.
        shift = float(style["delay"]) - start
        out, n = [], 0
        for a, b, text in cues:
            a, b = a + shift, b + shift
            if b <= 0:
                continue
            n += 1
            out.append(f"{n}\n{srt_time(a)} --> {srt_time(b)}\n{text}\n")
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            f.write("\n".join(out) or "1\n00:00:00,000 --> 00:00:00,001\n \n")
        return name

    def ffmpeg_cmd(self, start=None, ts=None, m3u8=None):
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
        srcs = self.media["sources"]
        start = self.base if start is None else start
        seek = ["-ss", f"{start:.3f}"] if start else []
        for i, s in enumerate(srcs):
            if s.get("proxy"):
                cmd += seek + ["-i", f"http://127.0.0.1:{PORT}/src/{self.id}/{i}"]
                continue
            if is_hls(s):
                # through the HLS proxy, which adds the headers itself
                cmd += ["-extension_picky", "0", "-seg_max_retry", "3"]
                if self.media["is_live"]:
                    # -copyts: when the stream skips ahead (the server lost segments), ffmpeg's
                    # own "fix" for the jump shifts the sound but not the picture; the sound then
                    # drifts further behind each time and the TV goes silent and stutters.
                    cmd += ["-live_start_index", "-2", "-max_reload", "1000", "-copyts", "-start_at_zero"]
                cmd += seek + ["-i", hls_input(s)]
                continue
            hdr = "".join(f"{k}: {v}\r\n" for k, v in s["headers"].items())
            if hdr:
                cmd += ["-headers", hdr]
            if not s["protocol"].startswith("m3u8"):
                cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
            cmd += seek + ["-i", s["url"]]
        if len(srcs) > 1:
            cmd += ["-map", "0:v:0", "-map", "1:a:0"]
        else:
            cmd += ["-map", "0:v:0?", "-map", "0:a:0?"]
        probe_sources(self.media)
        a = srcs[-1]["acodec"]
        if self.sub_file:
            # Draw the subtitles into the picture. 720p keeps encoding ~5x faster than playback.
            style = sub_force_style(dict(SUB_STYLE, **(self.media.get("sub_style") or {})))
            self.vbitrate = 3500
            cmd += ["-vf", f"scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,subtitles={self.sub_file}:force_style='{style}'"]
        elif not video_ok(srcs[0]):
            # TVs (Rokus especially) only decode 8-bit H.264 up to level 4.2
            self.vbitrate = 5000
            cmd += ["-vf", "scale=w='min(1920,iw)':h='min(1080,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"]
        if self.vbitrate:
            b = self.vbitrate
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{b}k", "-maxrate", f"{b}k",
                    "-bufsize", f"{b * 2}k", "-g", "60", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "160k", "-ac", "2"]
        else:
            cmd += ["-c:v", "copy"]
            # Rokus play only AAC inside HLS (AC-3/E-AC-3/Opus/MP3 give a silent black screen).
            # Unknown audio is converted too: it's cheap and always safe.
            if a != "none" and not re.match(r"(mp4a|aac)", a or ""):
                cmd += ["-c:a", "aac", "-b:a", "160k", "-ac", "2"]
            else:
                cmd += ["-c:a", "copy"]
        if start != self.base:
            # a later part: its timestamps carry on from the earlier ones. +0.1s: the encoder's
            # first frames are stamped a little early (B-frames), which would overlap the end of
            # the previous part; a 0.1s gap is invisible, an overlap upsets some TVs.
            cmd += ["-output_ts_offset", f"{start - self.base + 0.1:.3f}"]
        cmd += ["-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
                "-hls_flags", "single_file+independent_segments", "-hls_segment_type", "mpegts",
                "-hls_segment_filename", ts or self.ts]
        if not self.media["is_live"]:
            cmd += ["-hls_playlist_type", "event"]
        return cmd + [m3u8 or self.m3u8]

    def _parse(self):
        part = self.parts[-1]
        try:
            with open(part["m3u8"], encoding="utf-8") as f:
                txt = f.read()
        except OSError:
            return
        segs, t, dur, br = [], part["t0"], None, None
        for line in txt.splitlines():
            if line.startswith("#EXTINF:"):
                dur = float(line[8:].split(",")[0])
            elif line.startswith("#EXT-X-BYTERANGE:"):
                ln, _, off = line[17:].partition("@")
                br = (int(off or 0), int(ln))
            elif line and not line.startswith("#") and dur is not None and br:
                segs.append((t, dur, part["start"] + br[0], br[1]))
                t += dur
                dur = br = None
        segs = self.kept + segs
        try:
            written = part["start"] + os.path.getsize(part["ts"])
        except OSError:
            written = None
        with self.cond:
            if len(segs) >= len(self.segs):
                self.segs = segs
                self.starts = [s[0] for s in segs]
            if written is not None and written >= self.written:
                self.written = written
            self.cond.notify_all()

    def _watch(self):
        while not self.closed:
            with self.swap:   # a restyle swaps the encoder: don't take its stop for the end
                alive = self.proc.poll() is None
                self._parse()
                if not alive:
                    time.sleep(0.3)
                    self._parse()
                    self.watching = False
                    with self.cond:
                        self.done = True
                        if not self.segs:
                            try:
                                with open(os.path.join(self.dir, "ffmpeg.log"), encoding="utf-8", errors="replace") as f:
                                    err = f.read().strip().splitlines()
                            except OSError:
                                err = []
                            self.error = (err[-1] if err else "the video could not be read")[:200]
                        self.cond.notify_all()
            if not alive:
                if self.segs and not self.media["is_live"]:
                    src = sum(s.get("size") or 0 for s in self.media["sources"])
                    log(f"session {self.id}: done, {self.written / 1e6:.0f} MB"
                        + (f" (ratio {self.written / src:.3f})" if src else ""))
                return
            time.sleep(0.25)

    # ---- waiting for data
    def wait(self, pred, timeout=45, what="the video"):
        end = time.time() + timeout
        with self.cond:
            while not pred():
                if self.error:
                    raise RuntimeError(f"Couldn't play {what}: {self.error}")
                if self.done or self.closed:
                    break
                if time.time() > end:
                    raise RuntimeError("The video is taking too long to load.")
                self.cond.wait(0.5)
            if self.error:
                raise RuntimeError(f"Couldn't play {what}: {self.error}")

    def wait_segments(self, n, timeout=45):
        self.wait(lambda: len(self.segs) >= n, timeout)
        if not self.segs:
            raise RuntimeError("No video data arrived.")

    def seg_index(self, t, timeout=90):
        """Index of the segment that contains time t (waits until it exists)."""
        self.wait(lambda: self.segs and self.segs[-1][0] + self.segs[-1][1] > t, timeout)
        if not self.segs:
            raise RuntimeError("No video data arrived.")
        return max(0, bisect.bisect_right(self.starts, t) - 1)

    def seg_for_byte(self, b):
        offs = [s[2] for s in self.segs]
        return max(0, bisect.bisect_right(offs, b) - 1)

    def virtual_size(self):
        """Size we announce to DLNA TVs (the real size isn't known until the download ends)."""
        if self.vsize or self.media["is_live"]:
            return self.vsize
        srcs = self.media["sources"]
        if self.vbitrate:
            # re-encoding at a capped bitrate: the size is (bitrate x duration) plus TS overhead
            est = (self.vbitrate + 160) * 1000 / 8 * (self.media["duration"] - self.base) * 1.08 + 1_000_000
        elif all(s.get("size") for s in srcs):
            est = sum(s["size"] for s in srcs) * SIZE_RATIO + 1_000_000
        else:
            dur = self.media["duration"]
            self.wait(lambda: self.segs and self.segs[-1][0] + self.segs[-1][1] >= min(20, dur * 0.9), 60)
            if self.done:
                est = self.written
            else:
                s = self.segs[-1]
                est = (s[2] + s[3]) / (s[0] + s[1]) * dur * 1.15
        self.vsize = int(est) // 188 * 188
        return self.vsize

    def cached_until(self):
        if not self.segs:
            return 0.0
        s = self.segs[-1]
        return s[0] + s[1]

    # ---- serving
    def read_at(self, pos, n):
        """Up to n bytes of the stream at pos (from whichever part holds them)."""
        parts = self.parts
        i = max(j for j, p in enumerate(parts) if p["start"] <= pos)
        end = parts[i + 1]["start"] if i + 1 < len(parts) else self.written
        n = min(n, end - pos)
        if n <= 0:
            return b""
        try:
            with open(parts[i]["ts"], "rb") as f:
                f.seek(pos - parts[i]["start"])
                return f.read(n)
        except OSError:
            return b""

    def sent_pos(self):
        """How far into the stream the TV has been sent data (it can't be changed before that)."""
        far = (self.vsize or 0) * 0.97     # ignore the TV peeking at the very end of the file
        return max([v for v in self.reading.values() if not far or v < far] + [self.last_sent])

    def pump(self, wfile, pos, length=None):
        """Send bytes from the growing stream, following it as it's written; pad with nulls."""
        sent, me = 0, object()
        try:
            while length is None or sent < length:
                if self.closed:
                    return
                n = 65536 if length is None else min(65536, length - sent)
                with self.cond:   # atomic with restyle()'s cut-over (see there)
                    chunk = self.read_at(pos + sent, n)
                    if chunk:
                        self.reading[me] = pos + sent + len(chunk)
                if chunk:
                    wfile.write(chunk)
                    sent += len(chunk)
                    if length is None or length > 4_000_000:
                        self.last_sent = pos + sent
                    continue
                if self.done:
                    break
                with self.cond:
                    self.cond.wait(0.5)
        finally:
            self.reading.pop(me, None)
        while length is not None and sent < length:
            n = min(len(NULLS), length - sent)
            wfile.write(NULLS[:n])
            sent += n

    def pump_live(self, wfile, k):
        """Send a live stream from segment k, following the recording segment by segment.
        If the TV falls behind (it stalled or buffered), jump to the newest segment so it
        stays in sync with the broadcast instead of drifting further back."""
        i = k
        while not self.closed:
            segs = self.segs
            if i < len(segs):
                if segs[-1][0] + segs[-1][1] - segs[i][0] > LIVE_MAX_LAG:
                    log(f"session {self.id}: TV fell behind the live stream, catching up")
                    i = max(i, len(segs) - 2)
                _, _, off, ln = segs[i]
                done = 0
                while done < ln:
                    chunk = self.read_at(off + done, min(65536, ln - done))
                    if not chunk:
                        break
                    wfile.write(chunk)
                    done += len(chunk)
                i += 1
            elif self.done:
                return
            else:
                with self.cond:
                    self.cond.wait(0.5)

    def restyle(self, media):
        """Change the subtitles drawn into the picture without the TV noticing: re-encode from
        the first segment the TV hasn't been sent yet, with the new subtitles, and carry on the
        same stream from there. False if that isn't possible right now."""
        with self.swap:
            with self.cond:
                segs, safe = self.segs, self.sent_pos()
            k = next((i for i, x in enumerate(segs) if x[2] >= safe), None)
            if k is None:
                if not segs or segs[-1][2] + segs[-1][3] < safe:
                    return False
                k = len(segs)        # right after the last finished segment
            if k < len(segs):
                t, x = segs[k][0], segs[k][2]
            else:
                t, x = segs[-1][0] + segs[-1][1], segs[-1][2] + segs[-1][3]
            n = len(self.parts)
            new = dict(self.media, subtitles=media["subtitles"], sub=media["sub"], sub_style=media["sub_style"])
            sub_file = self.prepare_subtitles(new, t, f"final{n}.srt")   # fails before touching anything
            if self.media["duration"] and t >= self.media["duration"] - 0.5:
                self.media, self.sub_file = new, sub_file
                return True          # the TV already has the whole video
            ts, m3u8 = os.path.join(self.dir, f"media{n}.ts"), os.path.join(self.dir, f"index{n}.m3u8")
            with self.cond:
                # Cut over first: from here on the TV can't be sent old bytes past x (the new
                # part is empty for now, so it waits a moment for the new encode).
                if self.sent_pos() > x:
                    return False
                self.kept = segs[:k]
                self.parts = [p for p in self.parts if p["start"] < x] + [{"start": x, "ts": ts, "m3u8": m3u8, "t0": t}]
                self.segs, self.starts = self.kept, [s[0] for s in self.kept]
                self.written, self.done = x, False
            old = self.proc
            if old and old.poll() is None:
                old.kill()
                try:
                    old.wait(5)
                except Exception:
                    pass
            self.media, self.sub_file = new, sub_file
            self.proc = subprocess.Popen(self.ffmpeg_cmd(start=t, ts=ts, m3u8=m3u8), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, cwd=self.dir, stderr=self.errfile,
                                         creationflags=NO_WINDOW)
            if not self.watching:
                self.watching = True
                threading.Thread(target=self._watch, daemon=True).start()
            log(f"session {self.id}: subtitles changed from {hms(t)} on (no reload)")
            return True

    def close(self):
        self.closed = True
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(5)
            except Exception:
                pass
        with self.cond:
            self.cond.notify_all()
        try:
            self.errfile.close()
        except Exception:
            pass
        shutil.rmtree(self.dir, ignore_errors=True)


SUB_STYLE = {"size": 20, "bg": 0, "pos": 6, "delay": 0.0}


def new_track(x):
    """A subtitle track to add to a video, from {label, text, and maybe what we know about it}."""
    return dict({k: x[k] for k in ("lang", "synced", "found", "nth", "of") if x.get(k)},
                label=(x.get("label") or "My subtitles")[:60], text=x.get("text") or "")


def sub_on(media):
    i = media.get("sub", -1)
    return i is not None and 0 <= i < len(media.get("subtitles") or []) and not media["is_live"]


def probe_sources(media):
    """Fill in what's actually inside each source (codec, bit depth, H.264 level). Streams found
    by the browser extension arrive with no codec info at all; guessing 'it's fine' is what
    gave Rokus a black screen. Results are cached on the source dicts."""
    for s in media["sources"]:
        if s.get("probed"):
            continue
        s["probed"] = True
        cmd = ["ffprobe", "-v", "error"]
        if is_hls(s):
            cmd += ["-extension_picky", "0", "-i", hls_input(s)]
        else:
            hdr = "".join(f"{k}: {v}\r\n" for k, v in s["headers"].items())
            if hdr:
                cmd += ["-headers", hdr]
            cmd += ["-i", s["url"]]
        cmd += ["-show_entries", "stream=codec_type,codec_name,profile,level,pix_fmt,width,height",
                "-of", "json"]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=25, creationflags=NO_WINDOW)
            streams = json.loads(out.stdout or "{}").get("streams") or []
        except Exception as e:
            log(f"probe failed: {str(e)[:80]}")
            continue
        v = next((x for x in streams if x.get("codec_type") == "video"), None)
        a = next((x for x in streams if x.get("codec_type") == "audio"), None)
        if v and s.get("vcodec") != "none":
            s["vcodec"] = v.get("codec_name") or s.get("vcodec") or ""
            s["vprofile"] = v.get("profile") or ""
            s["vlevel"] = v.get("level") or 0
            s["pix_fmt"] = v.get("pix_fmt") or ""
            s["width"], s["height"] = v.get("width") or 0, v.get("height") or 0
        if a:
            s["acodec"] = a.get("codec_name") or s.get("acodec") or ""
        elif s.get("vcodec") != "none" and len(media["sources"]) == 1 and streams:
            s["acodec"] = "none"
        log(f"stream: video {s.get('vcodec') or '?'} {s.get('vprofile', '')} L{s.get('vlevel', '?')} "
            f"{s.get('pix_fmt', '')}, audio {s.get('acodec') or '?'}")


def video_ok(src):
    """Can the TV decode this video as-is? Only plain 8-bit H.264 up to level 4.2."""
    v = src.get("vcodec") or ""
    if v == "none":
        return True
    if not re.match(r"(avc|h264)", v):
        return False
    if src.get("pix_fmt") and src["pix_fmt"] not in ("yuv420p", "yuvj420p"):
        return False   # 10-bit or 4:2:2/4:4:4
    if re.search(r"10|422|444", src.get("vprofile") or ""):
        return False
    try:
        if (src.get("width") or 0) > 1920 or (src.get("height") or 0) > 1080:
            return False   # e.g. 2600x1080 wide-screen encodes: Rokus show black
        return int(src.get("vlevel") or 0) <= 42
    except (TypeError, ValueError):
        return True


def needs_transcode(media):
    if sub_on(media):
        return True
    probe_sources(media)
    return not video_ok(media["sources"][0])


def session_key(media):
    """Same video + same subtitles + same subtitle style = same session (switching TVs is instant)."""
    if not sub_on(media):
        return media["key"]
    s = media["subtitles"][media["sub"]]
    ident = s.get("url") or hashlib.md5((s.get("text") or "").encode()).hexdigest()
    style = json.dumps(media.get("sub_style") or SUB_STYLE, sort_keys=True)
    return f"{media['key']}|sub={ident}|{style}"


CUE_RE = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})")


def parse_cues(text):
    """Read SRT or WebVTT text into [(start, end, text)]."""
    cues = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        lines = block.strip("\n").split("\n")
        for i, line in enumerate(lines):
            m = CUE_RE.search(line)
            if m:
                g = [int(x or 0) for x in m.groups()]
                a = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
                b = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
                body = "\n".join(lines[i + 1:]).strip()
                body = re.sub(r"</?(c|v|lang|ruby|rt)[^>]*>", "", body)   # WebVTT-only tags
                if body:
                    cues.append((a, b, body))
                break
    return cues


def srt_time(t):
    ms = int(round(max(0.0, t) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def sub_force_style(st):
    """Slider values -> libass style. Sizes and margins are on libass's 288-line canvas."""
    style = [f"FontName=Arial", f"FontSize={int(st['size'])}", "Alignment=2",
             f"MarginV={int(8 + float(st['pos']) / 100 * 230)}", "PrimaryColour=&H00FFFFFF"]
    bg = float(st["bg"])
    if bg > 0:
        alpha = int(round(255 * (1 - bg / 100)))
        style += ["BorderStyle=3", f"OutlineColour=&H{alpha:02X}000000", "BackColour=&H{0:02X}000000".format(alpha),
                  "Outline=2", "Shadow=0"]
    else:
        style += ["BorderStyle=1", "OutlineColour=&H00000000", "Outline=1.6", "Shadow=0.6"]
    return ",".join(style)


def fetch_subtitle(sub, folder):
    """Save a subtitle track into the session folder; returns its file name."""
    if sub.get("text"):
        data = sub["text"]
    elif re.search(r"\.m3u8(\?|$)", sub.get("url", ""), re.I):
        # HLS subtitle playlists are cut into pieces: let ffmpeg join them into one file
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        hdr = "".join(f"{k}: {v}\r\n" for k, v in (sub.get("headers") or {}).items())
        if hdr:
            cmd += ["-headers", hdr]
        cmd += ["-i", sub["url"], "-f", "webvtt", "sub.vtt"]
        subprocess.run(cmd, cwd=folder, capture_output=True, timeout=60, creationflags=NO_WINDOW, check=True)
        return "sub.vtt"
    else:
        raw = http_get(sub["url"], headers=sub.get("headers") or {}, timeout=15)
        for enc in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                data = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
    data = data.replace("\r\n", "\n").lstrip("\ufeff")
    if "#xywh=" in data:
        raise RuntimeError("that's a preview-thumbnail track, not subtitles")
    if data.startswith("WEBVTT"):
        ext = "vtt"
    elif "[Script Info]" in data:
        ext = "ass"
    elif re.search(r"\d+:\d\d:\d\d,\d{3}\s*-->", data):
        ext = "srt"
    elif "-->" in data:
        ext, data = "vtt", "WEBVTT\n\n" + data
    else:
        raise RuntimeError("not a subtitle file")
    name = f"sub.{ext}"
    with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
        f.write(data)
    return name


CUE_CACHE = {}
CUE_LOCK = threading.Lock()
TAG_RE = re.compile(r"<[^>]+>|\{\\[^}]*\}")


def load_cues(sub):
    """A subtitle track as a sorted list of [start, end, text] (for the Roku channel)."""
    ident = sub.get("url") or hashlib.md5((sub.get("text") or "").encode()).hexdigest()
    with CUE_LOCK:   # a background prefetch and a click may want the same track
        if ident not in CUE_CACHE:
            CUE_CACHE[ident] = _read_cues(sub, ident)
        return CUE_CACHE[ident]


def _read_cues(sub, ident):
    cues = sorted([round(a, 3), round(b, 3), TAG_RE.sub("", text).strip()] for a, b, text in raw_cues(sub))
    cues = [c for c in cues if c[2]]
    if not cues:
        raise RuntimeError("no subtitle lines found in it")
    return cues


def raw_cues(sub):
    """A subtitle track as [(start, end, text)], formatting tags kept."""
    ident = sub.get("url") or hashlib.md5((sub.get("text") or "").encode()).hexdigest()
    folder = os.path.join(WORK, "subs", hashlib.md5(ident.encode()).hexdigest()[:10])
    os.makedirs(folder, exist_ok=True)
    raw = fetch_subtitle(sub, folder)
    if raw.endswith(".ass"):
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", raw, "conv.srt"],
                       cwd=folder, capture_output=True, timeout=30, creationflags=NO_WINDOW, check=True)
        raw = "conv.srt"
    with open(os.path.join(folder, raw), encoding="utf-8", errors="replace") as f:
        return parse_cues(f.read())


# ---------------------------------------------------------------------------- subtitle auto-sync
# Lines subtitles up with the movie by listening to it (the idea behind ffsubsync/alass): the
# soundtrack becomes a "someone is talking" signal at 10 ms steps, the subtitles a "a line is on
# screen" signal, and every possible shift (and the usual frame-rate stretches, for subtitles
# made for a 25 fps release of a 23.976 fps movie) is scored by how well the two agree. Several
# stretches spread over the movie are sampled, so a slow drift is caught and corrected too.

SYNC_FPS = 100                # analysis steps per second
SYNC_RANGE = 180.0            # subtitles can be off by up to this much either way (seconds)
SYNC_WINDOW = 150.0           # length of each sampled stretch of the soundtrack
SYNC_SCALES = (1.0, 25 / 23.976, 23.976 / 25, 24 / 23.976, 23.976 / 24, 25 / 24, 24 / 25)


def sync_windows(duration):
    """Where to listen: (start, length) stretches covering the movie."""
    if not duration:
        return [(0.0, 600.0)]
    if duration <= 900:
        return [(0.0, duration)]
    n = 6 if duration > 2400 else 4
    span = duration - SYNC_WINDOW
    return [(span * (0.04 + 0.92 * i / (n - 1)), SYNC_WINDOW) for i in range(n)]


def read_audio(src, t0, dur, stop=None):
    """About [t0, t0 + dur) of a source's soundtrack: (16 kHz mono samples as an int16 numpy
    array, where exactly they start). stop(): True to give up right away (the download is killed)."""
    import numpy as np
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    # No seek for the very start: "seek to 0" makes ffmpeg drop the first second of a stream.
    seek = ["-ss", f"{t0:.3f}"] if t0 > 0 else []
    own = st = None
    if src.get("local"):
        cmd += seek + ["-i", src["local"]]
    elif is_hls(src):
        # Through a proxy of its own (the one the TV is being fed keeps state about where it
        # is), which hands ffmpeg only the segments of this stretch: see trim_playlist.
        own = dict(src, pid=None)
        url = hls_input(own)
        st = HLS_PROXY[own["pid"]]
        st["window"] = (t0, dur)
        cmd += ["-extension_picky", "0", "-seg_max_retry", "3", "-i", url]
    else:
        hdr = "".join(f"{k}: {v}\r\n" for k, v in (src.get("headers") or {}).items())
        if hdr:
            cmd += ["-headers", hdr]
        if src["url"].startswith("http"):
            cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        cmd += seek + ["-i", src["url"]]
    # first_pts=0: sound that starts a little after the picture (or after the seek point) is
    # padded with silence, so sample n is always exactly n/16000 s after t0
    cmd += ([] if own else ["-t", f"{dur:.3f}"]) + ["-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
                                                    "-af", "aresample=async=1:first_pts=0", "-f", "s16le", "pipe:1"]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=NO_WINDOW)
    give_up = time.time() + max(90, dur * 1.5)
    try:
        while True:
            try:
                pcm, err = proc.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if stop and stop():
                    raise RuntimeError("stopped")
                if time.time() > give_up:
                    raise RuntimeError("the video's server is too slow")
    finally:
        if proc.poll() is None:      # stopped or too slow: don't leave it downloading
            proc.kill()
            proc.communicate()
        if own:   # its downloaded segments would otherwise stay in memory for good
            HLS_PROXY.pop(own["pid"], None)
            for fut in list(st["cache"].values()):
                fut.cancel()
            st["cache"].clear()
    if len(pcm) < 16000 * 2 * min(dur, 20):   # under 20 s of sound: it didn't really work
        err = err.decode(errors="replace").strip().splitlines()
        raise RuntimeError((err[-1][-120:] if err else "") or "couldn't read the sound")
    if own:
        if "window_start" not in st:
            raise RuntimeError("couldn't tell where in the stream that was")
        t0 = st["window_start"]
    return np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype=np.int16), max(0.0, t0)


def speech_signal(pcm):
    """How much it sounds like someone is talking, every 10 ms (zero mean, unit spread).
    Speech sits in the 300-3400 Hz band and comes and goes syllable by syllable; music,
    rumble and hiss either spread over all frequencies or hold steady."""
    import numpy as np
    x = pcm.astype(np.float32) / 32768.0
    hop, win = 16000 // SYNC_FPS, 400
    n = (len(x) - win) // hop + 1
    if n < SYNC_FPS * 5:
        return None
    w = np.hanning(win).astype(np.float32)
    band, total = np.empty(n, np.float32), np.empty(n, np.float32)
    for a in range(0, n, 8000):   # in chunks: a whole movie's spectra wouldn't fit in memory
        b = min(n, a + 8000)
        idx = np.arange(a, b)[:, None] * hop + np.arange(win)[None, :]
        p = np.abs(np.fft.rfft(x[idx] * w, axis=1)) ** 2        # 40 Hz per bin
        band[a:b] = p[:, 8:86].sum(1)
        total[a:b] = p[:, 1:].sum(1)
    e = 10 * np.log10(band + 1e-9)
    # loudness above the recent background (its 15th percentile over ~4 s)
    k = 4 * SYNC_FPS
    pad = np.pad(e, (k // 2, k - k // 2 - 1), mode="edge")
    floor = np.percentile(np.lib.stride_tricks.sliding_window_view(pad, k)[:, ::4], 15, axis=1)
    loud = np.clip((e - floor) / 12.0, 0, 1)
    voice = np.clip(band / (total + 1e-9) * 1.4 - 0.2, 0, 1)   # share of energy in the voice band
    v = np.convolve(loud * voice, np.ones(5) / 5, mode="same")
    v = steady_removed(v)
    sd = v.std()
    return (v - v.mean()) / sd if sd > 1e-6 else None


def steady_removed(x):
    """Keep only the changes (talking starts, stops): what pins the timing down. Without this a
    long stretch of chatter or of subtitles matches about equally well at many shifts."""
    import numpy as np
    k = 4 * SYNC_FPS
    return x - np.convolve(x, np.ones(k) / k, mode="same")


def cue_signal(cues, scale, t0, n):
    """1 where a (stretched) subtitle line is on screen, from time t0 on, n steps."""
    import numpy as np
    d = np.zeros(n + 1, np.float32)
    for a, b, _ in cues:
        i = int(round((a * scale - t0) * SYNC_FPS))
        j = int(round((b * scale - t0) * SYNC_FPS))
        if j <= 0 or i >= n:
            continue
        d[max(i, 0)] += 1
        d[min(j, n)] -= 1
    return (np.cumsum(d)[:n] > 0).astype(np.float32)


def sync_score(windows, cues, scale, rng):
    """For every shift in [-rng, rng]: how well the subtitles match the speech, per window."""
    import numpy as np
    R = int(rng * SYNC_FPS)
    curves = []
    for t0, v in windows:
        g = steady_removed(cue_signal(cues, scale, t0 - rng, len(v) + 2 * R))
        # r[k] = sum v[i] * g[i + k]; a shift of `off` seconds lines g up at k = R - off
        size = 1 << int(np.ceil(np.log2(len(g) + len(v))))
        r = np.fft.irfft(np.fft.rfft(g, size) * np.conj(np.fft.rfft(v, size)), size)[:2 * R + 1]
        curves.append(r[::-1] / len(v))    # index o -> shift (o - R) / SYNC_FPS
    return curves


def peak(curve, lo=0, hi=None):
    """Best index in curve[lo:hi], refined between steps (when the top isn't on the edge)."""
    hi = len(curve) if hi is None else hi
    i = lo + int(curve[lo:hi].argmax())
    if lo < i < hi - 1:
        a, b, c = curve[i - 1], curve[i], curve[i + 1]
        den = a - 2 * b + c
        if den < 0:
            return i + max(-0.5, min(0.5, 0.5 * (a - c) / den))
    return float(i)


NOISE_RE = re.compile(r"^(?:[\[(（【][^\])）】]*[\])）】]|[♪♫#].*|.*[♪♫#])$")


def spoken(text):
    """Is this subtitle line something people say? '[door slams]', '(MUSIC)' and '♪ la la ♪'
    aren't: there's no talking to match them to."""
    lines = [x.strip(" -–—\t") for x in TAG_RE.sub("", text).split("\n")]
    return any(x and re.search(r"\w", x) and not NOISE_RE.match(x) for x in lines)


def find_sync(windows, cues, progress=None):
    """windows: [(start time, speech signal)]. Returns a dict: scale, a, b (a cue at time t belongs
    at scale*t + a + b*scale*t), score, and how many stretches agree / say something else."""
    import numpy as np
    R = int(SYNC_RANGE * SYNC_FPS)
    guard = 2 * SYNC_FPS
    best = None
    for n, scale in enumerate(SYNC_SCALES):
        curves = sync_score(windows, cues, scale, SYNC_RANGE)
        total = np.sum(curves, axis=0)
        o = int(total.argmax())
        # another frame rate must beat the plain one clearly: 1.001 apart is nearly a tie
        if not best or total[o] > best[3] * 1.05:
            best = (scale, o, curves, total[o], total)
        if progress:
            progress(n + 1, len(SYNC_SCALES))
    scale, o, curves, top, total = best
    # how far the best shift stands out from the best other one (away from its own hump)
    rest = np.concatenate([total[:max(0, o - guard)], total[o + guard:]])
    score = float(top / max(rest.max(), 1e-9)) if top > 0 else 0.0
    off = (o - R) / SYNC_FPS

    # Each stretch on its own. Near the overall answer: its exact shift (they differ a little
    # when there's a slow drift). Over the whole range: does it, by itself, pick the same
    # answer (then it "agrees": that can't be luck), or clearly another one ("differs")?
    pts, agree, differ, usable = [], 0, 0, 0
    near = int(3 * SYNC_FPS)
    for (t0, v), c in zip(windows, curves):
        t1 = t0 + len(v) / SYNC_FPS
        lines = sum(1 for x, y, _ in cues if x * scale + off < t1 and y * scale + off > t0)
        if lines < 5:
            continue          # (almost) nobody talks here: says nothing either way
        usable += 1
        lo, hi = max(0, o - near), min(len(c), o + near + 1)
        own = int(c.argmax())
        other = np.concatenate([c[:max(0, own - guard)], c[own + guard:]])
        clear = c[own] / max(other.max(), 1e-9) if c[own] > 0 else 0.0
        if lo <= own < hi:
            agree += 1
        elif clear >= 1.3:
            differ += 1
        p = peak(c, lo, hi)
        strength = (c[int(round(p))] - np.median(c)) / (c.std() + 1e-9)
        if strength > 3:
            pts.append(((t0 + t1) / 2, (p - R) / SYNC_FPS, strength))
    a, b = off, 0.0
    if pts:
        t, y, w = (np.array(x, float) for x in zip(*pts))
        order = np.argsort(y)      # weighted median: one odd stretch can't pull it away
        a = float(y[order][np.searchsorted(np.cumsum(w[order]), w.sum() / 2)])
        if len(pts) >= 3 and t.max() - t.min() > 600:
            ok = np.abs(y - a) < 1.5
            for _ in range(2):   # fit a line, drop the stretches that disagree, fit again
                if ok.sum() < 3:
                    break
                A = np.vstack([np.ones(ok.sum()), t[ok]]).T * np.sqrt(w[ok])[:, None]
                c0, c1 = np.linalg.lstsq(A, y[ok] * np.sqrt(w[ok]), rcond=None)[0]
                ok = np.abs(y - (c0 + c1 * t)) < 0.35
            else:
                # a real drift, not just the stretches' own few hundredths of scatter (and not
                # a frame-rate stretch: those are handled above)
                if ok.sum() >= 3 and 0.15 < abs(c1) * (t.max() - t.min()) and abs(c1) < 0.002:
                    a, b = float(c0), float(c1)
    return {"scale": scale, "a": a, "b": b, "score": score, "agree": agree, "differ": differ,
            "usable": usable}


SYNC_CACHE = {}     # (video, subtitle track) -> the answer found before


def sync_listen(media, local=None, progress=None, stop=None, sounds=None):
    """Listen to stretches of the movie: [(start time, speech signal)], cut into pieces of a
    few minutes so that they can check each other. local: a finished local copy of the video
    (much faster than the internet source). stop(): True to give up. sounds: a list that gets
    the sound itself, [(start time, samples)], for hear_words."""
    try:
        import numpy as np
    except ImportError:
        raise RuntimeError("it needs numpy: run 'pip install numpy' and restart Projecter")
    src = {"local": local} if local else media["sources"][-1]   # [-1]: the sound, when split
    if not local and is_hls(src) and len(src.get("variants") or []) > 1 and src.get("vcodec") != "none":
        # sound and picture in one stream that comes in several qualities: the smallest one
        # sounds the same and downloads many times faster
        src = dict(src, url=src["variants"][-1], variants=[src["variants"][-1]])   # (often sound only)
    spans = sync_windows(media.get("duration") or 0)
    done, errors = [0], []

    def one(span):
        v, at = None, span[0]
        for attempt in range(2):     # a hiccup on the video's server: try that stretch again
            if stop and stop():
                return None
            try:
                pcm, at = read_audio(src, *span, stop=stop)
                v = speech_signal(pcm)
                if sounds is not None and v is not None:
                    n = min(len(pcm), int(WORDS_TOTAL / len(spans) * 16000))
                    k = (len(pcm) - n) // 2
                    sounds.append((at + k / 16000, pcm[k:k + n].copy()))
                break
            except Exception as e:
                if stop and stop():
                    return None
                errors.append(str(e))
                time.sleep(1)
        done[0] += 1
        if progress:
            progress(done[0] / len(spans))
        return (at, v) if v is not None else None

    with ThreadPoolExecutor(3) as ex:
        windows = [w for w in ex.map(one, spans) if w]
    if stop and stop():
        raise RuntimeError("stopped")
    if len(windows) < (len(spans) + 1) // 2:    # most stretches unreadable: don't guess
        raise RuntimeError(f"couldn't listen to the video ({errors[-1][:90]})" if errors
                           else "couldn't hear anything in the video")
    cut = []
    for t0, v in windows:
        k = max(1, int(np.ceil(len(v) / (250 * SYNC_FPS))))
        step = len(v) // k
        for i in range(k):
            piece = v[i * step:(i + 1) * step if i < k - 1 else len(v)]
            if piece.std() > 1e-6:
                cut.append((t0 + i * step / SYNC_FPS, (piece - piece.mean()) / piece.std()))
    return cut


# ---------------------------------------------------------------------------- what is being said
# Timing alone can't tell a full transcript from a shortened one: both light up when people
# talk. So a few minutes of the movie are also run through speech recognition (Whisper, on this
# computer: nothing is uploaded, no account), and the subtitle files are compared with the words.

WORDS_TOTAL = 450.0         # how much of the movie is run through it, all stretches together (seconds)
WHISPER = {"model": None, "failed": False}
WHISPER_LOCK = threading.Lock()


def say_words(text):
    """Text -> plain lower-case words, accents and punctuation dropped, for comparing."""
    return title_key(re.sub(r"['’`]", "", TAG_RE.sub("", text))).split()


def hear_words(sounds):
    """The words spoken in [(start time, 16 kHz samples)]: {lang, spans, words: [(start, end, word)]},
    or None when speech recognition isn't installed or can't run (it's a bonus, not a must)."""
    with WHISPER_LOCK:
        if WHISPER["failed"] or not sounds:
            return None
        try:
            import numpy as np
            if not WHISPER["model"]:
                os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")   # no console to draw them on
                from faster_whisper import WhisperModel
                # the first time, this downloads the model (about 150 MB)
                WHISPER["model"] = WhisperModel("base", device="cpu", compute_type="int8",
                                                cpu_threads=max(2, (os.cpu_count() or 4) // 2))
            got = []
            for t0, pcm in sorted(sounds, key=lambda x: x[0]):
                segs, info = WHISPER["model"].transcribe(
                    pcm.astype(np.float32) / 32768, beam_size=1, word_timestamps=True, vad_filter=True,
                    condition_on_previous_text=False)
                words = [(t0 + w.start, t0 + w.end, x) for sg in segs for w in (sg.words or [])
                         for x in say_words(w.word)]
                got.append((info.language, (t0, t0 + len(pcm) / 16000), words))
        except ImportError:
            WHISPER["failed"] = True
            log("subtitles: speech recognition isn't installed (pip install faster-whisper): "
                "judging files by their timing only")
            return None
        except Exception as e:
            log(f"subtitles: speech recognition didn't work: {str(e)[:120]}")
            return None
    count = {}
    for lang, _, words in got:
        count[lang] = count.get(lang, 0) + len(words)
    lang = max(count, key=count.get)
    got = [g for g in got if g[0] == lang]        # (a scene in another language says nothing)
    words = [w for g in got for w in g[2]]
    if len(words) < 60:
        return None                               # hardly any talking: can't judge by it
    log(f"subtitles: heard {len(words)} words, spoken language: {lang}")
    return {"lang": lang, "spans": [g[1] for g in got], "words": words}


def word_fit(cues, said):
    """How well (synced) subtitles in the spoken language say what is said: (score 0-1, share of
    the spoken words that are in them). Missing words and extra words both cost."""
    from difflib import SequenceMatcher
    same = heard = written = 0
    for t0, t1 in said["spans"]:
        a = [w for x, y, w in said["words"] if t0 <= x < t1]
        b = [w for x, y, text in cues if y > t0 and x < t1 for w in say_words(text)]
        same += sum(m.size for m in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks())
        heard += len(a)
        written += len(b)
    return (2 * same / max(1, heard + written), same / max(1, heard))


def time_fit(cues, said):
    """The same for subtitles in another language than the one spoken, where words can't be
    compared: are lines on screen when someone talks, and only then? (0-1)"""
    import numpy as np
    hit = talk = shown = 0
    for t0, t1 in said["spans"]:
        n = int((t1 - t0) * 10)
        v, g = np.zeros(n, bool), np.zeros(n, bool)
        for lines, out, pad in ((said["words"], v, 0.3), (cues, g, 0.0)):
            for x, y, _ in lines:
                if y > t0 and x < t1:
                    out[max(0, int((x - pad - t0) * 10)):max(0, int((y + pad - t0) * 10))] = True
        hit += int((v & g).sum())
        talk += int(v.sum())
        shown += int(g.sum())
    return 2 * hit / max(1, talk + shown)


def sync_match(heard, cues, progress=None):
    """Fit subtitle lines [(start, end, text)] to what sync_listen heard. Returns find_sync's
    answer, or raises when there's no sure one."""
    said = [c for c in cues if spoken(c[2])]
    if len(said) < max(10, len(cues) * 0.3):
        said = cues        # (nearly) all "noise" lines: an odd file, use what there is
    if len(said) < 10:
        raise RuntimeError("that track has too few lines to line up")
    r = find_sync(heard, said, progress)
    log(f"subtitle sync: score {r['score']:.2f}, {r['agree']} of {r['usable']} stretches agree, "
        f"{r['differ']} differ")
    # Sure when the overall match stands out, or when two stretches each found the very same
    # answer by themselves.
    if not (r["score"] >= 1.3 or r["agree"] >= 2):
        raise RuntimeError("couldn't match these subtitles to the speech (are they for this video?)")
    if r["differ"] > r["agree"]:
        raise RuntimeError("these subtitles fit only part of this video (they look made for a "
                           "different cut of it), so one timing can't fix them")
    return r


def sync_apply(cues, r, duration=0):
    """The lines moved to where the answer r says they belong, and a report of what changed."""
    scale, a, b = r["scale"], r["a"], r["b"]

    def fix(t):
        t = t * scale
        return t + a + b * t

    out = [(fix(x), fix(y), text) for x, y, text in cues]
    mid = (duration or cues[-1][1]) / 2
    shift = fix(mid) - mid
    report = {"shift": round(shift, 2), "stretch": round(scale * (1 + b), 5), "sure": round(r["score"], 1),
              "agree": r["agree"], "usable": r["usable"], "differ": r["differ"]}
    log(f"subtitle sync: shift {shift:+.2f}s at the middle, stretch {scale * (1 + b):.5f}")
    return out, report


HEARD = {}          # video -> what listen() found (the last few videos)
LISTEN_LOCK = threading.Lock()


def listen(media, local=None, progress=None, stop=None, words=False):
    """Listen to the video once and remember it, so another track or language takes seconds:
    {speech: for sync_match, said: from hear_words (when words=True)}."""
    with LISTEN_LOCK:
        h = HEARD.get(media["key"])
        if not h:
            sounds = []
            h = {"speech": sync_listen(media, local, progress, stop, sounds), "sounds": sounds}
            while len(HEARD) >= 3:
                HEARD.pop(next(iter(HEARD)))
            HEARD[media["key"]] = h
        if words and "said" not in h:
            h["said"] = hear_words(h["sounds"])
            h["sounds"] = []
        return h


def auto_sync(media, sub, local=None, progress=None):
    """Work out the timing of a subtitle track from the movie's sound. Returns (cues, report)."""
    cues = sorted(raw_cues(sub))
    key = (media.get("key"), sub.get("url") or hashlib.md5((sub.get("text") or "").encode()).hexdigest())
    r = SYNC_CACHE.get(key)
    if not r:
        heard = listen(media, local, lambda f: progress and progress(0.85 * f))["speech"]
        r = SYNC_CACHE[key] = sync_match(heard, cues, lambda i, n: progress and progress(0.85 + 0.15 * i / n))
    return sync_apply(cues, r, media.get("duration") or 0)


# ---------------------------------------------------------------------------- finding subtitles
# Works out which movie or episode a video is from its title, fetches subtitles for it from
# free sources that need no account, lines each file up with the speech, and keeps the one that
# matches what is said best.

SUB_LANGS = {"en": "English", "fr": "French"}
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")
YIFY = "https://yifysubtitles.ch"
GESTDOWN = "https://api.gestdown.info"
# Release tags: what follows one is never part of the title ("The.Matrix.1999.1080p.BluRay.x264")
TITLE_TECH = re.compile(r"\b(2160p|1080p|720p|480p|360p|4k|uhd|blu-?ray|b[rd]rip|web-?dl|webrip|hdrip|dvdrip|"
                        r"hdtv|hdcam|x26[45]|h\.?26[45]|hevc|10bit|vostfr|multi-?subs?)\b", re.I)
# Things sites write around a title. Whole phrases only: single words like "free" and "movie"
# are in real titles too (Free Solo, Movie 43), so those are settled by the lookup instead.
TITLE_JUNK = re.compile(r"\b(full (movie|film|episode)s?|watch (it )?online|online (for )?free|for free|"
                        r"free online|eng(lish)? sub(title)?s?|with subtitles|sub(bed|titled)|dubbed|"
                        r"official (trailer|video)|in hd|hd quality)\b", re.I)


def title_key(t):
    import unicodedata
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode()   # é -> e
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def parse_title(raw):
    """A page or video title -> what to look up: {query, year, season, episode, also}.
    `also`: other ways to read it, for when the lookup doesn't know the first."""
    t = re.sub(r"\.(mkv|mp4|avi|m3u8|webm)\b", " ", raw or "", flags=re.I)
    if t.count(".") + t.count("_") > 2 and " " not in t.strip():
        t = re.sub(r"[._]+", " ", t)                    # Some.Movie.2010.1080p
    season = episode = None
    m = (re.search(r"\bS(\d{1,2})\s*[.:x-]?\s*E(\d{1,3})\b", t, re.I)
         or re.search(r"\bseason\s*(\d{1,2})\b.{0,25}?\bepisode\s*(\d{1,3})\b", t, re.I)
         or re.search(r"\b(\d{1,2})x(\d{2,3})\b", t))
    cut = False
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
        cut = bool(title_key(t[:m.start()]))
        t = t[:m.start()] if cut else t[m.end():]
    m = TITLE_TECH.search(t)
    if m and title_key(t[:m.start()]):
        t = t[:m.start()]
    # The year: in brackets it's surely one. Bare, it may be part of the title (Blade Runner
    # 2049, Wonder Woman 1984): both readings are kept.
    year, also = None, []
    this_year = time.localtime().tm_year
    m = re.search(r"[(\[]\s*((?:19|20)\d\d)\s*[)\]]", t)
    if m and title_key(t[:m.start()]):
        year, t, cut = int(m.group(1)), t[:m.start()], True
    else:
        m = next((x for x in re.finditer(r"(?<![\d.])((?:19|20)\d\d)(?!\d)", t)
                  if 1920 <= int(x.group(1)) <= this_year + 1 and title_key(t[:x.start()])), None)
        if m:
            also.append(t[:m.end()])
            year, t, cut = int(m.group(1)), t[:m.start()], True

    def clean(x):
        x = TITLE_JUNK.sub(" ", re.sub(r"[\[\](){}]", " ", x))
        # "Site name | Title" / "Title - Site": the piece next to the year or episode number
        # when there was one, otherwise the longest
        parts = [y.strip(" -–—|:•·,") for y in re.split(r"\s+[|•·–—-]\s+|\s*\|\s*", x)]
        parts = [y for y in parts if title_key(y)]
        if not parts:
            return ""
        best = parts[-1] if cut else max(parts, key=lambda y: len(title_key(y)))
        return re.sub(r"\s+", " ", best).strip()

    query = clean(t)
    more = [clean(x) for x in also]
    # "Watch X": with and without the first word ("Watch Free Guy" / "Watch Dogs")
    for q in [query] + more[:]:
        w = q.split()
        if len(w) > 1 and w[0].lower() in ("watch", "regarder", "voir", "stream"):
            more.append(" ".join(w[1:]))
    return {"query": query, "year": year, "season": season, "episode": episode,
            "also": [q for q in dict.fromkeys(more) if q and q != query]}


def identify(raw, page=""):
    """Which movie or show is this? {imdb, title, year, kind: movie|show, season, episode} or
    None. raw: the page's or video's title; page: its address (often has the title in it too)."""
    from difflib import SequenceMatcher
    tries = [parse_title(raw)]
    slug = urllib.parse.unquote(urllib.parse.urlparse(page or "").path)
    slug = re.sub(r"[-_+/.]+", " ", re.sub(r"\.(html?|php|aspx?)$", "", slug)).strip()
    if title_key(slug):
        tries.append(parse_title(slug))
    guess = None
    for q in tries:
        readings = [(q["query"], q["year"])] + [(x, q["year"] if x in q["query"] or q["query"] in x and len(x) < len(q["query"]) else None)
                                               for x in q["also"]]
        best = None
        for text, year in readings:
            words = text.split()
            for n in range(len(words), max(0, len(words) - 4), -1):    # a site's name may trail the title
                query = " ".join(words[:n])
                if len(title_key(query)) < 2:
                    break
                try:
                    url = f"https://v3.sg.media-imdb.com/suggestion/x/{urllib.parse.quote(title_key(query))}.json"
                    hits = json.loads(http_get(url, headers={"User-Agent": BROWSER_UA}, timeout=10)).get("d") or []
                except Exception as e:
                    log(f"title lookup failed: {str(e)[:80]}")
                    return None
                first = None
                for h in hits:
                    kind = {"movie": "movie", "tvMovie": "movie", "video": "movie", "short": "movie",
                            "tvSeries": "show", "tvMiniSeries": "show"}.get(h.get("qid"))
                    if not kind or not re.fullmatch(r"tt\d+", str(h.get("id", ""))):
                        continue
                    if (kind == "show") != bool(q["season"]):
                        continue
                    first = first or (h, kind)
                    score = SequenceMatcher(None, title_key(h.get("l")), title_key(query)).ratio()
                    if year and h.get("y") and kind == "movie":
                        score += 0.15 if abs(h["y"] - year) <= 1 else -0.3
                    score -= 0.02 * (len(words) - n)        # the whole title read beats a shortened one
                    if not best or score > best[0]:
                        best = (score, h, kind)
                if first and not guess and n == len(words) >= 3 and text == q["query"]:
                    guess = first + (q,)
                if best and best[0] >= 0.9 and n < len(words):
                    break                                   # found by dropping trailing words: enough
        if best and best[0] >= 0.9:
            _, h, kind = best
            return {"imdb": h["id"], "title": h.get("l") or q["query"], "year": h.get("y"), "kind": kind,
                    "season": q["season"], "episode": q["episode"]}
    if guess:
        # No title like it, but the lookup knows titles by their other names too (a film's
        # French title): trust its first answer for a long, specific title. A wrong guess costs
        # little: subtitles that don't match the speech are never used.
        h, kind, q = guess
        return {"imdb": h["id"], "title": h.get("l") or q["query"], "year": h.get("y"), "kind": kind,
                "season": q["season"], "episode": q["episode"]}
    return None


def sub_text(raw):
    """Subtitle file bytes -> text (older files are rarely UTF-8, French ones especially)."""
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue


def yify_subtitles(info, lang):
    """Movie subtitles from YIFY Subtitles: [(label, download function)], best rated first."""
    page = http_get(f"{YIFY}/movie-imdb/{info['imdb']}", headers={"User-Agent": BROWSER_UA}, timeout=15)
    page = page.decode("utf-8", "replace")
    found = []
    for row in re.findall(r'<tr data-id="\d+">(.*?)</tr>', page, re.S):
        language = re.search(r'sub-lang">\s*([^<]+)', row)
        link = re.search(r'href="(/subtitles/[^"]+)"', row)
        rating = re.search(r'label[^>]*>\s*(-?\d+)', row)
        if not (language and link) or language.group(1).strip().lower() != SUB_LANGS[lang].lower():
            continue

        def get(path=link.group(1)):
            import io
            import zipfile
            data = http_get(f"{YIFY}{path.replace('/subtitles/', '/subtitle/', 1)}.zip", timeout=20,
                            headers={"User-Agent": BROWSER_UA, "Referer": YIFY + path})
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                files = [f for f in z.infolist() if f.filename.lower().endswith((".srt", ".vtt", ".ass", ".ssa"))
                         and f.file_size < 5_000_000]      # a subtitle file is never that big
                return sub_text(z.read(files[0]))
        found.append((int(rating.group(1)) if rating else 0, get))
    found.sort(key=lambda x: -x[0])
    return [(f"{SUB_LANGS[lang]} (found for you)", get) for _, get in found]


def gestdown_subtitles(info, lang):
    """Episode subtitles from Gestdown (an open mirror of Addic7ed), most downloaded first."""
    if not (info["season"] and info["episode"]):
        return []
    hdr = {"User-Agent": BROWSER_UA}
    shows = json.loads(http_get(f"{GESTDOWN}/shows/search/{urllib.parse.quote(info['title'], safe='')}",
                                headers=hdr, timeout=15)).get("shows") or []
    from difflib import SequenceMatcher
    shows.sort(key=lambda x: -SequenceMatcher(None, title_key(x.get("name")), title_key(info["title"])).ratio())
    if not shows:
        return []
    url = f"{GESTDOWN}/subtitles/get/{shows[0]['id']}/{info['season']}/{info['episode']}/{lang}"
    subs = json.loads(http_get(url, headers=hdr, timeout=15)).get("matchingSubtitles") or []
    subs = sorted((x for x in subs if x.get("completed") and x.get("downloadUri")),
                  key=lambda x: -(x.get("downloadCount") or 0))
    return [(f"{SUB_LANGS[lang]} (found for you)",
             lambda uri=x["downloadUri"]: sub_text(http_get(GESTDOWN + uri, headers=hdr, timeout=20)))
            for x in subs]


OPENSUBS = "https://rest.opensubtitles.org"


def opensubtitles_subtitles(info, lang):
    """Movie or episode subtitles from OpenSubtitles' open search, most downloaded first."""
    code = {"en": "eng", "fr": "fre"}[lang]
    hdr = {"User-Agent": "TemporaryUserAgent", "X-User-Agent": "TemporaryUserAgent"}
    path = f"imdbid-{int(info['imdb'][2:])}/sublanguageid-{code}"
    if info["kind"] == "show":
        if not (info["season"] and info["episode"]):
            return []
        path = f"episode-{info['episode']}/imdbid-{int(info['imdb'][2:])}/season-{info['season']}/sublanguageid-{code}"
    rows = json.loads(http_get(f"{OPENSUBS}/search/{path}", headers=hdr, timeout=15))
    rows = [x for x in rows if isinstance(x, dict) and str(x.get("SubFormat", "")).lower() in ("srt", "vtt", "ass", "ssa")
            and str(x.get("SubDownloadLink", "")).startswith("https://") and x.get("SubBad") != "1"]
    rows.sort(key=lambda x: -int(x.get("SubDownloadsCnt") or 0))

    def get(url):
        import gzip
        import io
        with gzip.GzipFile(fileobj=io.BytesIO(http_get(url, headers=hdr, timeout=20))) as z:
            return sub_text(z.read(5_000_000))        # a subtitle file is never bigger than that
    return [(f"{SUB_LANGS[lang]} (found for you)", lambda url=x["SubDownloadLink"]: get(url)) for x in rows]


def subtitle_candidates(info, lang):
    """Every subtitle file the sites have for it, the likeliest first. More than one site is
    asked: each has films the other lacks, and one being down mustn't mean no subtitles."""
    first = gestdown_subtitles if info["kind"] == "show" else yify_subtitles
    found, failed = [], []
    for site in (first, opensubtitles_subtitles):
        try:
            found.append(site(info, lang)[:8])
        except urllib.error.HTTPError as e:
            if e.code != 404:
                failed.append(f"error {e.code}")
        except Exception as e:
            failed.append(str(e)[:60])
    # taking turns between the sites: the top of each list first
    files = [g[i] for i in range(8) for g in found if i < len(g)]
    if not files and len(failed) == 2:
        raise RuntimeError(f"the subtitle sites didn't answer ({failed[0]})")
    return files


FOUND_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "found_subtitles")


def find_subtitles(media, lang, prep, local=None, another=False):
    """Find subtitles in `lang` for this video and line them up with it. Returns a track
    {label, text, ...}; raises RuntimeError saying (in plain words) why there isn't one.
    another: not the one picked last time, the next best.
    prep: the progress shown on screen ({step, progress, detail, skip})."""
    def stage(i, detail=""):
        if prep.get("skip"):
            raise RuntimeError("skipped")
        prep.update(step=i, progress=0.0, detail=detail)

    stage(1)
    info = identify(media.get("title") or "", media.get("page") or "")
    if not info:
        raise RuntimeError("couldn't tell which movie or show this is from its title")
    name = info["title"] + (f" S{info['season']:02d}E{info['episode']:02d}" if info["season"] else
                            f" ({info['year']})" if info["year"] else "")
    prep["found"] = name
    log(f"subtitles: this is {name} [{info['imdb']}]")
    if info["kind"] == "show" and not info["episode"]:
        raise RuntimeError(f"couldn't tell which episode of {info['title']} this is")
    # the same movie at the same length, done before: use that
    os.makedirs(FOUND_DIR, exist_ok=True)
    saved = os.path.join(FOUND_DIR, f"{info['imdb']}-{info['season'] or 0}-{info['episode'] or 0}-{lang}-"
                                    f"{int(media.get('duration') or 0)}.json")
    try:
        with open(saved, encoding="utf-8") as f:
            best = json.load(f)
        return found_track(saved, best, lang, another)
    except (OSError, ValueError, KeyError, IndexError):
        pass
    stage(2, name)
    found = subtitle_candidates(info, lang)
    if not found:
        raise RuntimeError(f"no {SUB_LANGS[lang]} subtitles found for {name}")
    with ThreadPoolExecutor(4) as ex:
        files = list(ex.map(lambda x: usable_file(x[1], media.get("duration") or 0), found))
    seen, good = set(), []
    for cues in files:          # the same file is often on both sites, or there twice
        sig = cues and hashlib.md5(repr([(round(a), t) for a, _, t in cues]).encode()).hexdigest()
        if cues and sig not in seen:
            seen.add(sig)
            good.append(cues)
    if not good:
        raise RuntimeError(f"the {SUB_LANGS[lang]} subtitles found for {name} cover only part of the video")
    stage(3, "Listening to the video...")
    heard = listen(media, local, lambda f: prep.update(
        progress=0.6 * f, detail="Understanding what's said..." if f >= 1 else "Listening to the video..."),
        lambda: prep.get("skip"), words=True)
    said, ranked = heard["said"], []
    for n, cues in enumerate(good):
        if prep.get("skip"):
            raise RuntimeError("skipped")
        prep.update(progress=0.75 + 0.25 * n / len(good), detail=f"Comparing subtitle file {n + 1} of {len(good)}")
        try:
            out, rep = sync_apply(cues, sync_match(heard["speech"], cues), media.get("duration") or 0)
        except Exception as e:
            log(f"subtitles: file {n + 1} of {len(good)} not usable: {str(e)[:100]}")
            continue
        ranked.append(dict(rate_file(out, rep, said, lang), cues=out, warn=bool(rep["differ"])))
        log(f"subtitles: file {n + 1} of {len(good)}: " + ", ".join(
            f"{k} {v:.2f}" for k, v in ranked[-1].items() if isinstance(v, float)))
    # In the spoken language the words must be the ones that are said
    if said and said["lang"] == lang:
        ranked = [x for x in ranked if x["fit"] >= 0.3]
    if not ranked:
        raise RuntimeError(f"found {len(good)} {SUB_LANGS[lang]} subtitle file{'s' * (len(good) > 1)} for {name}, "
                           "but none matched this video's speech")
    most = max(x["full"] for x in ranked) or 1
    if not (said and said["lang"] == lang):      # words not compared: lean towards the fuller text
        for x in ranked:
            x["fit"] += 0.15 * x["full"] / most
    ranked.sort(key=lambda x: (x["warn"], -x["fit"]))   # made for another cut: only if there's nothing else
    keep = []
    for x in ranked:       # "try another" must give something else, not a copy with a comma moved
        if len(keep) < 5 and not any(alike(x["cues"], k["cues"]) for k in keep):
            keep.append(x)
    best = {"pick": 0, "files": [{"text": cues_to_srt(x["cues"]), "fit": round(x["fit"], 3), "warn": x["warn"]}
                                 for x in keep]}
    return found_track(saved, best, lang, False)


def alike(a, b):
    """Are two synced files the same subtitles, give or take a few words and a blink?"""
    from collections import Counter
    x, y = (Counter(w for _, _, t in c for w in say_words(t)) for c in (a, b))
    if sum((x & y).values()) < 0.97 * max(sum(x.values()), sum(y.values()), 1):
        return False
    at = [c[0] for c in b]
    gaps = []
    for t, _, _ in a:
        i = bisect.bisect_left(at, t)
        gaps.append(min(abs(t - z) for z in at[max(0, i - 1):i + 1]))
    return sorted(gaps)[len(gaps) // 2] < 0.3


def found_track(saved, best, lang, another):
    """The track to show from the ranked files of a video. another: move on to the next one (and
    remember that, for next time)."""
    if another:
        best["pick"] = (best["pick"] + 1) % len(best["files"])
    f = best["files"][best["pick"]]
    with open(saved, "w", encoding="utf-8") as out:
        json.dump(best, out, ensure_ascii=False)
    return {"label": f"{SUB_LANGS[lang]} · found & synced", "text": f["text"], "lang": lang, "synced": True,
            "found": lang, "nth": best["pick"] + 1, "of": len(best["files"]), "warn": f["warn"]}


AD_RE = re.compile(r"opensubtitles|osdb\.link|yifysubtitles|yts\.|addic7ed|subscene|podnapisi|www\.|https?://|"
                   r"advertise your product|become vip|\b(subtitles?|sous-titres?|subs|sync(ed|hroni[sz]ed)?|"
                   r"synchro|corrected|corrections?|ripped|encoded|transcript)( (and|&|et) \w+)? *(by|par|:)", re.I)


def tidy_cues(cues):
    """A downloaded file without what isn't dialogue: adverts and credits of whoever made the
    file, sound descriptions ("[door slams]") and speaker names ("JOHN: ")."""
    out = []
    for a, b, text in cues:
        if AD_RE.search(TAG_RE.sub("", text)):
            continue
        text = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", text)
        lines = []
        for line in text.split("\n"):
            line = re.sub(r"^(\W*)[A-Z][A-Z0-9 .'#-]+:(?=\s|$)", r"\1", line)
            line = re.sub(r"\s+", " ", line).strip()
            if re.search(r"\w|♪|\?|!", TAG_RE.sub("", line)):
                lines.append(line)
        if lines:
            out.append((a, b, "\n".join(lines)))
    return out


def usable_file(get, duration):
    """Download one subtitle file: its lines, or None when it's broken or not the whole dialogue."""
    try:
        cues = sorted(tidy_cues(parse_cues(get() or "")))
    except Exception as e:
        log(f"subtitles: a file couldn't be read: {str(e)[:80]}")
        return None
    if len(cues) < max(10, duration / 60) or (duration and cues[-1][1] - cues[0][0] < duration * 0.4):
        return None     # only the signs, the songs or the foreign lines, or half a film
    return cues


def rate_file(cues, rep, said, lang):
    """How good a synced file is: {fit: 0-1 (see word_fit, time_fit), full: how many words it has}."""
    full = float(sum(len(say_words(t)) for _, _, t in cues))
    if said and said["lang"] == lang:
        fit, share = word_fit(cues, said)
        return {"fit": fit, "spoken": share, "full": full}
    if said:
        return {"fit": time_fit(cues, said), "full": full}
    return {"fit": rep["agree"] / max(1, rep["usable"]), "full": full}


def cues_to_srt(cues):
    out, n = [], 0
    for a, b, text in cues:
        if b <= 0:
            continue
        n += 1
        out.append(f"{n}\n{srt_time(a)} --> {srt_time(b)}\n{text}\n")
    return "\n".join(out)


def get_session(media, start=0.0):
    """Find or start the session for this video. Plain copies always start at 0 (they finish in
    seconds). Re-encoded ones (subtitles) start where you're watching, so there's no wait."""
    transcode = needs_transcode(media)
    with SESS_LOCK:
        for s in SESSIONS.values():
            if session_key(s.media) != session_key(media) or s.closed or s.error:
                continue
            if media["is_live"] and s.done:
                continue   # its recording stopped: replaying it would show old footage
            # a re-encode must already cover `start`, or be close to reaching it
            if transcode and not (s.base <= start + 0.5 and start - max(s.cached_until(), s.base) < 45):
                continue
            s.used = time.time()
            return s
        s = Session(media)
        if transcode and start > 3:
            s.base = max(0.0, start - 1.0)
        SESSIONS[s.id] = s
        in_use = {d.session.id for d in DEVICES.values() if d.session}
        old = sorted((x for x in SESSIONS.values() if x.id not in in_use and x is not s),
                     key=lambda x: x.used)
        # Re-encodes (subtitles) eat the processor: stop unused ones right away. Plain copies
        # are cheap: keep the most recent one around for quick re-casts.
        spare = [x for x in old if not x.vbitrate][-1:]
        for x in old:
            if x not in spare:
                x.close()
                SESSIONS.pop(x.id, None)
        return s


def release_session(s, keep=None):
    """Stop a re-encode nobody is watching any more (it would slow the next one down)."""
    if not s or s is keep or not s.vbitrate:
        return
    with SESS_LOCK:
        if any(d.session is s for d in DEVICES.values()):
            return
        s.close()
        SESSIONS.pop(s.id, None)


# ============================================================================ devices

DEVICES = {}
DEV_LOCK = threading.Lock()


class Device:
    kind = "tv"

    def __init__(self, dev_id, default_name, ip):
        self.id = dev_id
        self.default_name = default_name
        self.ip = ip
        self.last_seen = time.time()
        self.lock = threading.RLock()
        self.session = None
        self.media = None
        self.offset = 0.0
        self.mode = None
        self.busy = None
        self.notice = None
        self.sync = None          # subtitle auto-sync job: {state, progress, msg}
        self.find = None          # finding subtitles while a video plays: {key, lang, state, progress, msg}
        self.prep = None          # getting subtitles ready before a cast: {lang, step, progress, ...}
        self.alert = None         # something to tell whoever is watching the app: {id, msg, kind}

    @property
    def name(self):
        return CONFIG["names"].get(self.id) or self.default_name

    @property
    def online(self):
        return time.time() - self.last_seen < 40

    def host(self):
        return local_ip_for(self.ip)

    def info(self):
        return {"id": self.id, "name": self.name, "kind": self.kind, "online": self.online,
                "status": self.availability(), "warning": self.warning(),
                "playing": bool(self.media), "title": self.media and self.media["title"]}

    def availability(self):
        return "online" if self.online else "offline"

    def warning(self):
        return None

    def set_playing(self, media, session, mode, offset=0.0):
        prev = self.session
        self.media, self.session, self.mode, self.offset = media, session, mode, offset
        release_session(prev, keep=session)

    def clear(self):
        prev = self.session
        self.media = self.session = self.mode = None
        self.offset = 0.0
        release_session(prev)

    def tell(self, msg, kind="err"):
        self.alert = {"id": uuid.uuid4().hex[:8], "msg": msg, "kind": kind, "at": time.time()}

    def news(self):
        """What there is to tell right now (alerts are only worth showing for half a minute)."""
        a = self.alert
        return a if a and time.time() - a["at"] < 30 else None

    def prep_view(self):
        p = self.prep
        return p and {k: p.get(k) for k in ("lang", "step", "progress", "detail", "found", "title", "thumb")}

    def player(self):
        if not self.media:
            return {"busy": self.busy, "prep": self.prep_view()} if self.busy else None
        m = self.media
        st = {"title": m["title"], "thumb": m["thumb"], "site": m["site"], "quality": m["quality"],
              "duration": m["duration"], "live": m["is_live"], "busy": self.busy, "mode": self.mode,
              "cached": min(1.0, self.session.cached_until() / m["duration"])
              if self.session and m["duration"] else (1.0 if self.mode == "youtube" else 0),
              # subtitles can be switched when the video goes through the laptop
              "subtitles": [s.get("label") or s.get("lang") or f"Track {i + 1}" for i, s in enumerate(m.get("subtitles") or [])],
              "sub": m.get("sub", -1) if (self.session and self.session.sub_file) or self.mode == "channel" else -1,
              "subs_ok": self.mode in ("file", "hls", "channel") and not m["is_live"],
              "live_subs": self.mode == "channel",   # subtitle changes apply instantly (no restart)
              "sub_style": dict(SUB_STYLE, **(m.get("sub_style") or {})),
              "sync": {k: v for k, v in dict(self.sync).items() if k not in ("key", "sub")}
              if self.sync and self.sync.get("key") == m["key"] else None,
              "prep": self.prep_view()}
        subs = m.get("subtitles") or []
        # one button per language: the index of its track, or -1 (not looked for yet)
        st["finds"] = [{"lang": k, "name": v, "index": next((i for i, x in enumerate(subs) if x.get("found") == k), -1)}
                       for k, v in SUB_LANGS.items()] if st["subs_ok"] else []
        cur = subs[m["sub"]] if sub_on(m) else {}
        st["pick"] = {"lang": cur["found"], "nth": cur["nth"], "of": cur["of"]} if cur.get("found") else None
        st["find"] = {k: v for k, v in dict(self.find).items() if k in ("lang", "state", "progress", "msg")} \
            if self.find and self.find["key"] == m["key"] else None
        if self.session and self.session.sub_error:
            st["notice"] = self.session.sub_error
        try:
            st.update(self.status())
        except Exception as e:
            st.update({"state": "unknown", "position": 0, "error": str(e)[:120]})
        return st

    def local_copy(self):
        """A finished plain copy of the video on this laptop, if any: far quicker to listen to."""
        s = self.session
        return s.ts if (s and not s.closed and s.done and not s.vbitrate and len(s.parts) == 1
                        and not s.base and os.path.exists(s.ts)) else None

    def put_track(self, track, style):
        """Show a track, in place of the one with the same name if there is one."""
        subs = [x for x in self.media["subtitles"] if x.get("label") != track["label"]]
        if len(subs) != len(self.media["subtitles"]):
            cur = self.media["subtitles"][self.media["sub"]] if sub_on(self.media) else None
            self.media = dict(self.media, subtitles=subs, sub=subs.index(cur) if cur in subs else -1)
        self.switch_subtitles(-1, extra=track, style=style)

    def start_find(self, lang, another=False):
        """Find subtitles in a language for what's playing, line them up and show them."""
        if lang not in SUB_LANGS:
            raise RuntimeError("Unknown language.")
        m, old = self.media, self.find
        if old and old["state"] == "running" and old["key"] == m["key"]:
            if old["lang"] == lang:
                return
            old["skip"] = True
        job = self.find = {"key": m["key"], "lang": lang, "state": "running", "progress": 0.0, "step": 0,
                           "detail": "", "msg": f"Looking for {SUB_LANGS[lang]} subtitles..."}
        threading.Thread(target=self._find, args=(job, m, lang, another, self.local_copy()), daemon=True).start()

    def _find(self, job, m, lang, another, local):
        class Progress(dict):      # find_subtitles' steps, as one progress bar and one line of text
            def update(self, **kw):
                dict.update(self, **kw)
                job["progress"] = round({1: 0.02, 2: 0.06, 3: 0.12 + 0.86 * self.get("progress", 0)}
                                        .get(self.get("step"), 0), 3)
                if self.get("step") == 3 and self.get("detail"):
                    job["msg"] = self["detail"]

            def get(self, k, d=None):
                return job.get("skip") if k == "skip" else dict.get(self, k, d)
        try:
            track = find_subtitles(m, lang, Progress(), local, another)
            with self.lock:
                if job.get("skip") or self.find is not job or not self.media or self.media["key"] != m["key"]:
                    return
                if self.sync and self.sync.get("state") == "running":
                    self.sync["stale"] = True
                    self.sync = None
                self.put_track(track, dict(SUB_STYLE, **dict(self.media.get("sub_style") or {}, delay=0.0)))
            job.update(state="done", progress=1.0, warn=track["warn"], msg=(
                f"{SUB_LANGS[lang]} subtitles are on, lined up with the speech."
                + (" They look made for a different cut, so some scenes may be off." if track["warn"] else "")))
        except Exception as e:
            log(f"finding subtitles failed: {e}")
            text = str(e)[:200]
            job.update(state="error", msg=f"{text[:1].upper() + text[1:]}.")

    def start_sync(self, auto=False):
        """Line the current subtitle track up with the movie's speech (in the background).
        auto: started by Projecter itself (a subtitle file was just added), not by a click."""
        m = self.media
        if not sub_on(m):
            raise RuntimeError("Turn on a subtitle track (or add your .srt) first, then auto-sync it.")
        sub = m["subtitles"][m["sub"]]
        old = self.sync
        if old and old.get("state") == "running" and old.get("key") == m["key"]:
            if old.get("sub") == sub:
                return                    # already at it
            old["stale"] = True           # it's working on a track that isn't the one showing any more
        local = self.local_copy()
        job = self.sync = {"key": m["key"], "state": "running", "progress": 0.0, "auto": auto, "sub": sub,
                           "msg": "Listening to the movie to line the subtitles up..."}
        threading.Thread(target=self._sync, args=(job, m, sub, local), daemon=True).start()

    def _sync(self, job, m, sub, local):
        try:
            cues, rep = auto_sync(m, sub, local, progress=lambda f: job.update(progress=round(f, 3)))
            label = re.sub(r" · (found & )?synced$", "", sub.get("label") or sub.get("lang") or "Subtitles")[:50] + " · synced"
            job["msg"] = "Putting the synced subtitles on the TV..."
            with self.lock:
                if job.get("stale") or self.sync is not job:
                    return
                if not self.media or self.media["key"] != m["key"]:
                    raise RuntimeError("the video changed meanwhile")
                now = self.media["subtitles"][self.media["sub"]] if sub_on(self.media) else None
                if now != sub:
                    raise RuntimeError("the subtitles were switched meanwhile")
                style = dict(SUB_STYLE, **(self.media.get("sub_style") or {}))
                if job["auto"] and not float(style["delay"]) and not rep["differ"] and max(
                        abs(a[0] - b[0]) for a, b in zip(cues, sorted(raw_cues(sub)))) < 0.12:
                    sub["synced"] = True       # right already: leave what's on the TV alone
                else:
                    style["delay"] = 0.0   # the timing is in the new track itself now
                    self.put_track({"label": label, "text": cues_to_srt(cues), "lang": sub.get("lang"),
                                    "synced": True}, style)
            # compared with what was on screen (which included the timing slider)
            sh = rep["shift"] - float(dict(SUB_STYLE, **(m.get("sub_style") or {}))["delay"])
            msg = ("They were already in sync." if abs(sh) < 0.05 else
                   f"Subtitles moved {abs(sh):.2f}s {'later' if sh > 0 else 'earlier'}.")
            if abs(rep["stretch"] - 1) > 0.0005:
                msg += " Also stretched to the movie's frame rate."
            if rep["differ"]:
                msg += (" Careful: part of the movie didn't fit (these subtitles look made for a "
                        "different cut), so some scenes may still be off.")
            elif rep["agree"] > 1:
                msg += f" Confirmed at {rep['agree']} separate points in the movie."
            job.update(state="done", progress=1.0, msg=msg, report=rep, warn=bool(rep["differ"]))
        except Exception as e:
            log(f"subtitle sync failed: {e}")
            text = str(e)[:160]
            job.update(state="error", msg=f"Auto-sync didn't work: {text[:1].lower() + text[1:]}."
                       + (" The subtitles are showing with their own timing." if job.get("auto") else ""))

    def switch_subtitles(self, index, extra=None, style=None):
        """Turn subtitles off (-1), pick a track, add one (extra = {label, text}), or restyle."""
        m = dict(self.media)
        if style:
            m["sub_style"] = style
        subs = list(m.get("subtitles") or [])
        if extra:
            subs.append(new_track(extra))
            index = len(subs) - 1
        if index >= len(subs):
            raise RuntimeError("That subtitle track is gone.")
        m["subtitles"], m["sub"] = subs, index
        s = self.session
        if (self.mode == "file" and s and s.sub_file and index >= 0
                and not any(d.session is s for d in DEVICES.values() if d is not self)):
            # Subtitles already drawn in: change them in the stream itself, no reload on the TV
            try:
                if s.restyle(m):
                    self.set_playing(m, s, self.mode, self.offset)
                    return
            except Exception as e:
                log(f"subtitle change without reload failed ({str(e)[:80]}), restarting instead")
        try:
            pos = float(self.status().get("position") or 0)
        except Exception:
            pos = 0.0
        self.busy = "Adding subtitles..." if index >= 0 else "Removing subtitles..."
        try:
            self.cast(m, start=pos if pos > 3 else 0)
        finally:
            # (the next video's subtitles may be getting ready meanwhile: that's still going on)
            self.busy = "Getting subtitles ready..." if self.prep else None


# ---------------------------------------------------------------------------- DLNA (Sanyo etc.)

class DlnaDevice(Device):
    kind = "dlna"

    def __init__(self, dev_id, name, ip, location, avt, rc):
        super().__init__(dev_id, name, ip)
        self.location, self.avt_url, self.rc_url = location, avt, rc
        self.paused_at = None     # pause emulation for live streams
        self.vol_cache = (0, None, None)
        self.cast_time = 0
        self.seek_target = self.seek_pos = self.seek_thread = None
        self.seek_since = 0

    def soap(self, url, service, action, args, timeout=5):
        service = f"urn:schemas-upnp-org:service:{service}:1"
        body = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in args.items())
        env = ('<?xml version="1.0" encoding="utf-8"?>'
               '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
               's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
               f'<u:{action} xmlns:u="{service}">{body}</u:{action}></s:Body></s:Envelope>').encode()
        req = urllib.request.Request(url, data=env, method="POST", headers={
            "Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{service}#{action}"'})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = r.read().decode("utf-8", "replace")
            if DEBUG and (action not in ("GetTransportInfo", "GetPositionInfo", "GetVolume", "GetMute")
                          or time.time() - t0 > 1):
                log(f"[soap] {action} {time.time() - t0:.2f}s")
            return out
        except urllib.error.HTTPError as e:
            code = tag(e.read().decode("utf-8", "replace"), "errorCode")
            raise RuntimeError(f"The TV refused {action} (error {code})")
        except (socket.timeout, TimeoutError, urllib.error.URLError, ConnectionError) as e:
            if DEBUG:
                log(f"[soap] {action} FAILED after {time.time() - t0:.2f}s: {e!r}")
            # These TVs pick a new port whenever their media player restarts: find it and retry.
            if not getattr(self, "_relocating", False) and not isinstance(e, (socket.timeout, TimeoutError)):
                self._relocating = True
                try:
                    if self.relocate():
                        url = self.avt_url if "AVTransport" in service else self.rc_url
                        return self.soap(url, service.split(":")[-2], action, args, timeout)
                finally:
                    self._relocating = False
            raise RuntimeError(f"{self.name} isn't responding. Is it on?")

    def relocate(self):
        for ip, h in ssdp_search(2.5):
            loc = h.get("location")
            if ip == self.ip and loc and loc != self.location:
                try:
                    desc = describe_renderer(loc)
                except Exception:
                    continue
                if desc:
                    self.location, self.avt_url, self.rc_url = loc, desc["avt"], desc["rc"]
                    log(f"{self.name} moved to {loc}")
                    return True
        return False

    def avt(self, action, timeout=15, **args):
        # Actions get a long timeout: the TV can take several seconds to confirm a Play
        # after a pause, even though it starts playing right away.
        return self.soap(self.avt_url, "AVTransport", action, {"InstanceID": 0, **args}, timeout)

    def rc(self, action, **args):
        return self.soap(self.rc_url, "RenderingControl", action, {"InstanceID": 0, "Channel": "Master", **args})

    def cast(self, media, start=0.0):
        s = get_session(media, start)
        s.start()
        s.wait_segments(1)
        host = self.host()
        nonce = uuid.uuid4().hex[:6]
        if media["is_live"]:
            k = s.seg_index(start) if start else max(0, len(s.segs) - 2)
            url = f"http://{host}:{PORT}/dlna/{s.id}/live-{nonce}.ts?from={k}"
            res = f'<res protocolInfo="http-get:*:video/mpeg:{LIVE_FLAGS}">{escape(url)}</res>'
            mode, offset = "live", s.segs[k][0]
        else:
            vs = s.virtual_size()
            url = f"http://{host}:{PORT}/dlna/{s.id}/file-{nonce}.ts"
            # a re-encoded session may start partway in (s.base): the TV's file is the rest
            res = (f'<res protocolInfo="http-get:*:video/mpeg:{FILE_FLAGS}" size="{vs}" '
                   f'duration="{hms(media["duration"] - s.base)}.000">{escape(url)}</res>')
            mode, offset = "file", s.base
        didl = ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" '
                'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
                '<item id="0" parentID="-1" restricted="1">'
                f'<dc:title>{escape(media["title"])}</dc:title>'
                f'<upnp:class>object.item.videoItem</upnp:class>{res}</item></DIDL-Lite>')
        try:
            self.avt("Stop", timeout=3)
        except Exception:
            pass
        self.avt("SetAVTransportURI", CurrentURI=url, CurrentURIMetaData=didl)
        self.avt("Play", Speed=1)
        self.set_playing(media, s, mode, offset)
        self.paused_at = None
        self.seek_target = self.seek_pos = None
        self.cast_time = time.time()
        if start - s.base > 2 and mode == "file":
            self.wait_state("PLAYING", 12)
            self.seek(start)

    def wait_state(self, want, timeout):
        end = time.time() + timeout
        while time.time() < end:
            if tag(self.avt("GetTransportInfo", timeout=3), "CurrentTransportState") == want:
                return True
            time.sleep(0.4)
        return False

    def seek(self, t):
        m = self.media
        if self.mode != "file":
            raise RuntimeError("You can't skip around in a live stream.")
        s = self.session
        t = max(0.0, min(t, m["duration"] - 3))
        if t < s.base or (s.vbitrate and t - s.cached_until() > 45):
            # Before (or far past) what this re-encode covers: start a new one from there.
            return self.cast(m, start=t)
        # The TV turns a time into a byte position with simple maths (size x t / duration).
        # Ask for the time that lands exactly on the start of the segment we want.
        i = s.seg_index(t)
        target = s.segs[i][2] / s.vsize * (m["duration"] - s.base)
        # The TV only answers a Seek once it has re-buffered (~5s), although the picture
        # moves sooner. Do it in the background; if more skips arrive, the newest one wins.
        self.seek_target, self.seek_pos, self.seek_since = hms(round(target)), s.segs[i][0], time.time()
        if not self.seek_thread:
            self.seek_thread = threading.Thread(target=self._seek_worker, daemon=True)
            self.seek_thread.start()

    def _seek_worker(self):
        while True:
            with self.lock:
                target, self.seek_target = self.seek_target, None
                if target is None:
                    self.seek_thread = None
                    return
            try:
                self.avt("Seek", timeout=15, Unit="REL_TIME", Target=target)
            except RuntimeError as e:
                log(f"seek failed: {e}")
            with self.lock:
                if self.seek_target is None:
                    self.seek_pos = None

    def pause(self):
        if self.mode == "live":
            # The TV can't pause a live stream: stop it, and resume at the live edge later.
            rel = hms_to_s(tag(self.avt("GetPositionInfo", timeout=3), "RelTime"))
            self.avt("Stop")
            self.paused_at = self.offset + rel
        else:
            self.avt("Pause")

    def play(self):
        if self.paused_at is not None:
            self.cast(self.media)   # start=0: a live stream starts at its newest moment
        else:
            self.avt("Play", Speed=1)

    def toggle(self):
        if self.paused_at is not None:
            return self.play()
        state = tag(self.avt("GetTransportInfo", timeout=3), "CurrentTransportState")
        self.pause() if state == "PLAYING" else self.play()

    def stop(self):
        try:
            self.avt("Stop")
        finally:
            self.clear()
            self.paused_at = None

    def volume(self, action, value=None):
        if not self.rc_url:
            raise RuntimeError("This TV doesn't allow volume control over the network.")
        if action == "mute":
            muted = tag(self.rc("GetMute"), "CurrentMute") == "1"
            self.rc("SetMute", DesiredMute=0 if muted else 1)
        else:
            cur = int(tag(self.rc("GetVolume"), "CurrentVolume") or 0)
            new = value if action == "set_volume" else cur + (3 if action == "vol_up" else -3)
            self.rc("SetVolume", DesiredVolume=max(0, min(100, int(new))))
        self.vol_cache = (0, None, None)

    def read_volume(self):
        t, vol, muted = self.vol_cache
        if time.time() - t > 4 and self.rc_url:
            try:
                vol = int(tag(self.rc("GetVolume"), "CurrentVolume") or 0)
                muted = tag(self.rc("GetMute"), "CurrentMute") == "1"
            except Exception:
                pass
            self.vol_cache = (time.time(), vol, muted)
        return vol, muted

    def status(self):
        if self.seek_thread and self.seek_pos is not None:
            # The TV handles one request at a time; don't queue status checks behind a Seek.
            _, vol, muted = self.vol_cache
            return {"position": self.seek_pos, "state": "loading", "volume": vol, "muted": muted,
                    "remote": True, "can_seek": True}
        state = tag(self.avt("GetTransportInfo", timeout=3), "CurrentTransportState")
        pos_xml = self.avt("GetPositionInfo", timeout=3)
        rel = hms_to_s(tag(pos_xml, "RelTime"))
        uri = tag(pos_xml, "TrackURI")
        pos = self.offset + rel   # offset: where the TV's file starts in the video
        vol, muted = self.read_volume()
        out = {"position": pos, "volume": vol, "muted": muted,
               "remote": self.mode == "file", "can_seek": self.mode == "file"}
        if self.seek_pos is not None:
            # mid-skip: report the destination until the TV has actually moved there
            if abs(pos - self.seek_pos) < 6 and state == "PLAYING" or time.time() - self.seek_since > 20:
                self.seek_pos = None
            else:
                out.update(position=self.seek_pos, state="loading")
                return out
        if self.paused_at is not None:
            out["state"] = "paused"
            out["position"] = self.paused_at
            return out
        recent = time.time() - self.cast_time < 15
        if self.session and uri and self.session.id not in uri and not recent:
            self.clear()  # something else is playing on the TV now
            return {"state": "stopped", "position": 0}
        out["state"] = {"PLAYING": "playing", "PAUSED_PLAYBACK": "paused", "TRANSITIONING": "loading"}.get(
            state, "loading" if recent else "stopped")
        d = self.media["duration"] if self.media else 0
        if self.mode == "file" and d and pos >= d - 1.0 and state == "PLAYING":
            # The announced size is a little bigger than the real file; end cleanly.
            try:
                self.avt("Stop", timeout=3)
            except Exception:
                pass
            out["state"] = "ended"
        if out["state"] in ("stopped", "ended") and not recent:
            self.clear()
        return out


def describe_renderer(location):
    root = ET.fromstring(http_get(location, timeout=4))
    ns = {"d": "urn:schemas-upnp-org:device-1-0"}
    dev = root.find(".//d:device", ns)
    if dev is None or "MediaRenderer" not in dev.findtext("d:deviceType", "", ns):
        return None
    base = root.findtext("d:URLBase", None, ns) or location
    out = {"name": dev.findtext("d:friendlyName", "TV", ns), "udn": dev.findtext("d:UDN", location, ns),
           "manufacturer": dev.findtext("d:manufacturer", "", ns), "avt": None, "rc": None}
    for svc in dev.iter("{urn:schemas-upnp-org:device-1-0}service"):
        stype = svc.findtext("d:serviceType", "", ns)
        ctrl = urllib.parse.urljoin(base, svc.findtext("d:controlURL", "", ns))
        if "AVTransport" in stype:
            out["avt"] = ctrl
        elif "RenderingControl" in stype:
            out["rc"] = ctrl
    return out if out["avt"] else None


# ---------------------------------------------------------------------------- Roku

ROKU_LIMITED = ("Your Roku is blocking network control. On the Roku: Settings > System > "
                "Advanced system settings > Control by mobile apps > Network access > Enabled.")
ROKU_NO_MA = ("Add the free 'Media Assistant' channel on your Roku (Home > Streaming Store > "
              "search 'Media Assistant'), then try again.")


class RokuDevice(Device):
    kind = "roku"

    def __init__(self, dev_id, name, ip):
        super().__init__(dev_id, name, ip)
        self.base = f"http://{ip}:8060"
        self.power = "PowerOn"
        self.ecp = "enabled"
        self.apps = set()
        self.app_names = {}
        self.info_time = 0
        self.cast_time = 0

    def ecp_call(self, path, method="POST", timeout=6):
        try:
            data = b"" if method == "POST" else None
            return http_get(self.base + path, data=data, method=method, timeout=timeout).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise RuntimeError(ROKU_LIMITED)
            raise RuntimeError(f"Roku said {e.code} to {path.split('?')[0]}")
        except (socket.timeout, TimeoutError, urllib.error.URLError):
            raise RuntimeError(f"{self.name} isn't responding. Is it on?")

    def refresh(self, force=False):
        if not force and time.time() - self.info_time < 20:
            return
        x = ET.fromstring(http_get(self.base + "/query/device-info", timeout=4))
        self.default_name = x.findtext("user-device-name") or x.findtext("friendly-device-name") or "Roku"
        self.power = x.findtext("power-mode") or "PowerOn"
        self.ecp = x.findtext("ecp-setting-mode") or "enabled"
        if self.ecp not in ("limited", "disabled"):
            try:
                apps = ET.fromstring(http_get(self.base + "/query/apps", timeout=4))
                self.apps = {a.get("id") for a in apps.iter("app")}
                self.app_names = {a.get("id"): (a.text or "").strip() for a in apps.iter("app")}
            except Exception:
                pass
        self.info_time = time.time()

    def availability(self):
        if not self.online:
            return "offline"
        return "online" if self.power == "PowerOn" else "standby"

    def warning(self):
        if self.ecp in ("limited", "disabled"):
            return ROKU_LIMITED
        if self.apps and MEDIA_ASSISTANT not in self.apps:
            return ROKU_NO_MA
        return None

    @property
    def youtube_app(self):
        return bool(CONFIG["youtube_app"].get(self.id))

    @property
    def has_channel(self):
        """Projecter's own channel is installed (see install_roku_channel.py)."""
        return self.app_names.get(ROKU_CHANNEL) == "Projecter"

    def info(self):
        d = super().info()
        d["youtube_app"] = self.youtube_app
        d["live_subs"] = self.mode == "channel"
        return d

    def key(self, k):
        self.ecp_call(f"/keypress/{k}")

    def wake(self):
        try:
            self.refresh(force=True)
        except Exception:
            pass
        if self.power != "PowerOn":
            self.key("PowerOn")
            time.sleep(4)
            self.power = "PowerOn"

    def cast(self, media, start=0.0):
        self.wake()
        if self.ecp in ("limited", "disabled"):
            raise RuntimeError(ROKU_LIMITED)
        if self.youtube_app and media["youtube_id"]:
            q = urllib.parse.urlencode({"contentId": media["youtube_id"], "mediaType": "movie"})
            self.ecp_call(f"/launch/{ROKU_YOUTUBE}?{q}")
            self.set_playing(media, None, "youtube", 0.0)
            self.cast_time = time.time()
            return
        if self.has_channel:
            return self.cast_channel(media, start)
        if self.apps and MEDIA_ASSISTANT not in self.apps:
            raise RuntimeError(ROKU_NO_MA)
        s = get_session(media, start)
        s.start()
        if media["is_live"]:
            s.wait_segments(3)
            k = max(0, len(s.segs) - 3)
        else:
            k = s.seg_index(max(start, s.base))
        s.wait_segments(k + 3)
        url = f"http://{self.host()}:{PORT}/hls/{s.id}/{uuid.uuid4().hex[:6]}.m3u8?from={k}"
        q = urllib.parse.urlencode({"t": "v", "u": url, "videoName": media["title"][:100],
                                    "videoFormat": "hls"})
        self.ecp_call(f"/launch/{MEDIA_ASSISTANT}?{q}")
        self.set_playing(media, s, "hls", s.segs[k][0])
        self.cast_time = time.time()

    def cast_channel(self, media, start):
        """Play in Projecter's channel. Subtitles aren't burned into the picture: the channel
        draws them, so changing them later is instant."""
        if sub_on(media):
            load_cues(media["subtitles"][media["sub"]])   # fail here (with a message), not on the TV
        s = get_session(dict(media, sub=-1), start)
        s.start()
        if media["is_live"]:
            s.wait_segments(3)
            k = max(0, len(s.segs) - 3)
        else:
            k = s.seg_index(max(start, s.base))
        s.wait_segments(k + 3)
        url = f"http://{self.host()}:{PORT}/hls/{s.id}/{uuid.uuid4().hex[:6]}.m3u8?from={k}"
        p = {"u": url, "t": media["title"][:100], "o": f"{s.segs[k][0]:.3f}",
             "c": f"http://{self.host()}:{PORT}/roku/{urllib.parse.quote(self.id)}"}
        p.update(self.style_params(media))
        self.set_playing(media, s, "channel", s.segs[k][0])
        self.ecp_call(f"/launch/{ROKU_CHANNEL}?{urllib.parse.urlencode(p)}")
        self.cast_time = time.time()
        # Fetch every subtitle track now, so turning one on later is instant
        threading.Thread(target=self.prefetch_cues, args=(list(media.get("subtitles") or []),),
                         daemon=True).start()

    @staticmethod
    def prefetch_cues(tracks):
        for sub in tracks:
            try:
                load_cues(sub)
            except Exception:
                pass

    @staticmethod
    def style_params(media):
        st = dict(SUB_STYLE, **(media.get("sub_style") or {}))
        return {k: f"{float(st[k]):g}" for k in ("size", "bg", "pos", "delay")}

    def cues(self):
        m = self.media
        if not m or not sub_on(m):
            return []
        return load_cues(m["subtitles"][m["sub"]])

    def switch_subtitles(self, index, extra=None, style=None):
        if self.mode != "channel":
            return super().switch_subtitles(index, extra, style)
        m = dict(self.media)
        if style:
            m["sub_style"] = style
        subs = list(m.get("subtitles") or [])
        if extra:
            subs.append(new_track(extra))
            index = len(subs) - 1
        if index >= len(subs):
            raise RuntimeError("That subtitle track is gone.")
        track_changed = index != m.get("sub") or bool(extra)
        m["subtitles"], m["sub"] = subs, index
        if index >= 0:
            load_cues(subs[index])
        self.media = m
        if style:
            q = dict(self.style_params(m), op="style")
            self.ecp_call(f"/input?{urllib.parse.urlencode(q)}")
        if track_changed:
            self.ecp_call("/input?op=cues")

    def player_xml(self):
        return ET.fromstring(self.ecp_call("/query/media-player", method="GET", timeout=3))

    def pause(self):
        if self.player_xml().get("state") == "play":
            self.key("Play")

    def live_here(self):
        return bool(self.media and self.media.get("is_live") and self.mode in ("hls", "channel"))

    def play(self):
        if self.player_xml().get("state") in ("pause", "stop"):
            if self.live_here():
                return self.cast(self.media)   # resume a live stream at its newest moment
            self.key("Play")

    def toggle(self):
        if self.live_here() and self.player_xml().get("state") in ("pause", "stop"):
            return self.cast(self.media)
        self.key("Play")

    def seek(self, t):
        if self.mode == "youtube":
            raise RuntimeError("In Roku's YouTube app, skip with the Roku remote (or turn off "
                               "'Use Roku YouTube app' to control it from here).")
        if self.media["is_live"]:
            raise RuntimeError("You can't skip around in a live stream.")
        self.cast(self.media, max(0.0, min(t, self.media["duration"] - 3)))

    def stop(self):
        try:
            self.key("Home")
        finally:
            self.clear()

    def volume(self, action, value=None):
        if action == "mute":
            self.key("VolumeMute")
        elif action in ("vol_up", "vol_down"):
            self.key("VolumeUp" if action == "vol_up" else "VolumeDown")
        else:
            raise RuntimeError("Use the + and - buttons for Roku volume.")

    def status(self):
        x = self.player_xml()
        state = x.get("state")
        plugin = x.find("plugin")
        pid = plugin.get("id") if plugin is not None else None
        pos = int(re.sub(r"\D", "", x.findtext("position") or "0") or 0) / 1000
        recent = time.time() - self.cast_time < 25   # Roku's YouTube app is slow to start
        ours = {"hls": MEDIA_ASSISTANT, "channel": ROKU_CHANNEL}.get(self.mode, ROKU_YOUTUBE)
        if self.mode == "youtube" and recent and state in ("close", "stop"):
            return {"position": 0, "state": "loading", "remote": True, "can_seek": False}
        if pid and pid != ours and not recent:
            self.clear()
            return {"state": "stopped", "position": 0}
        out = {"position": self.offset + pos, "volume": None, "muted": None, "remote": True,
               "can_seek": self.mode in ("hls", "channel") and not (self.media or {}).get("is_live")}
        out["state"] = {"play": "playing", "pause": "paused", "buffer": "loading",
                        "startup": "loading"}.get(state, "loading" if recent else "stopped")
        if out["state"] == "stopped" and not recent:
            self.clear()
        return out


# ---------------------------------------------------------------------------- discovery

def ssdp_search(timeout=3.0):
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
           'MAN: "ssdp:discover"\r\nMX: 2\r\nST: ssdp:all\r\n\r\n').encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.settimeout(0.4)
    try:
        for _ in range(2):
            s.sendto(msg, ("239.255.255.250", 1900))
        out, end = [], time.time() + timeout
        while time.time() < end:
            try:
                data, addr = s.recvfrom(4096)
            except socket.timeout:
                continue
            h = {}
            for line in data.decode("utf-8", "replace").split("\r\n")[1:]:
                k, _, v = line.partition(":")
                h[k.strip().lower()] = v.strip()
            out.append((addr[0], h))
        return out
    finally:
        s.close()


def scan():
    replies = ssdp_search()
    rokus, renderers = set(), {}
    for ip, h in replies:
        if "roku" in h.get("server", "").lower() or h.get("st") == "roku:ecp":
            rokus.add(ip)
        elif h.get("location"):
            renderers.setdefault(h["location"], ip)
    for ip in rokus:
        dev = next((d for d in DEVICES.values() if d.kind == "roku" and d.ip == ip), None)
        try:
            if not dev:
                x = ET.fromstring(http_get(f"http://{ip}:8060/query/device-info", timeout=4))
                dev_id = "roku-" + (x.findtext("serial-number") or x.findtext("device-id") or ip)
                dev = DEVICES.get(dev_id) or RokuDevice(dev_id, "Roku", ip)
                dev.ip, dev.base = ip, f"http://{ip}:8060"
                with DEV_LOCK:
                    DEVICES[dev_id] = dev
                log(f"found Roku at {ip}")
            dev.refresh()
            dev.last_seen = time.time()
        except Exception as e:
            log(f"Roku at {ip}: {e}")
    try:
        me = {local_ip_for("192.168.0.1")}
    except Exception:
        me = set()
    for loc, ip in renderers.items():
        if ip in me or ip in rokus:
            continue
        dev = next((d for d in DEVICES.values() if d.kind == "dlna" and d.location == loc), None)
        if dev:
            dev.last_seen = time.time()
            continue
        try:
            desc = describe_renderer(loc)
        except Exception:
            continue
        if not desc:
            continue
        dev_id = "dlna-" + desc["udn"].replace("uuid:", "")
        name = desc["name"]
        if "awox" in (name + desc["manufacturer"]).lower():
            name = "Sanyo TV"   # Sanyo's TVs use AwoX's renderer and a generic name
        name = re.sub(r"\s*\([0-9a-f:]{17}\)$", "", name, flags=re.I)
        dev = DEVICES.get(dev_id)
        if dev:
            dev.ip, dev.location, dev.avt_url, dev.rc_url = ip, loc, desc["avt"], desc["rc"]
        else:
            dev = DlnaDevice(dev_id, name, ip, loc, desc["avt"], desc["rc"])
            with DEV_LOCK:
                DEVICES[dev_id] = dev
            log(f"found {name} at {ip}")
        dev.last_seen = time.time()


def discovery_loop():
    while True:
        try:
            scan()
        except Exception as e:
            log("scan failed:", e)
        time.sleep(10)


def monitor_loop():
    """Keeps an eye on DLNA TVs even when no browser is open (to end videos cleanly)."""
    while True:
        time.sleep(2)
        for d in list(DEVICES.values()):
            if d.kind == "dlna" and d.media and d.mode == "file" and not d.busy:
                try:
                    with d.lock:
                        d.status()
                except Exception:
                    pass


# ============================================================================ API

def device_or_fail(dev_id):
    dev = DEVICES.get(dev_id or CONFIG.get("selected") or "")
    if not dev:
        online = [d for d in DEVICES.values() if d.online]
        if not online:
            raise RuntimeError("No TV found yet. Make sure your TVs are on and on the same Wi-Fi.")
        dev = online[0]
    return dev


def api_state(dev_id):
    devs = sorted(DEVICES.values(), key=lambda d: (not d.online, d.name.lower()))
    sel = DEVICES.get(dev_id or "") or DEVICES.get(CONFIG.get("selected") or "")
    if not sel or (not sel.online and any(d.online for d in devs)):
        sel = next((d for d in devs if d.online), sel)
    player = None
    if sel:
        # A cast or skip can hold the lock for a few seconds; don't freeze the UI meanwhile.
        if sel.lock.acquire(timeout=0.3):
            try:
                player = sel.player()
                sel.last_player = player
            finally:
                sel.lock.release()
        else:
            last = getattr(sel, "last_player", None) or {}
            player = (dict(last, busy=sel.busy) if (last and not sel.busy)
                      else {"busy": sel.busy or "Working...", "prep": sel.prep_view()})
    return {"devices": [d.info() for d in devs], "selected": sel and sel.id, "player": player,
            "alert": sel and sel.news(), "find_subs": find_subs_lang()}


def api_cast(data):
    dev = device_or_fail(data.get("device"))
    prep = dev.prep
    if prep:      # still getting subtitles ready for the last one: this one takes its place
        prep.update(skip=True, cancel=True)
        for _ in range(60):
            if not dev.prep:
                break
            time.sleep(0.1)
    if dev.busy:
        raise RuntimeError(f"{dev.name} is still loading the last video.")
    dev.busy = "Finding the video..."
    handed_over = False
    try:
        media = dict(resolve_request(data))   # a copy: resolved items are cached and shared
        media["page"] = data.get("url") or data.get("page") or ""
        # Subtitles the browser extension found on the page come first (they're what the page
        # was showing); then any the stream or site itself lists.
        found = [s for s in (data.get("subtitles") or []) if s.get("url") or s.get("text")][:20]
        media["subtitles"] = found + list(media.get("subtitles") or [])
        # the look you like carries over; a timing shift belonged to the last video's subtitles
        media["sub_style"] = dict(SUB_STYLE, **{k: float(v) for k, v in (data.get("sub_style") or {}).items()
                                                 if k in SUB_STYLE and k != "delay"})
        sub = data.get("sub")
        if sub is None:
            sub = next((i for i, s in enumerate(found) if s.get("active")), -1)
        media["sub"] = int(sub) if int(sub) < len(media["subtitles"]) else -1
        start = float(data.get("start") or 0)
        if media["is_live"] or start < 5 or (media["duration"] and start > media["duration"] - 10):
            start = 0
        lang = wants_found_subtitles(media)
        if lang:
            # Finding and syncing subtitles takes a minute or two: carry on in the background
            # (the apps show the steps) instead of keeping this request waiting.
            dev.prep = {"lang": SUB_LANGS[lang], "step": 0, "progress": 0.0, "detail": "",
                        "title": media["title"], "thumb": media["thumb"]}
            dev.busy = "Getting subtitles ready..."
            threading.Thread(target=prepare_and_cast, args=(dev, media, start, lang), daemon=True).start()
            handed_over = True
            return {"ok": True, "title": media["title"], "device": dev.name, "preparing": True}
        dev.busy = f"Starting on {dev.name}..."
        with dev.lock:
            dev.cast(media, start)
            sync_if_needed(dev)
        return {"ok": True, "title": media["title"], "device": dev.name}
    finally:
        if not handed_over:
            dev.busy = None


def sync_if_needed(dev):
    """Line up the track that's on with the speech, by itself, unless that's been done."""
    m = dev.media
    if (not m or not sub_on(m) or m["is_live"] or m.get("youtube_id") or dev.mode == "youtube"
            or (m.get("duration") or 0) < 300 or m["subtitles"][m["sub"]].get("synced")):
        return
    try:
        dev.start_sync(auto=True)
    except Exception as e:
        log(f"auto-sync not started: {e}")


def find_subs_lang():
    lang = CONFIG.get("find_subs")
    return lang if lang in SUB_LANGS else "off"


LANG_WORDS = {"en": ("english", "anglais", "eng"), "fr": ("french", "francais", "fra", "fre", "vf", "vostfr")}


def sub_language(sub):
    """'en' / 'fr' when a subtitle track says it's in that language (by its tag or its label)."""
    tag = title_key(sub.get("lang") or "").replace(" ", "-")
    words = title_key(sub.get("label") or "").split()
    for lang, names in LANG_WORDS.items():
        if tag == lang or tag.startswith(lang + "-") or tag in names or any(w == lang or w in names for w in words):
            return lang
    return None


def wants_found_subtitles(media):
    """The language to go and find subtitles in for this video, or None. Only for movies and
    episodes (long, not live, not YouTube), and only when the page didn't bring its own."""
    lang = find_subs_lang()
    if lang == "off" or media["is_live"] or media.get("youtube_id") or (media.get("duration") or 0) < 900:
        return None
    if sub_on(media):
        return None           # the page's own subtitles are on: those are what you chose
    for i, sub in enumerate(media.get("subtitles") or []):
        if sub_language(sub) == lang:
            media["sub"] = i   # the page has that language itself: made for this very video
            return None
    return lang


def prepare_and_cast(dev, media, start, lang):
    """Find subtitles for the video and line them up (showing how far along it is), then play.
    Whatever goes wrong with the subtitles, the video still plays."""
    prep = dev.prep
    try:
        got = {}

        def work():
            try:
                got["sub"] = find_subtitles(media, lang, prep)
            except Exception as e:
                got["error"] = e

        t = threading.Thread(target=work, daemon=True)
        t.start()
        while t.is_alive() and not prep.get("skip"):
            t.join(0.25)          # "skip" doesn't wait for it: it stops by itself at its next step
        sub = None if prep.get("skip") else got.get("sub")
        if "error" in got and not prep.get("skip"):
            log(f"subtitles: {got['error']}")
            text = str(got["error"])[:200]
            dev.tell(f"Playing without subtitles: {text[:1].lower() + text[1:]}.")
        if sub:
            media["subtitles"] = list(media.get("subtitles") or []) + [new_track(sub)]
            media["sub"] = len(media["subtitles"]) - 1
            if sub.get("warn"):
                dev.tell("Subtitles found, but they look made for a different cut of this video: "
                         "some scenes may be off.", "warn")
        if prep.get("cancel"):
            return
        prep.update(step=4, progress=1.0, detail="")
        dev.busy = f"Starting on {dev.name}..."
        with dev.lock:
            dev.cast(media, start)
            sync_if_needed(dev)
    except Exception as e:
        log(f"cast failed: {e}")
        dev.tell(str(e)[:300])
    finally:
        with dev.lock:      # (a subtitle change checks dev.prep under this lock: see switch_subtitles)
            dev.prep = None
            dev.busy = None


def api_settings(data):
    if "find_subs" in data:
        CONFIG["find_subs"] = data["find_subs"] if data["find_subs"] in SUB_LANGS else "off"
        save_config()
    return {"ok": True, "find_subs": find_subs_lang()}


def resolve_request(data):
    """Work out what to play from a web-page request or a browser-extension request.

    The extension sends the page URL plus the streams it saw the page's player load
    ("candidates", newest first, with the headers and cookies the player used).
    Sites yt-dlp knows (YouTube, Vimeo, Twitch, ...) go through yt-dlp, which picks the best
    quality; anything else uses the stream the page itself was playing.
    """
    page = data.get("url") or data.get("page") or ""
    candidates = data.get("candidates") or []
    if page and (not candidates or ytdlp_supports(page)):
        try:
            return resolve(page)
        except RuntimeError:
            if not candidates:
                raise
    errors, fallback = [], None
    for c in candidates[:30]:
        if fallback and not re.search(r"\.m3u8|mpegurl|/manifest", c["url"], re.I):
            continue   # already have the page's HLS stream: don't settle for an ad or preview file
        try:
            media = media_from_stream(c["url"], c.get("headers") or {}, page)
        except Exception as e:
            errors.append(str(e))
            continue
        media["title"] = (data.get("title") or media["title"])[:200]
        media["thumb"] = data.get("thumb") or media["thumb"]
        # Prefer an HLS master playlist: it lists every quality and the separate audio track
        # (a single-quality playlist the player picked may be video-only).
        if media.pop("_master", False) or not media["sources"][0]["protocol"] == "m3u8":
            return media
        fallback = fallback or media
    if fallback:
        return fallback
    if page:
        try:
            return resolve(page)
        except RuntimeError:
            pass
    raise RuntimeError("Couldn't play the video on this page. "
                       + ("It may be protected (DRM), which TVs can't be sent. " if candidates else "")
                       + (errors[0][:150] if errors else ""))


_SPECIFIC_IES = None


def ytdlp_supports(url):
    """True if yt-dlp has a dedicated extractor for this site (not just its generic one)."""
    global _SPECIFIC_IES
    if _SPECIFIC_IES is None:
        _SPECIFIC_IES = [ie for ie in yt_dlp.extractor.gen_extractor_classes()
                         if ie.ie_key() not in ("Generic",) and ie._WORKING]
    try:
        return any(ie.suitable(url) for ie in _SPECIFIC_IES)
    except Exception:
        return False


def hls_attrs(line):
    return {k: v.strip('"') for k, v in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.partition(":")[2])}


def looks_like_hls(url, headers):
    """Some sites serve their HLS playlists from URLs that don't say so (.txt, .jpg, no extension)."""
    if re.search(r"\.(mp4|webm|mkv|mov|ts)(\?|$)", url, re.I):
        return False
    try:
        req = urllib.request.Request(url, headers=dict(headers, Range="bytes=0-1023"))
        with urllib.request.urlopen(req, timeout=10) as r:
            return b"#EXTM3U" in r.read(1024).lstrip(b"\xef\xbb\xbf \r\n\t")[:16]
    except Exception:
        return False


def media_from_stream(url, headers, page):
    """Build a playable item from a raw stream URL (.m3u8 / .mpd / .mp4) seen in the browser."""
    host = urllib.parse.urlparse(page or url).netloc.replace("www.", "")
    base = {"key": url, "title": host, "thumb": None, "site": host, "youtube_id": None, "quality": ""}
    if ".mpd" not in url.lower() and (re.search(r"\.m3u8(\?|$)|/manifest|mpegurl", url, re.I)
                                      or looks_like_hls(url, headers)):
        txt = http_get(url, headers=headers, timeout=10).decode("utf-8", "replace")
        if "#EXTM3U" not in txt:
            raise RuntimeError("not an HLS playlist")
        video_url, audio_url, height, codecs, subs = url, None, None, "", []
        master_txt = txt
        if "#EXT-X-STREAM-INF" in txt:
            # A master playlist: pick the highest resolution ourselves (4K included; H.264 preferred
            # at equal resolution, since TVs play it without converting).
            lines = txt.splitlines()
            audio = {}
            for ln in lines:
                if ln.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in ln:
                    a = hls_attrs(ln)
                    if a.get("URI") and (a.get("GROUP-ID") not in audio or a.get("DEFAULT") == "YES"):
                        audio[a.get("GROUP-ID")] = urllib.parse.urljoin(url, a["URI"])
                elif ln.startswith("#EXT-X-MEDIA:") and "TYPE=SUBTITLES" in ln:
                    a = hls_attrs(ln)
                    if a.get("URI"):
                        subs.append({"label": a.get("NAME") or a.get("LANGUAGE") or "Subtitles",
                                     "lang": a.get("LANGUAGE", ""), "headers": headers,
                                     "url": urllib.parse.urljoin(url, a["URI"])})
            variants = []
            for i, ln in enumerate(lines):
                if ln.startswith("#EXT-X-STREAM-INF:"):
                    a = hls_attrs(ln)
                    uri = next((x for x in lines[i + 1:] if x and not x.startswith("#")), None)
                    if not uri:
                        continue
                    h = int(a["RESOLUTION"].split("x")[1]) if "x" in a.get("RESOLUTION", "") else 0
                    variants.append((h <= 1080, "hvc1" not in a.get("CODECS", "") and "hev1" not in a.get("CODECS", ""),
                                     int(a.get("BANDWIDTH", 0) or 0), h, a, urllib.parse.urljoin(url, uri)))
            if not variants:
                raise RuntimeError("empty HLS playlist")
            rank = lambda v: (v[3], v[1], v[2])   # resolution, H.264, bitrate
            best = max(variants, key=rank)
            _, _, _, height, a, video_url = best
            # lower qualities to fall back on if the server can't keep up (same codec family)
            lower = [video_url] + [v[5] for v in sorted(variants, key=rank, reverse=True)
                                   if v[1] == best[1] and rank(v) < rank(best) and v[5] != video_url]
            audio_url = audio.get(a.get("AUDIO"))
            codecs = a.get("CODECS", "")
            txt = http_get(video_url, headers=headers, timeout=10).decode("utf-8", "replace")
        dur = sum(float(m) for m in re.findall(r"#EXTINF:([\d.]+)", txt)) if "#EXT-X-ENDLIST" in txt else 0.0
        vcodec = "avc1" if "avc1" in codecs else ("hevc" if re.search(r"hvc1|hev1", codecs) else "")
        sources = [{"url": video_url, "headers": headers, "protocol": "m3u8", "vcodec": vcodec,
                    "acodec": "" if audio_url else ("mp4a" if "mp4a" in codecs else "")}]
        if "#EXT-X-STREAM-INF" in master_txt:
            sources[0]["variants"] = lower
        if audio_url:
            sources.append({"url": audio_url, "headers": headers, "protocol": "m3u8",
                            "vcodec": "none", "acodec": "mp4a" if "mp4a" in codecs else ""})
        return dict(base, duration=dur, is_live=not dur, sources=sources, subtitles=subs,
                    quality=f"{height}p" if height else "", _master=video_url != url)
    # .mp4 / .webm / .mpd: ask ffprobe what it is
    cmd = ["ffprobe", "-v", "error"]
    hdr = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    if hdr:
        cmd += ["-headers", hdr]
    cmd += ["-show_entries", "format=duration:stream=codec_type,codec_name,height", "-of", "json", url]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=25, creationflags=NO_WINDOW)
    if out.returncode:
        raise RuntimeError((out.stderr.strip().splitlines() or ["the stream couldn't be opened"])[-1])
    info = json.loads(out.stdout or "{}")
    streams = info.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    if not v:
        raise RuntimeError("no video in that stream")
    try:
        dur = float((info.get("format") or {}).get("duration") or 0)
    except ValueError:
        dur = 0.0
    proto = "m3u8" if ".mpd" in url.lower() else "https"   # ffmpeg reads DASH itself
    return dict(base, duration=dur, is_live=not dur,
                quality=f"{v.get('height')}p" if v.get("height") else "",
                sources=[{"url": url, "headers": headers, "protocol": proto,
                          "vcodec": v.get("codec_name", ""), "acodec": a.get("codec_name", "")}])


def api_control(data):
    dev = device_or_fail(data.get("device"))
    action, value = data.get("action"), data.get("value")
    if action in ("skip_subs", "cancel_cast"):   # "just play it" / "never mind": while it's getting them ready
        prep = dev.prep
        if prep:
            prep["skip"] = True
            if action == "cancel_cast":
                prep["cancel"] = True
        return {"ok": True}
    if not dev.lock.acquire(timeout=20):
        raise RuntimeError(f"{dev.name} is busy. Try again in a moment.")
    try:
        return control(dev, action, value)
    finally:
        dev.lock.release()


def control(dev, action, value):
    if action in ("vol_up", "vol_down", "mute", "set_volume"):
        dev.volume(action, value)
        return {"ok": True}
    if not dev.media:
        raise RuntimeError("Nothing is playing.")
    if action in ("subs", "subs_add", "subs_style", "subs_sync", "subs_find"):
        if dev.media["is_live"] or dev.mode == "youtube":
            raise RuntimeError("Subtitles work for videos (not live streams or Roku's YouTube app).")
        if action == "subs_sync":
            dev.start_sync()
        elif action == "subs_find":
            dev.start_find((value or {}).get("lang"), bool((value or {}).get("another")))
        elif action == "subs":
            if dev.find:
                dev.find["skip"] = True      # chose something else meanwhile
                if dev.find["state"] == "running":
                    dev.find = None
            dev.switch_subtitles(int(value))
            sync_if_needed(dev)
        elif action == "subs_add":
            if not parse_cues((value or {}).get("text") or ""):
                raise RuntimeError("That file doesn't look like subtitles (.srt or .vtt).")
            dev.switch_subtitles(-1, extra=value)
            try:
                dev.start_sync(auto=True)    # your own file: line it up with the speech right away
            except Exception as e:
                log(f"auto-sync not started: {e}")
        else:
            style = dict(SUB_STYLE, **{k: float(v) for k, v in (value or {}).items() if k in SUB_STYLE})
            if sub_on(dev.media) or dev.mode == "channel":
                dev.switch_subtitles(dev.media["sub"], style=style)
            else:   # remember it for when subtitles are turned on (a copy: sessions share dicts)
                dev.media = dict(dev.media, sub_style=style)
        return {"ok": True}
    actions = {"toggle": dev.toggle, "play": dev.play, "pause": dev.pause, "stop": dev.stop,
               "seek": lambda: dev.seek(float(value))}
    if action not in actions:
        raise RuntimeError(f"Unknown action {action}")
    actions[action]()
    return {"ok": True}


def api_device(data):
    dev = DEVICES.get(data.get("id") or "")
    if not dev:
        raise RuntimeError("Unknown TV")
    if data.get("select"):
        CONFIG["selected"] = dev.id
    if "name" in data:
        name = (data["name"] or "").strip()[:40]
        if name:
            CONFIG["names"][dev.id] = name
        else:
            CONFIG["names"].pop(dev.id, None)
    if "youtube_app" in data:
        CONFIG["youtube_app"][dev.id] = bool(data["youtube_app"])
    save_config()
    return {"ok": True}


# ============================================================================ HTTP server

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"   # TVs prefer plain, unchunked responses

    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def not_found(self):
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    # ---- routing
    def do_HEAD(self):
        self.route(head=True)

    def do_GET(self):
        self.route(head=False)

    def route(self, head):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        parts = u.path.strip("/").split("/")
        try:
            if u.path == "/":
                data = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if not head:
                    self.wfile.write(data)
            elif parts[0] == "roku" and len(parts) == 3 and parts[2] == "cues":
                dev = DEVICES.get(urllib.parse.unquote(parts[1]))
                self.send_json({"cues": dev.cues() if dev and dev.kind == "roku" else []})
            elif u.path == "/api/version":
                self.send_json({"version": VERSION})
            elif u.path == "/api/state":
                self.send_json(api_state(q.get("device", [""])[0]))
            elif u.path == "/api/threads" and DEBUG:
                import traceback
                names = {t.ident: t.name for t in threading.enumerate()}
                out = []
                for tid, fr in sys._current_frames().items():
                    stack = traceback.extract_stack(fr)[-6:]
                    out.append(f"--- {names.get(tid, tid)}\n" + "".join(
                        f"  {os.path.basename(f.filename)}:{f.lineno} {f.name}: {f.line}\n" for f in stack))
                data = "\n".join(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif u.path == "/api/search":
                self.send_json({"results": search(q.get("q", [""])[0])})
            elif parts[0] in ("src", "dlna", "hls") and len(parts) >= 3 and parts[1] in SESSIONS:
                s = SESSIONS[parts[1]]
                if DEBUG and parts[0] == "dlna":
                    log(f"[tv>] {self.command} {parts[2]} Range={self.headers.get('Range')}")
                if parts[0] == "src":
                    self.serve_source(s, int(parts[2]), head)
                elif parts[0] == "dlna":
                    if parts[2].startswith("live-"):
                        self.serve_live(s, int(q.get("from", ["0"])[0]), head)
                    else:
                        self.serve_file(s, head)
                elif parts[2] == "seg":
                    self.serve_segment(s, int(parts[3].split(".")[0]), head)
                else:
                    self.serve_playlist(s, int(q.get("from", ["0"])[0]), head)
            elif parts[0] == "hlsp" and len(parts) >= 3 and parts[1] in HLS_PROXY:
                self.serve_hls_proxy(parts[1], parts[2], q.get("u", [""])[0], head)
            else:
                self.not_found()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:
            if self.path.startswith("/api/"):
                self.send_json({"error": str(e)}, 500)
            else:
                log("serve error:", self.path, e)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path).path
        # Only this page and the Projecter browser extension may control the TVs; any other
        # website you visit could otherwise send commands to localhost.
        origin = self.headers.get("Origin")
        if origin and not (origin.startswith("chrome-extension://") or re.match(
                rf"^http://(localhost|127\.0\.0\.1|\[::1\]):{PORT}$", origin)):
            return self.send_json({"error": "Not allowed"}, 403)
        if u == "/api/quit":
            # Only a newer copy of Projecter on this laptop may ask (never a web page).
            if origin or self.client_address[0] not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                return self.send_json({"error": "Not allowed"}, 403)
            self.send_json({"ok": True})
            log("a newer Projecter is starting: quitting")
            threading.Thread(target=quit_now, daemon=True).start()
            return
        try:
            data = self.body()
            if u == "/api/cast":
                return self.send_json(api_cast(data))
            if u == "/api/control":
                return self.send_json(api_control(data))
            if u == "/api/device":
                return self.send_json(api_device(data))
            if u == "/api/settings":
                return self.send_json(api_settings(data))
            if u == "/api/scan":
                scan()
                return self.send_json({"ok": True})
            self.not_found()
        except Exception as e:
            log(f"{u} failed:", e)
            self.send_json({"error": str(e)}, 500)

    # ---- chunked fetch proxy (beats YouTube's throttling of long downloads)
    def serve_source(self, s, i, head):
        src = s.media["sources"][i]
        size = src["size"]
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        a = int(m.group(1)) if m else 0
        b = int(m.group(2)) if m and m.group(2) else size - 1
        b = min(b, size - 1)
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(b - a + 1))
        if m:
            self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
        self.end_headers()
        if head:
            return
        ex = ThreadPoolExecutor(2)
        futs, nxt = deque(), a
        try:
            def submit():
                nonlocal nxt
                if nxt <= b:
                    e = min(b, nxt + CHUNK - 1)
                    futs.append(ex.submit(fetch_range, src["url"], src["headers"], nxt, e))
                    nxt = e + 1
            submit()
            submit()
            while futs and not s.closed:
                data = futs.popleft().result()
                submit()
                self.wfile.write(data)
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

    # ---- HLS proxy for ffmpeg (see rewrite_playlist)
    def serve_hls_proxy(self, pid, name, url, head):
        # ffmpeg on this laptop only: it must not become an open proxy for the network
        if self.client_address[0] not in LOOPBACK or not re.match(r"https?://", url):
            return self.not_found()
        st, kind = HLS_PROXY[pid], name[:1]
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        n = q.get("n", [None])[0]
        rng = self.headers.get("Range")
        if rng and re.fullmatch(r"bytes=0-\s*", rng):
            rng = None    # ffmpeg asks for "the whole file" this way
        code, extra = 200, {}
        try:
            if kind == "s" and n is not None and not rng:
                data = hls_segment(pid, int(n), url)
            else:
                if kind == "p" and url == st["variants"][0] and st["level"]:
                    url = st["variants"][st["level"]]   # reading a lower quality (too slow)
                hdrs = dict(st["headers"], **({"Range": rng} if rng and kind != "p" else {}))
                with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=20) as r:
                    data, final, code = r.read(), r.geturl(), r.status
                    if r.headers.get("Content-Range"):
                        extra["Content-Range"] = r.headers["Content-Range"]
                if kind == "p":
                    text = data.decode("utf-8", "replace").lstrip("﻿")
                    if "#EXTM3U" in text:
                        if st.get("window") and "#EXT-X-STREAM-INF" not in text and "#EXT-X-ENDLIST" in text:
                            text, st["window_start"] = trim_playlist(text, *st["window"])   # see read_audio
                        data = rewrite_playlist(pid, final, text).encode()
                elif kind == "s" and not rng:
                    data = strip_disguise(data)
        except urllib.error.HTTPError as e:
            code, data = e.code, b""
        except Exception as e:
            log(f"hls proxy: {str(e)[:100]}")
            code, data = 502, b""
        self.send_response(code)
        self.send_header("Content-Type", {"p": "application/vnd.apple.mpegurl"}.get(kind, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if not head:
            self.wfile.write(data)

    # ---- DLNA
    def dlna_headers(self, flags):
        self.send_header("Content-Type", "video/mpeg")
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("contentFeatures.dlna.org", flags)

    def serve_file(self, s, head):
        vs = s.vsize or s.virtual_size()
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        a = int(m.group(1)) if m else 0
        b = min(int(m.group(2)) if m and m.group(2) else vs - 1, vs - 1)
        if a >= vs:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{vs}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(206 if m else 200)
        self.dlna_headers(FILE_FLAGS)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(b - a + 1))
        if m:
            self.send_header("Content-Range", f"bytes {a}-{b}/{vs}")
        self.end_headers()
        if head:
            return
        start = 0
        if a > 0:
            if a > s.written and not s.done and a > vs * 0.97:
                start = None    # the TV peeking at the very end of the file; don't make it wait
            else:
                try:
                    s.wait(lambda: s.written > a, timeout=120)
                except RuntimeError:
                    return
                # start on a keyframe (segment start) so the picture appears immediately
                start = s.segs[s.seg_for_byte(a)][2] if s.segs and a < s.written else a // 188 * 188
        if start is None:
            left = b - a + 1
            while left > 0:
                n = min(len(NULLS), left)
                self.wfile.write(NULLS[:n])
                left -= n
        else:
            s.pump(self.wfile, start, b - a + 1)

    def serve_live(self, s, k, head):
        self.send_response(200)
        self.dlna_headers(LIVE_FLAGS)
        self.end_headers()
        if not head:
            s.pump_live(self.wfile, min(k, len(s.segs) - 1) if s.segs else 0)

    # ---- Roku (HLS)
    def serve_playlist(self, s, k, head):
        segs = s.segs
        if not segs:
            return self.not_found()
        target = int(max(x[1] for x in segs)) + 1
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{target}"]
        if s.media["is_live"] and not s.done:
            # A real live playlist holding only the newest few segments: the Roku plays at the
            # live edge, and if it falls behind, the old segments are gone and it jumps forward.
            first, tot = len(segs), 0.0
            while first > 0 and (len(segs) - first < 4 or tot < 3 * target):
                first -= 1
                tot += segs[first][1]
            lines.append(f"#EXT-X-MEDIA-SEQUENCE:{first}")
        else:
            first = min(k, len(segs) - 1)
            lines += ["#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:" + ("VOD" if s.done else "EVENT"),
                      "#EXT-X-START:TIME-OFFSET=0,PRECISE=YES"]
        for i in range(first, len(segs)):
            lines += [f"#EXTINF:{segs[i][1]:.3f},", f"seg/{i}.ts"]
        if s.done:
            lines.append("#EXT-X-ENDLIST")
        data = ("\n".join(lines) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def serve_segment(self, s, i, head):
        if i >= len(s.segs):
            return self.not_found()
        _, _, off, ln = s.segs[i]
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Content-Length", str(ln))
        self.end_headers()
        if head:
            return
        self.wfile.write(s.read_at(off, ln))


class Server(ThreadingHTTPServer):
    """Listens on IPv6 and IPv4 at once. On Windows 'localhost' tries IPv6 first, and an
    IPv4-only server costs every browser request a 2-second fallback."""
    daemon_threads = True
    allow_reuse_address = False
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


# ============================================================================ UI

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Projecter</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=Space+Grotesk:wght@500;700&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#07080c; --panel:rgba(22,24,33,.62); --panel-solid:#151720; --line:rgba(255,255,255,.08);
  --line-2:rgba(255,255,255,.14); --text:#f2f3f7; --mute:#9095a6; --dim:#5d6273;
  --a1:#ff3d6e; --a2:#7a5cff; --a3:#22d3ee; --ok:#34d399; --warn:#fbbf24; --bad:#f87171;
  --grad:linear-gradient(120deg,var(--a1),var(--a2) 55%,var(--a3));
  --r:18px;
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;min-height:100%}
body{background:var(--bg);color:var(--text);font:15px/1.45 Inter,system-ui,Segoe UI,sans-serif;overflow-x:hidden}
button{font:inherit;color:inherit;cursor:pointer;border:0;background:none}
input{font:inherit;color:inherit}
::selection{background:rgba(122,92,255,.45)}

/* ambient backdrop */
.amb{position:fixed;inset:-20%;z-index:0;pointer-events:none;
  background:radial-gradient(40% 40% at 20% 15%,rgba(255,61,110,.22),transparent 70%),
             radial-gradient(45% 45% at 85% 10%,rgba(122,92,255,.22),transparent 70%),
             radial-gradient(50% 50% at 60% 95%,rgba(34,211,238,.14),transparent 70%);
  animation:drift 24s ease-in-out infinite alternate}
@keyframes drift{to{transform:translate3d(3%,2%,0) rotate(6deg)}}
.art{position:fixed;inset:-10%;z-index:0;pointer-events:none;background-size:cover;background-position:center;
  filter:blur(90px) saturate(1.7);opacity:0;transition:opacity 1.2s ease,background-image 1s}
.art.on{opacity:.42}
.grain{position:fixed;inset:0;z-index:1;pointer-events:none;opacity:.06;mix-blend-mode:overlay;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='160' height='160'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.9' numOctaves='3'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)'/%3E%3C/svg%3E")}

.wrap{position:relative;z-index:2;max-width:1180px;margin:0 auto;padding:22px 20px 80px}
.glass{background:var(--panel);border:1px solid var(--line);backdrop-filter:blur(22px) saturate(1.4);
  -webkit-backdrop-filter:blur(22px) saturate(1.4);border-radius:var(--r)}

/* header */
header{display:flex;align-items:center;gap:16px;flex-wrap:wrap;margin-bottom:26px}
.logo{display:flex;align-items:center;gap:10px;font:700 22px/1 "Space Grotesk",Inter,sans-serif;letter-spacing:-.5px;margin-right:auto}
.logo .mark{width:34px;height:34px;border-radius:10px;background:var(--grad);display:grid;place-items:center;
  box-shadow:0 8px 30px -6px rgba(255,61,110,.6)}
.logo .mark svg{width:18px;height:18px}
.logo span b{background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent}
.devs{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.dev{position:relative;display:flex;align-items:center;gap:10px;padding:8px 14px 8px 10px;border-radius:14px;
  background:var(--panel);border:1px solid var(--line);backdrop-filter:blur(18px);transition:.2s;min-width:0}
.dev:hover{border-color:var(--line-2);transform:translateY(-1px)}
.dev.sel{border-color:transparent;background:linear-gradient(var(--panel-solid),var(--panel-solid)) padding-box,var(--grad) border-box;
  border:1px solid transparent;box-shadow:0 10px 40px -12px rgba(122,92,255,.55)}
.dev.off{opacity:.45}
.dev .ic{width:30px;height:30px;border-radius:9px;display:grid;place-items:center;background:rgba(255,255,255,.06)}
.dev.roku .ic{background:rgba(122,92,255,.18);color:#b9a8ff}
.dev.dlna .ic{background:rgba(34,211,238,.14);color:#8eeafc}
.dev .ic svg{width:17px;height:17px}
.dev .nm{font-weight:600;font-size:14px;white-space:nowrap;max-width:170px;overflow:hidden;text-overflow:ellipsis}
.dev .st{font-size:11.5px;color:var(--mute);display:flex;align-items:center;gap:6px}
.dot{width:7px;height:7px;border-radius:50%;background:var(--dim)}
.dot.online{background:var(--ok);box-shadow:0 0 0 3px rgba(52,211,153,.18)}
.dot.standby{background:var(--warn)}
.eq{display:inline-flex;gap:2px;align-items:flex-end;height:10px}
.eq i{width:2px;background:var(--a3);border-radius:2px;animation:eq 1s ease-in-out infinite}
.eq i:nth-child(2){animation-delay:-.4s}.eq i:nth-child(3){animation-delay:-.7s}
@keyframes eq{0%,100%{height:3px}50%{height:10px}}
.dev .gear{margin-left:2px;width:24px;height:24px;border-radius:7px;display:grid;place-items:center;color:var(--mute);opacity:.0;transition:.15s}
.dev:hover .gear,.dev.sel .gear{opacity:1}
.dev .gear:hover{background:rgba(255,255,255,.08);color:var(--text)}
.iconbtn{width:38px;height:38px;border-radius:12px;display:grid;place-items:center;color:var(--mute);border:1px solid var(--line);background:var(--panel);backdrop-filter:blur(18px)}
.iconbtn:hover{color:var(--text);border-color:var(--line-2)}
.iconbtn svg{width:17px;height:17px}
.spin svg{animation:rot 1s linear infinite}
@keyframes rot{to{transform:rotate(360deg)}}

/* search */
.hero{margin:6px 0 26px}
.hero h1{font:700 clamp(28px,4.4vw,46px)/1.05 "Space Grotesk",Inter,sans-serif;letter-spacing:-1.5px;margin:0 0 6px}
.hero h1 em{font-style:normal;background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent}
.hero p{margin:0 0 18px;color:var(--mute)}
.bar{display:flex;align-items:center;gap:8px;padding:8px;border-radius:20px;transition:.2s}
.bar:focus-within{border-color:rgba(122,92,255,.6);box-shadow:0 0 0 4px rgba(122,92,255,.15),0 20px 60px -20px rgba(122,92,255,.5)}
.bar .si{width:22px;height:22px;margin-left:10px;color:var(--mute);flex:none}
.bar input{flex:1;min-width:0;background:none;border:0;outline:0;font-size:17px;padding:12px 6px}
.bar input::placeholder{color:var(--dim)}
.btn{display:inline-flex;align-items:center;gap:8px;padding:12px 18px;border-radius:14px;font-weight:600;white-space:nowrap;transition:.15s}
.btn svg{width:16px;height:16px}
.btn.ghost{color:var(--mute);border:1px solid var(--line)}
.btn.ghost:hover{color:var(--text);border-color:var(--line-2)}
.btn.go{background:var(--grad);color:#fff;box-shadow:0 10px 30px -10px rgba(255,61,110,.7)}
.btn.go:hover{filter:brightness(1.1);transform:translateY(-1px)}
.hint{display:flex;gap:14px;flex-wrap:wrap;margin-top:12px;font-size:12.5px;color:var(--dim)}
.hint b{color:var(--mute);font-weight:500}

/* warning */
.warn{display:flex;gap:12px;align-items:flex-start;padding:14px 16px;margin-bottom:18px;border-radius:14px;
  background:rgba(251,191,36,.08);border:1px solid rgba(251,191,36,.25);color:#fde68a;font-size:14px}
.warn svg{width:18px;height:18px;flex:none;margin-top:1px}

/* now playing */
.np{display:none;position:relative;overflow:hidden;padding:20px;margin-bottom:30px;border-radius:24px}
.np.show{display:grid;grid-template-columns:minmax(0,320px) 1fr;gap:24px;animation:rise .45s cubic-bezier(.2,.8,.2,1)}
@keyframes rise{from{opacity:0;transform:translateY(12px) scale(.985)}}
.np .cover{position:relative;border-radius:16px;overflow:hidden;aspect-ratio:16/9;background:#000;box-shadow:0 20px 60px -20px rgba(0,0,0,.8)}
.np .cover img{width:100%;height:100%;object-fit:cover;display:block}
.np .cover .live{position:absolute;left:10px;top:10px;background:var(--a1);color:#fff;font-size:11px;font-weight:800;letter-spacing:.8px;padding:3px 8px;border-radius:6px}
.np .cover .load{position:absolute;inset:0;display:none;place-items:center;background:rgba(0,0,0,.55);backdrop-filter:blur(3px)}
.np.loading .cover .load{display:grid}
.ring{width:44px;height:44px;border-radius:50%;border:3px solid rgba(255,255,255,.15);border-top-color:#fff;animation:rot .8s linear infinite}
.np .info{display:flex;flex-direction:column;min-width:0}
.np .kick{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--mute);text-transform:uppercase;letter-spacing:1.2px;font-weight:600}
.chip{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:99px;background:rgba(255,255,255,.07);font-size:12px;color:var(--text);text-transform:none;letter-spacing:0;font-weight:500}
.chip.ok{background:rgba(52,211,153,.12);color:#a7f3d0}
.np .ttl{font:700 clamp(19px,2.3vw,26px)/1.2 "Space Grotesk",Inter,sans-serif;letter-spacing:-.4px;margin:8px 0 4px;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.np .sub{color:var(--mute);font-size:13.5px;min-height:20px}
.np .sub .err{color:var(--bad)}
.seek{margin-top:auto;padding-top:16px}
.np.prepping .seek,.np.prepping .ctrls,.np.prepping .subbar,.np.prepping .ccp{display:none}
.prep{margin-top:18px;padding:16px 18px;border-radius:16px;background:rgba(255,255,255,.045);border:1px solid var(--line)}
.prep[hidden]{display:none}
.prep-h{display:flex;align-items:center;justify-content:space-between;gap:12px;font-size:15px;font-weight:700}
.prep-h button{flex:none;padding:7px 14px;border-radius:99px;font-size:12.5px;font-weight:600;background:rgba(255,255,255,.08);color:var(--text)}
.prep-h button:hover{background:rgba(255,255,255,.15)}
.steps{list-style:none;margin:14px 0 0;padding:0;display:grid;gap:9px}
.steps li{display:flex;align-items:center;gap:10px;font-size:13.5px;color:var(--dim);transition:color .2s}
.steps li i{flex:none;width:18px;height:18px;border-radius:50%;border:2px solid rgba(255,255,255,.16);display:grid;place-items:center;font-style:normal;font-size:11px;font-weight:800}
.steps li.done{color:var(--mute)}
.steps li.done i{border-color:transparent;background:rgba(126,226,168,.18);color:#7ee2a8}
.steps li.now{color:var(--text);font-weight:600}
.steps li.now i{border-color:rgba(255,255,255,.18);border-top-color:#fff;animation:spin .8s linear infinite}
.steps li small{font-size:12px;font-weight:500;color:var(--mute)}
.prepbar{height:5px;margin-top:16px;border-radius:5px;background:rgba(255,255,255,.08);overflow:hidden}
.prepbar i{display:block;height:100%;width:0;border-radius:5px;background:var(--grad);transition:width .5s ease}
.prep-f{display:flex;justify-content:space-between;margin-top:8px;font-size:12px;color:var(--mute);font-variant-numeric:tabular-nums}
.findsubs{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:16px;font-size:13.5px;color:var(--mute)}
.seg{display:inline-flex;padding:3px;border-radius:99px;background:rgba(255,255,255,.06);border:1px solid var(--line)}
.seg button{padding:6px 14px;border-radius:99px;font-size:13px;font-weight:600;color:var(--mute);transition:.15s}
.seg button:hover{color:var(--text)}
.seg button.sel{background:var(--grad);color:#fff}
.findsubs small{font-size:12px;color:var(--dim)}
.track{position:relative;height:22px;cursor:pointer;touch-action:none}
.track .rail,.track .buf,.track .fill{position:absolute;left:0;top:9px;height:5px;border-radius:9px}
.track .rail{right:0;background:rgba(255,255,255,.1)}
.track .buf{background:rgba(255,255,255,.18);transition:width .5s}
.track .fill{background:var(--grad)}
.track .knob{position:absolute;top:4px;width:15px;height:15px;margin-left:-7.5px;border-radius:50%;background:#fff;
  box-shadow:0 0 0 4px rgba(255,255,255,.12),0 4px 14px rgba(0,0,0,.5);transform:scale(.0);transition:transform .15s}
.track:hover .knob,.track.drag .knob{transform:scale(1)}
.track:hover .rail,.track:hover .buf,.track:hover .fill{top:8px;height:7px}
.track .tip{position:absolute;bottom:24px;transform:translateX(-50%);background:#000;padding:3px 7px;border-radius:6px;font-size:12px;
  font-variant-numeric:tabular-nums;opacity:0;pointer-events:none;transition:opacity .15s;white-space:nowrap}
.track:hover .tip{opacity:1}
.track.locked{cursor:default}
.times{display:flex;justify-content:space-between;font-size:12.5px;color:var(--mute);font-variant-numeric:tabular-nums;margin-top:2px}
.ctrls{display:flex;align-items:center;gap:8px;margin-top:12px;flex-wrap:wrap}
.cb{width:44px;height:44px;border-radius:14px;display:grid;place-items:center;color:var(--text);background:rgba(255,255,255,.06);transition:.15s;position:relative}
.cb:hover{background:rgba(255,255,255,.12)}
.cb:active{transform:scale(.93)}
.cb svg{width:20px;height:20px}
.cb small{position:absolute;font-size:9px;font-weight:800;bottom:7px}
.cb.big{width:60px;height:60px;border-radius:50%;background:#fff;color:#0b0c10;box-shadow:0 12px 40px -10px rgba(255,255,255,.45)}
.cb.big:hover{background:#fff;transform:scale(1.05)}
.cb.big svg{width:24px;height:24px}
.cb[disabled]{opacity:.3;pointer-events:none}
.sp{flex:1}
.vol{display:flex;align-items:center;gap:4px;padding:4px;border-radius:14px;background:rgba(255,255,255,.04)}
.vol .cb{width:36px;height:36px;background:none}
.vol .cb:hover{background:rgba(255,255,255,.08)}
.vol .lvl{min-width:28px;text-align:center;font-size:13px;color:var(--mute);font-variant-numeric:tabular-nums}
.nudge{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);font:700 30px "Space Grotesk";opacity:0;pointer-events:none;
  text-shadow:0 4px 20px rgba(0,0,0,.6)}
.nudge.pop{animation:pop .7s ease}
@keyframes pop{0%{opacity:0;transform:translate(-50%,-50%) scale(.7)}25%{opacity:1;transform:translate(-50%,-50%) scale(1.05)}100%{opacity:0;transform:translate(-50%,-50%) scale(1)}}

/* subtitles */
.subbar{display:flex;align-items:center;gap:10px;width:100%;margin-top:14px;padding:11px 14px;border-radius:14px;
  background:rgba(255,255,255,.06);text-align:left;font-weight:600;font-size:14px;transition:background .15s}
.subbar:hover{background:rgba(255,255,255,.11)}
.subbar[disabled]{opacity:.45;cursor:default}
.ccb{flex:none;padding:2px 7px;border-radius:6px;border:1.5px solid currentColor;font-size:11px;font-weight:800;letter-spacing:.4px}
.subbar.on .ccb{border-color:transparent;background:var(--grad);color:#fff}
#subtxt{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#chev{color:var(--mute)}
.ccp{grid-column:1/-1;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:22px;padding-top:18px;border-top:1px solid var(--line)}
.ccp[hidden]{display:none}
.cch{font-size:12px;font-weight:700;letter-spacing:1.2px;text-transform:uppercase;color:var(--mute);margin-bottom:10px}
.tracks{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}
.trk{max-width:100%;padding:7px 14px;border-radius:99px;font-size:13px;font-weight:600;background:rgba(255,255,255,.07);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.trk:hover{background:rgba(255,255,255,.13)}
.trk.sel{background:var(--grad);color:#fff}
.trk.get{background:none;box-shadow:inset 0 0 0 1.5px rgba(122,92,255,.65);color:#c9bcff}
.trk.get:hover{background:rgba(122,92,255,.16)}
.trk.now{opacity:.75;animation:trkpulse 1.4s ease-in-out infinite}
@keyframes trkpulse{50%{opacity:.4}}
.find{display:flex;align-items:center;flex-wrap:wrap;gap:6px 12px;margin:-4px 0 12px;font-size:12.5px;line-height:1.4;color:var(--mute)}
.find[hidden],.find button[hidden]{display:none}
.find.err{color:#fca5a5}
.find button{padding:5px 12px;border-radius:99px;font-size:12px;font-weight:600;background:rgba(255,255,255,.08);color:var(--text)}
.find button:hover{background:rgba(255,255,255,.15)}
#findbar{margin:-4px 0 14px}
.drop{display:block;padding:18px;border-radius:14px;border:1.5px dashed rgba(255,255,255,.2);text-align:center;font-size:13.5px;color:var(--mute);cursor:pointer;transition:.15s}
.drop:hover,.drop.over{border-color:var(--a2);background:rgba(122,92,255,.1);color:var(--text)}
.drop u{color:#b9a8ff;text-decoration:none;font-weight:600}
.prev{position:relative;aspect-ratio:16/9;border-radius:12px;overflow:hidden;
  background:linear-gradient(180deg,#5b7fa8 0%,#9fb7c9 45%,#58723f 46%,#3c5230 100%)}
.prev-img{position:absolute;inset:0;background:center/cover;filter:brightness(.8)}
.prev-cap{position:absolute;left:50%;transform:translateX(-50%);max-width:92%;padding:.05em .35em;border-radius:3px;
  font-family:Arial,sans-serif;color:#fff;text-align:center;line-height:1.2;white-space:nowrap}
.sl{display:grid;grid-template-columns:92px 1fr 54px;align-items:center;gap:10px;margin-top:10px;font-size:13px;color:var(--mute)}
.sl input{width:100%;height:4px;margin:8px 0;-webkit-appearance:none;appearance:none;border-radius:4px;outline:none;cursor:pointer;
  background:linear-gradient(90deg,#7a5cff var(--p,50%),rgba(255,255,255,.14) var(--p,50%))}
.sl input::-webkit-slider-thumb{-webkit-appearance:none;width:15px;height:15px;border-radius:50%;background:#fff;box-shadow:0 0 0 4px rgba(122,92,255,.3);transition:box-shadow .15s}
.sl input:hover::-webkit-slider-thumb,.sl input:focus-visible::-webkit-slider-thumb{box-shadow:0 0 0 6px rgba(122,92,255,.45)}
.sl input::-moz-range-thumb{width:15px;height:15px;border:0;border-radius:50%;background:#fff;box-shadow:0 0 0 4px rgba(122,92,255,.3)}
.sl b{text-align:right;color:var(--text);font-weight:600;font-variant-numeric:tabular-nums}
.cch2{margin-top:22px}
.timing{padding:14px;border-radius:14px;background:rgba(255,255,255,.04);border:1px solid var(--line)}
.sync{display:flex;align-items:center;gap:12px;font-size:12.5px;line-height:1.35;color:var(--mute)}
.sync button{flex:none;display:flex;align-items:center;gap:7px;padding:9px 16px;border-radius:99px;font-size:13px;font-weight:700;background:var(--grad);color:#fff;transition:.15s}
.sync button svg{width:15px;height:15px}
.sync button:hover:not(:disabled){filter:brightness(1.1);transform:translateY(-1px)}
.sync button:disabled{opacity:.55;cursor:default}
.sync.run button svg{animation:spin 1.1s linear infinite}
#syncmsg{min-width:0}
.sync.ok #syncmsg{color:#7ee2a8}
.sync.warn #syncmsg{color:#ffd27a}
.sync.err #syncmsg{color:#ff8f8f}
.syncbar{height:3px;margin-top:10px;border-radius:3px;background:rgba(255,255,255,.08);overflow:hidden}
.syncbar[hidden]{display:none}
.syncbar i{display:block;height:100%;width:0;background:var(--grad);transition:width .4s}
.tnudge{display:flex;align-items:center;gap:6px;margin-top:14px}
.tnudge button{flex:1;padding:7px 0;border-radius:9px;font-size:12.5px;font-weight:600;font-variant-numeric:tabular-nums;background:rgba(255,255,255,.07);color:var(--text);transition:.12s}
.tnudge button:hover{background:rgba(255,255,255,.14)}
.tnudge button:active{transform:scale(.96)}
.tnudge b{flex:1.2;text-align:center;font-size:15px;font-variant-numeric:tabular-nums}
.tnudge b small{display:block;font-size:10.5px;font-weight:500;color:var(--mute)}
.sl.slt{grid-template-columns:auto 1fr auto;margin-top:8px;font-size:11.5px}
@keyframes spin{to{transform:rotate(360deg)}}
.ccfoot{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:12px;font-size:12px;color:var(--dim)}
.ccfoot button{color:#b9a8ff;font-weight:600;font-size:13px}
.dropall{position:fixed;inset:0;z-index:60;display:none;place-items:center;background:rgba(7,8,12,.75);backdrop-filter:blur(6px);
  font:700 26px "Space Grotesk",Inter,sans-serif;color:#fff;pointer-events:none}
.dropall.show{display:grid}
.dropall span{padding:30px 44px;border-radius:24px;border:2px dashed var(--a2);background:rgba(122,92,255,.12)}
@media (max-width:760px){.ccp{grid-template-columns:minmax(0,1fr)}}

/* results */
.sec{display:flex;align-items:center;justify-content:space-between;margin:0 2px 14px}
.sec h2{margin:0;font:600 15px Inter;color:var(--mute);letter-spacing:.2px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:18px}
.card{cursor:pointer;border-radius:16px;transition:transform .25s cubic-bezier(.2,.8,.2,1);animation:fade .4s both}
@keyframes fade{from{opacity:0;transform:translateY(8px)}}
.card .th{position:relative;border-radius:14px;overflow:hidden;aspect-ratio:16/9;background:#111}
.card img{width:100%;height:100%;object-fit:cover;display:block;transition:transform .5s cubic-bezier(.2,.8,.2,1),filter .3s}
.card:hover img{transform:scale(1.06);filter:brightness(.55)}
.card .dur{position:absolute;right:8px;bottom:8px;background:rgba(0,0,0,.75);font-size:12px;font-weight:600;padding:2px 6px;border-radius:6px}
.card .dur.lv{background:var(--a1)}
.card .ov{position:absolute;inset:0;display:grid;place-items:center;opacity:0;transition:.25s}
.card:hover .ov{opacity:1}
.card .ov span{display:flex;align-items:center;gap:8px;padding:10px 16px;border-radius:99px;background:rgba(255,255,255,.95);color:#0b0c10;font-weight:700;font-size:13px;transform:translateY(8px);transition:.25s}
.card:hover .ov span{transform:none}
.card .ov svg{width:14px;height:14px}
.card.sending .ov{opacity:1;background:rgba(0,0,0,.45)}
.card .t{margin:10px 2px 2px;font-weight:600;font-size:14.5px;line-height:1.35;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.card .s{margin:0 2px;font-size:12.5px;color:var(--mute)}
.empty{padding:50px 20px;text-align:center;color:var(--dim)}
.empty svg{width:46px;height:46px;opacity:.5;margin-bottom:10px}
.skel{border-radius:14px;aspect-ratio:16/9;background:linear-gradient(100deg,rgba(255,255,255,.04) 30%,rgba(255,255,255,.09) 50%,rgba(255,255,255,.04) 70%);background-size:300% 100%;animation:sh 1.2s infinite}
@keyframes sh{to{background-position:-150% 0}}

/* toast & popover */
.toasts{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:50;display:flex;flex-direction:column;gap:8px;align-items:center;width:min(560px,calc(100% - 32px))}
.toast{padding:12px 16px;border-radius:14px;background:rgba(20,22,30,.92);border:1px solid var(--line-2);backdrop-filter:blur(20px);
  box-shadow:0 20px 50px -10px rgba(0,0,0,.7);font-size:14px;animation:tin .35s cubic-bezier(.2,.8,.2,1);display:flex;gap:10px;align-items:flex-start}
.toast.err{border-color:rgba(248,113,113,.4)}
.toast.err::before{content:"";flex:none;width:8px;height:8px;margin-top:6px;border-radius:50%;background:var(--bad)}
.toast.ok::before{content:"";flex:none;width:8px;height:8px;margin-top:6px;border-radius:50%;background:var(--ok)}
@keyframes tin{from{opacity:0;transform:translateY(10px) scale(.97)}}
.pop{position:fixed;z-index:40;width:290px;padding:16px;border-radius:16px;background:rgba(20,22,30,.96);border:1px solid var(--line-2);
  box-shadow:0 30px 70px -10px rgba(0,0,0,.8);display:none;backdrop-filter:blur(20px)}
.pop.show{display:block;animation:tin .2s}
.pop label{display:block;font-size:12px;color:var(--mute);margin:0 0 6px}
.pop input[type=text]{width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--line-2);background:rgba(255,255,255,.04);outline:0}
.pop input[type=text]:focus{border-color:var(--a2)}
.tog{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-top:14px;font-size:13.5px}
.tog small{display:block;color:var(--mute);font-size:12px;margin-top:2px}
.sw{position:relative;width:40px;height:24px;flex:none;border-radius:99px;background:rgba(255,255,255,.14);transition:.2s}
.sw::after{content:"";position:absolute;left:3px;top:3px;width:18px;height:18px;border-radius:50%;background:#fff;transition:.2s}
.sw.on{background:var(--a2)}.sw.on::after{left:19px}
.pop .row{display:flex;gap:8px;margin-top:14px}
.pop .row .btn{flex:1;justify-content:center;padding:9px}
kbd{font:600 11px Inter;padding:2px 6px;border-radius:5px;background:rgba(255,255,255,.08);border:1px solid var(--line);color:var(--mute)}

.np .info,.np .cover{min-width:0}
@media (max-width:760px){
  .wrap{padding:16px 16px 60px}
  .np.show{grid-template-columns:minmax(0,1fr);padding:14px;gap:16px}
  .hero p{font-size:14px}
  .btn.ghost .lbl,#golbl{display:none}
  .btn.go{padding:12px 14px}
  .hint{display:none}
  .devs{width:100%}
  .dev{flex:1 1 140px}
  .dev .nm{max-width:100%}
  .ctrls{gap:6px}
  .ctrls .sp{flex-basis:100%;height:0}
  .vol{margin-left:auto}
}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style></head><body>
<div class="amb"></div><div class="art" id="art"></div><div class="grain"></div>
<div class="wrap">
  <header>
    <div class="logo"><div class="mark"><svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M7 4v16l13-8z" fill="#fff"/></svg></div><span>pro<b>jecter</b></span></div>
    <div class="devs" id="devs"></div>
    <button class="iconbtn" id="scan" title="Look for TVs again"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg></button>
  </header>

  <div id="warn"></div>

  <section class="np glass" id="np">
    <div class="cover"><img id="npimg" alt=""><span class="live" id="nplive" hidden>LIVE</span><div class="load"><div class="ring"></div></div><div class="nudge" id="nudge"></div></div>
    <div class="info">
      <div class="kick"><span id="npon">Now playing</span><span class="chip" id="npchip"></span><span class="chip ok" id="npremote" hidden>TV remote works</span></div>
      <div class="ttl" id="npttl"></div>
      <div class="sub" id="npsub"></div>
      <div class="prep" id="prep" hidden>
        <div class="prep-h"><span id="preph"></span><button id="prepskip" title="Don't wait for subtitles: start the video now">Skip, just play</button></div>
        <ol class="steps" id="prepsteps"></ol>
        <div class="prepbar"><i id="prepfill"></i></div>
        <div class="prep-f"><span id="prepd"></span><span id="preppct"></span></div>
      </div>
      <div class="seek">
        <div class="track" id="track"><div class="rail"></div><div class="buf" id="buf"></div><div class="fill" id="fill"></div><div class="knob" id="knob"></div><div class="tip" id="tip"></div></div>
        <div class="times"><span id="tpos">0:00</span><span id="tdur">0:00</span></div>
      </div>
      <div class="ctrls">
        <button class="cb" id="back" title="Back 10s (J or ←)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg><small>10</small></button>
        <button class="cb big" id="pp" title="Play / pause (Space)"></button>
        <button class="cb" id="fwd" title="Forward 10s (L or →)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/></svg><small>10</small></button>
        <button class="cb" id="stop" title="Stop"><svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2.5"/></svg></button>
        <div class="sp"></div>
        <div class="vol">
          <button class="cb" id="vdown" title="Volume down (↓)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M5 12h14"/></svg></button>
          <button class="cb" id="mute" title="Mute (M)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5 6 9H3v6h3l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7"/><path d="M18.5 5.5a9 9 0 0 1 0 13"/></svg></button>
          <span class="lvl" id="lvl"></span>
          <button class="cb" id="vup" title="Volume up (↑)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg></button>
        </div>
      </div>
      <button class="subbar" id="subbar" title="Subtitles: pick a track, add your own .srt, change the look"><span class="ccb">CC</span><span id="subtxt">Subtitles</span><span id="chev">▾</span></button>
    </div>
    <div class="ccp" id="ccp" hidden>
      <div>
        <div class="cch">Track</div>
        <div class="tracks" id="tracks"></div>
        <div class="find" id="find" hidden><span id="findmsg"></span><button id="again" title="Wording or timing not right? Use the next best subtitle file">Not right? Try another</button></div>
        <div class="syncbar" id="findbar" hidden><i id="findfill"></i></div>
        <label class="drop" id="drop"><input type="file" id="subfile" accept=".srt,.vtt,.ass,.ssa,.txt" hidden><span id="droptxt">Drop an .srt file here (or anywhere on this page) or <u>choose one</u></span></label>
        <div class="cch cch2">Timing</div>
        <div class="timing">
          <div class="sync" id="sync"><button id="syncbtn" title="Listens to the movie and lines the subtitles up with what's being said"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.6-6.4"/><path d="M21 4v5h-5"/></svg><span id="synctxt">Auto-sync</span></button><span id="syncmsg"></span></div>
          <div class="syncbar" id="syncbar" hidden><i id="syncfill"></i></div>
          <div class="tnudge" id="tnudge" title="Move the subtitles earlier or later by hand">
            <button data-n="-0.5">−0.5s</button><button data-n="-0.1">−0.1s</button>
            <b><span data-v="delay"></span><small id="delayhint"></small></b>
            <button data-n="0.1">+0.1s</button><button data-n="0.5">+0.5s</button>
          </div>
          <div class="sl slt"><span>Earlier</span><input type="range" data-k="delay" min="-15" max="15" step="0.1"><span>Later</span></div>
        </div>
      </div>
      <div>
        <div class="cch">Look</div>
        <div class="prev" id="prev"><div class="prev-img" id="previmg"></div><span class="prev-cap" id="prevcap">This is how your subtitles will look</span></div>
        <div class="sl"><span>Size</span><input type="range" data-k="size" min="12" max="40" step="1"><b data-v="size"></b></div>
        <div class="sl"><span>Background</span><input type="range" data-k="bg" min="0" max="100" step="5"><b data-v="bg"></b></div>
        <div class="sl"><span>Position</span><input type="range" data-k="pos" min="0" max="100" step="1"><b data-v="pos"></b></div>
        <div class="ccfoot"><button id="subreset">Reset look</button><span id="cchint"></span></div>
      </div>
    </div>
  </section>
  <div class="dropall" id="dropall"><span>Drop your subtitle file</span></div>

  <section class="hero">
    <h1 id="h1">Put it on the <em>big screen.</em></h1>
    <p id="h1sub">Paste a link from YouTube or almost any video site, or search YouTube.</p>
    <form class="bar glass" id="f" autocomplete="off">
      <svg class="si" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
      <input id="q" placeholder="Search YouTube or paste a link…">
      <button type="button" class="btn ghost" id="paste" title="Paste a link from the clipboard"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="8" y="3" width="8" height="4" rx="1"/><path d="M16 5h2a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h2"/></svg><span class="lbl">Paste</span></button>
      <button class="btn go" id="gobtn"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M7 4v16l13-8z"/></svg><span id="golbl">Play</span></button>
    </form>
    <div class="findsubs"><span>Find subtitles for movies &amp; shows</span>
      <span class="seg" id="findsubs"><button data-v="off">Off</button><button data-v="en">English</button><button data-v="fr">Français</button></span>
      <small id="findhint"></small></div>
    <div class="hint"><span><kbd>/</kbd> <b>search</b></span><span><kbd>Space</kbd> <b>play/pause</b></span><span><kbd>←</kbd><kbd>→</kbd> <b>skip 10s</b></span><span><kbd>↑</kbd><kbd>↓</kbd> <b>volume</b></span><span><kbd>M</kbd> <b>mute</b></span></div>
  </section>

  <div class="sec" id="sec" hidden><h2 id="sech"></h2></div>
  <div class="grid" id="grid"></div>
</div>
<div class="pop" id="pop"></div>
<div class="toasts" id="toasts"></div>

<script>
const $ = s => document.querySelector(s);
const ICON = {
  play:'<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>',
  pause:'<svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="5" width="4" height="14" rx="1.2"/><rect x="14" y="5" width="4" height="14" rx="1.2"/></svg>',
  tv:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="20" height="13" rx="2.5"/><path d="M8 21h8"/></svg>',
  roku:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="20" height="13" rx="2.5"/><path d="M8 21h8"/><path d="m10 9 4 2.5-4 2.5z" fill="currentColor"/></svg>',
  gear:'<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="5" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="19" cy="12" r="1.3"/></svg>',
  warn:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 3 2 20h20z"/><path d="M12 10v4M12 17h.01"/></svg>',
  cast:'<svg viewBox="0 0 24 24" fill="currentColor"><path d="M7 4v16l13-8z"/></svg>',
};
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt = s => { s = Math.max(0, Math.floor(s || 0)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = String(s % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${x}` : `${m}:${x}`; };
const views = n => n >= 1e9 ? (n/1e9).toFixed(1)+'B' : n >= 1e6 ? (n/1e6).toFixed(1)+'M' : n >= 1e3 ? Math.round(n/1e3)+'K' : n || '';
const isUrl = s => /^https?:\/\//i.test(s) || /^[\w-]+(\.[\w-]+)+\/\S*/.test(s);

async function api(path, body) {
  const opt = body === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)};
  const r = await fetch(path, opt); const j = await r.json();
  if (j.error) throw new Error(j.error); return j;
}
function toast(msg, kind = '', ms = 4200) {
  const t = document.createElement('div'); t.className = 'toast ' + kind; t.textContent = msg;
  $('#toasts').appendChild(t); setTimeout(() => { t.style.transition = '.3s'; t.style.opacity = 0; setTimeout(() => t.remove(), 300); }, ms);
}

// ---------------------------------------------------------------- state
let S = {devices:[], selected:null, player:null};
let lastAlert;

// ---------------------------------------------------------------- finding subtitles
const PREP_STEPS = l => ['Finding the video', 'Recognising what it is', `Looking for ${l} subtitles`, 'Lining them up with the speech', 'Starting on the TV'];
const PREP_AT = [0, .04, .1, .16, .96, 1];     // how far along the bar each step starts
function renderPrep(pr) {
  const step = pr.step || 0, labels = PREP_STEPS(pr.lang || '');
  $('#preph').textContent = `Getting ${pr.lang || ''} subtitles ready`;
  const sig = step + '|' + (pr.found || '') + '|' + pr.lang;
  const ol = $('#prepsteps');
  if (ol.dataset.sig !== sig) {
    ol.dataset.sig = sig;
    ol.innerHTML = labels.map((l, i) => `<li class="${i < step ? 'done' : i === step ? 'now' : ''}"><i>${i < step ? '✓' : ''}</i><span>${esc(l)}`
      + (i === 1 && pr.found && step > 1 ? ` <small>· ${esc(pr.found)}</small>` : '') + '</span></li>').join('');
  }
  const pct = Math.round((PREP_AT[step] + (pr.progress || 0) * (PREP_AT[step + 1] - PREP_AT[step])) * 100);
  $('#prepfill').style.width = pct + '%';
  $('#preppct').textContent = pct + '%';
  $('#prepd').textContent = pr.detail || (step === 3 ? 'Listening to the video…' : '');
}
$('#prepskip').onclick = () => { $('#prepskip').textContent = 'Skipping…'; control('skip_subs'); };
function renderFind() {
  const v = S.find_subs || 'off';
  document.querySelectorAll('#findsubs button').forEach(b => b.classList.toggle('sel', b.dataset.v === v));
  $('#findhint').textContent = v === 'off' ? '' : 'Projecter finds them, lines them up with the speech, then starts the video (about a minute).';
}
document.querySelectorAll('#findsubs button').forEach(b => b.onclick = async () => {
  S.find_subs = b.dataset.v; renderFind();
  try { await api('/api/settings', {find_subs: b.dataset.v}); } catch (e) { toast(e.message, 'err'); }
});
let selected = (() => { try { return localStorage.getItem('dev'); } catch (e) { return null; } })();
let polledAt = 0, devSig = '';
let pending = null, pendingTimer = null;        // accumulated skip target (debounced)
let seekTarget = null, seekUntil = 0;           // hold the bar at the target while the TV catches up
let stateHold = null, stateUntil = 0;           // optimistic play/pause
let lastErr = '';

const dev = () => S.devices.find(d => d.id === S.selected);
const P = () => S.player;

async function poll() {
  try {
    const j = await api('/api/state' + (selected ? '?device=' + encodeURIComponent(selected) : ''));
    S = j; polledAt = performance.now();
    if (!selected && j.selected) selected = j.selected;
    const al = j.alert;      // something Projecter wants to tell you (shown once)
    if (al && al.id !== lastAlert) { if (lastAlert !== undefined) toast(al.msg, al.kind === 'err' ? 'err' : '', 9000); }
    lastAlert = al ? al.id : null;
    renderFind();
    render();
  } catch (e) {}
}
setInterval(poll, 1000); poll();

function select(id) {
  selected = id; try { localStorage.setItem('dev', id); } catch (e) {}
  api('/api/device', {id, select:true}).catch(() => {});
  S.selected = id; S.player = null; devSig = ''; render(); poll();
}

// ---------------------------------------------------------------- devices
function renderDevices() {
  const sig = JSON.stringify([S.devices, S.selected]);
  if (sig === devSig) return; devSig = sig;
  const box = $('#devs'); box.innerHTML = '';
  if (!S.devices.length) { box.innerHTML = '<div class="dev off"><div class="ic">' + ICON.tv + '</div><div><div class="nm">Looking for TVs…</div><div class="st">Make sure they\'re on</div></div></div>'; }
  for (const d of S.devices) {
    const el = document.createElement('button');
    el.className = `dev ${d.kind} ${d.id === S.selected ? 'sel' : ''} ${d.status === 'offline' ? 'off' : ''}`;
    const st = d.playing ? '<span class="eq"><i></i><i></i><i></i></span> Playing'
      : `<span class="dot ${d.status}"></span>${{online:'Ready', standby:'Standby', offline:'Offline'}[d.status]}`;
    el.innerHTML = `<div class="ic">${d.kind === 'roku' ? ICON.roku : ICON.tv}</div><div style="text-align:left;min-width:0"><div class="nm">${esc(d.name)}</div><div class="st">${st}</div></div><span class="gear" title="TV settings">${ICON.gear}</span>`;
    el.onclick = e => { if (e.target.closest('.gear')) return openPop(d, el); select(d.id); };
    box.appendChild(el);
  }
  const d = dev();
  $('#golbl').textContent = d ? 'Play on ' + d.name : 'Play';
  $('#warn').innerHTML = d && d.warning ? `<div class="warn">${ICON.warn}<div>${esc(d.warning)}</div></div>` : '';
}

function openPop(d, anchor) {
  const pop = $('#pop'); const r = anchor.getBoundingClientRect();
  pop.innerHTML = `<label>TV name</label><input type="text" id="pname" value="${esc(d.name)}" maxlength="40">
    ${d.kind === 'roku' ? `<div class="tog"><div>Use Roku's YouTube app<small>Best quality and works without the laptop, but you skip with the Roku remote.</small></div><button class="sw ${d.youtube_app ? 'on' : ''}" id="pyt"></button></div>` : ''}
    <div class="row"><button class="btn ghost" id="pcancel">Cancel</button><button class="btn go" id="psave">Save</button></div>`;
  pop.style.left = Math.min(window.innerWidth - 306, Math.max(16, r.left)) + 'px';
  pop.style.top = (r.bottom + 8) + 'px'; pop.classList.add('show');
  let yt = d.youtube_app;
  const sw = $('#pyt'); if (sw) sw.onclick = () => { yt = !yt; sw.classList.toggle('on', yt); };
  $('#pcancel').onclick = () => pop.classList.remove('show');
  $('#psave').onclick = async () => {
    try { await api('/api/device', {id:d.id, name:$('#pname').value, youtube_app:yt}); pop.classList.remove('show'); devSig = ''; poll(); }
    catch (e) { toast(e.message, 'err'); }
  };
  $('#pname').focus(); $('#pname').select();
}
document.addEventListener('mousedown', e => { if (!e.target.closest('#pop') && !e.target.closest('.gear')) $('#pop').classList.remove('show'); });

$('#scan').onclick = async () => {
  const b = $('#scan'); b.classList.add('spin');
  try { await api('/api/scan', {}); await poll(); toast(S.devices.length ? `Found ${S.devices.filter(d => d.online).length} TV(s)` : 'No TVs found', 'ok', 2200); }
  catch (e) { toast(e.message, 'err'); } finally { b.classList.remove('spin'); }
};

// ---------------------------------------------------------------- now playing
function curPos() {
  const p = P(); if (!p) return 0;
  const now = performance.now();
  if (pending !== null) return pending;
  if (seekTarget !== null && now < seekUntil) {
    if (Math.abs((p.position || 0) - seekTarget) > 4 || p.state !== 'playing') return seekTarget;
    seekTarget = null;
  }
  let pos = p.position || 0;
  if (state() === 'playing') pos += (now - polledAt) / 1000;
  return p.duration ? Math.min(pos, p.duration) : pos;
}
function state() {
  const p = P(); if (!p) return 'stopped';
  if (stateHold && performance.now() < stateUntil) {
    if (p.state === stateHold) stateHold = null; else return stateHold;
  }
  return p.state;
}

let artUrl = '';
function render() {
  renderDevices();
  const p = P(), np = $('#np'), d = dev();
  const show = p && (p.title || p.busy);
  np.classList.toggle('show', !!show);
  const thumb = p && p.thumb || '';
  if (thumb !== artUrl) { artUrl = thumb; $('#art').style.backgroundImage = thumb ? `url("${thumb}")` : ''; $('#art').classList.toggle('on', !!thumb); }
  if (!show) { $('#art').classList.remove('on'); artUrl = ''; return; }
  $('#art').classList.toggle('on', !!thumb);
  if (p.title) {
    if ($('#npimg').getAttribute('src') !== thumb) $('#npimg').src = thumb || 'data:,';
    $('#npttl').textContent = p.title;
  }
  const pr = p.prep;
  np.classList.toggle('prepping', !!pr);
  $('#prep').hidden = !pr;
  if (pr) {
    renderPrep(pr);
    if (pr.title) { $('#npttl').textContent = pr.title; if (pr.thumb && $('#npimg').getAttribute('src') !== pr.thumb) $('#npimg').src = pr.thumb; }
  } else $('#prepskip').textContent = 'Skip, just play';
  $('#nplive').hidden = !p.live;
  const st = state();
  np.classList.toggle('loading', !!p.busy || st === 'loading');
  $('#npon').textContent = 'On ' + (d ? d.name : 'TV');
  $('#npchip').textContent = p.busy ? p.busy : ({playing:'Playing', paused:'Paused', loading:'Loading…', stopped:'Stopped', ended:'Finished', unknown:'Not responding'}[st] || st);
  $('#npremote').hidden = !p.remote || !!p.busy;
  const bits = [p.site, p.quality, p.mode === 'youtube' ? "in Roku's YouTube app" : ''].filter(Boolean);
  $('#npsub').innerHTML = p.error ? `<span class="err">${esc(p.error)}</span>` : esc(bits.join(' · '));
  $('#pp').innerHTML = st === 'playing' || st === 'loading' ? ICON.pause : ICON.play;
  const canSeek = !!p.can_seek && !p.busy;
  $('#back').disabled = $('#fwd').disabled = !canSeek;
  $('#track').classList.toggle('locked', !canSeek);
  $('#lvl').textContent = p.muted ? 'muted' : (p.volume ?? '');
  if (p.error && p.error !== lastErr) { lastErr = p.error; }
  if (p.notice && p.notice !== lastNotice) { lastNotice = p.notice; toast(p.notice, 'err', 7000); }
  renderSubs(p);
}

// ---------------------------------------------------------------- subtitles
const SUB_DEFAULT = {size: 20, bg: 0, pos: 6, delay: 0};
let subStyle = {...SUB_DEFAULT}, styleTimer = null, styleTouched = 0, lastNotice = '', liveTimer = null, liveSent = 0;
let syncSeen = '';

function renderSync(p) {
  const sy = p.sync, run = !!sy && sy.state === 'running', pct = Math.round(((sy && sy.progress) || 0) * 100);
  $('#syncbtn').disabled = run || p.sub < 0;
  $('#synctxt').textContent = run ? `Listening… ${pct}%` : sy && sy.state === 'done' ? 'Sync again' : 'Auto-sync';
  const box = $('#sync');
  box.classList.toggle('run', run);
  box.classList.toggle('err', !!sy && sy.state === 'error');
  box.classList.toggle('warn', !!sy && sy.state === 'done' && !!sy.warn);
  box.classList.toggle('ok', !!sy && sy.state === 'done' && !sy.warn);
  $('#syncmsg').textContent = sy ? sy.msg
    : p.sub < 0 ? 'Turn on a track, and Projecter can line it up with the speech.'
    : 'Early or late? Projecter listens to the movie and lines them up with what’s being said.';
  $('#syncbar').hidden = !run;
  $('#syncfill').style.width = run ? pct + '%' : '0';
  $('#cchint').textContent = p.live_subs ? 'Changes show on the TV right away.'
    : 'The TV follows a moment after you let go (its subtitles are drawn into the picture).';
  const sig = sy ? sy.state + sy.msg : '';
  if (sy && sy.state !== 'running' && syncSeen && sig !== syncSeen) {
    toast(sy.msg, sy.state === 'error' ? 'err' : '', 7000);
    if (sy.state === 'done') styleTouched = 0;   // follow the TV: the timing went back to 0
  }
  syncSeen = sig || syncSeen;
}
$('#syncbtn').onclick = () => { syncSeen = 'started'; control('subs_sync'); };

// English / Français: one click finds the subtitles, lines them up and shows them
let findSeen = '';
function renderLangs(p) {
  const f = p.find, run = !!f && f.state === 'running', pk = p.pick, busy = run ? Math.round((f.progress || 0) * 100) : 0;
  const el = $('#find'), again = $('#again');
  el.hidden = !f && !pk;
  el.classList.toggle('err', !!f && f.state === 'error');
  $('#findmsg').textContent = run ? `${f.msg} ${busy}%` : f && f.state === 'error' ? f.msg
    : pk ? (pk.of > 1 ? `Version ${pk.nth} of ${pk.of}, best match first.` : 'The best match for this video.') : '';
  again.hidden = run || !pk || pk.of < 2;
  $('#findbar').hidden = !run;
  $('#findfill').style.width = busy + '%';
  const sig = f ? f.state + f.lang + f.msg : '';
  if (f && !run && findSeen && sig !== findSeen) { toast(f.msg, f.state === 'error' ? 'err' : '', 6000); styleTouched = 0; }
  findSeen = run ? 'running' : sig;
}
$('#again').onclick = () => { const p = P(); if (p && p.pick) control('subs_find', {lang: p.pick.lang, another: true}); };

function renderSubs(p) {
  const ok = p && p.subs_ok && !p.busy, list = (p && p.subtitles) || [], bar = $('#subbar');
  bar.disabled = !(p && p.subs_ok);
  bar.classList.toggle('on', !!ok && p.sub >= 0);
  $('#subtxt').textContent = !(p && p.subs_ok) ? 'Subtitles aren’t available for this video'
    : p.sub >= 0 ? `Subtitles: ${list[p.sub]}` + (p.sync && p.sync.state === 'running' ? ` · syncing ${Math.round((p.sync.progress || 0) * 100)}%` : '')
    : list.length ? `Subtitles: Off · ${list.length} found on the page` : 'Subtitles: Off · find some or add your own';
  $('#chev').textContent = $('#ccp').hidden ? '▾' : '▴';
  if (!(p && p.subs_ok)) { $('#ccp').hidden = true; return; }
  renderSync(p); renderLangs(p);
  // follow the TV's actual style, unless you've just moved a slider here
  if (p.sub_style && Date.now() - styleTouched > 15000 && JSON.stringify(p.sub_style) !== JSON.stringify(subStyle)) {
    subStyle = {...SUB_DEFAULT, ...p.sub_style}; syncSliders();
  }
  const tr = $('#tracks'), missing = (p.finds || []).filter(f => f.index < 0), finding = p.find && p.find.state === 'running' ? p.find.lang : '',
    sig = JSON.stringify([list, p.sub, missing, finding]);
  if (tr.dataset.sig === sig) return;
  tr.dataset.sig = sig;
  tr.innerHTML = [['Off', -1], ...list.map((l, i) => [l, i])]
    .map(([l, i]) => `<button class="trk ${p.sub === i ? 'sel' : ''}" data-i="${i}">${esc(l)}</button>`).join('')
    + missing.map(f => `<button class="trk get ${finding === f.lang ? 'now' : ''}" data-lang="${f.lang}" title="Projecter finds subtitles for this movie, picks the ones that match what is said, and lines them up">${finding === f.lang ? 'Finding' : 'Find'} ${esc(f.name)}${finding === f.lang ? '…' : ''}</button>`).join('');
  tr.querySelectorAll('.trk.get').forEach(b => b.onclick = () => { findSeen = 'running'; control('subs_find', {lang: b.dataset.lang}); });
  tr.querySelectorAll('.trk[data-i]').forEach(b => b.onclick = () => { if (+b.dataset.i !== p.sub) control('subs', +b.dataset.i); });
}

function syncSliders() {
  document.querySelectorAll('.sl input').forEach(i => { i.value = subStyle[i.dataset.k]; fillSlider(i); });
  preview();
}
function fillSlider(i) { i.style.setProperty('--p', ((i.value - i.min) / (i.max - i.min) * 100) + '%'); }
// send the look/timing to the TV: at once when it draws subtitles itself, else after a pause
// (burned-in subtitles: several quick adjustments = one change on the TV)
function sendStyle(soon) {
  styleTouched = Date.now();
  clearTimeout(styleTimer);
  const d = dev();
  if (soon || (d && d.live_subs)) return control('subs_style', {...subStyle});
  styleTimer = setTimeout(() => control('subs_style', {...subStyle}), 700);
}
document.querySelectorAll('#tnudge button').forEach(b => b.onclick = () => {
  subStyle.delay = Math.max(-15, Math.min(15, Math.round((subStyle.delay + parseFloat(b.dataset.n)) * 10) / 10));
  syncSliders(); sendStyle();
});
function preview() {
  const v = k => document.querySelector(`[data-v="${k}"]`);
  v('size').textContent = subStyle.size;
  v('bg').textContent = subStyle.bg + '%';
  v('pos').textContent = subStyle.pos <= 2 ? 'Bottom' : subStyle.pos >= 95 ? 'Top' : subStyle.pos + '%';
  v('delay').textContent = (subStyle.delay > 0 ? '+' : '') + Number(subStyle.delay).toFixed(1) + 's';
  $('#delayhint').textContent = subStyle.delay > 0 ? 'later' : subStyle.delay < 0 ? 'earlier' : 'as in the file';
  const H = $('#prev').clientHeight || 200, cap = $('#prevcap');
  cap.style.fontSize = (subStyle.size / 288 * H) + 'px';           // same maths as the TV (288-line canvas)
  cap.style.bottom = ((8 + subStyle.pos / 100 * 230) / 288 * H) + 'px';
  cap.style.background = subStyle.bg > 0 ? `rgba(0,0,0,${subStyle.bg / 100})` : 'transparent';
  cap.style.textShadow = subStyle.bg > 0 ? 'none' : '0 0 2px #000,0 0 2px #000,0 1px 3px #000';
  const p = P(); if (p && p.thumb) $('#previmg').style.backgroundImage = `url("${p.thumb}")`;
}
document.querySelectorAll('.sl input').forEach(i => {
  i.addEventListener('input', () => {
    subStyle[i.dataset.k] = parseFloat(i.value); styleTouched = Date.now(); fillSlider(i); preview();
    // Projecter's Roku channel draws subtitles itself: send while dragging (~8 updates a second)
    const d = dev();
    if (d && d.live_subs) {
      clearTimeout(liveTimer);
      const wait = Math.max(0, 120 - (Date.now() - liveSent));
      liveTimer = setTimeout(() => { liveSent = Date.now(); control('subs_style', {...subStyle}); }, wait);
    }
  });
  i.addEventListener('change', () => {
    styleTouched = Date.now();
    clearTimeout(styleTimer);
    const d = dev();
    if (d && d.live_subs) return;   // already sent while dragging
    // burned-in subtitles: several quick adjustments = one reload on the TV
    styleTimer = setTimeout(() => control('subs_style', subStyle), 700);
  });
});
$('#subreset').onclick = () => { subStyle = {...SUB_DEFAULT, delay: subStyle.delay}; syncSliders(); sendStyle(true); };
$('#subbar').onclick = () => { const c = $('#ccp'); c.hidden = !c.hidden; $('#chev').textContent = c.hidden ? '▾' : '▴'; if (!c.hidden) syncSliders(); };

async function addSubFile(file) {
  if (!file) return;
  const p = P();
  if (!p || !p.subs_ok) return toast('Start a video on a TV first, then add its subtitles.', 'err');
  if (file.size > 3e6) return toast('That file is too big to be subtitles.', 'err');
  const text = await file.text();
  if (!/-->/.test(text) && !/\[Script Info\]/.test(text)) return toast("That doesn't look like a subtitle file (.srt or .vtt).", 'err');
  if ($('#ccp').hidden) $('#subbar').click();
  $('#droptxt').textContent = `Adding ${file.name}…`;
  await control('subs_add', {label: file.name.replace(/\.[^.]+$/, ''), text});
  $('#droptxt').innerHTML = 'Drop an .srt file here (or anywhere on this page) or <u>choose one</u>';
}
$('#subfile').onchange = () => { addSubFile($('#subfile').files[0]); $('#subfile').value = ''; };
// drop a subtitle file anywhere on the page
let dragDepth = 0;
const hasFile = e => [...(e.dataTransfer && e.dataTransfer.types || [])].includes('Files');
window.addEventListener('dragenter', e => { if (!hasFile(e)) return; dragDepth++; if (P() && P().subs_ok) $('#dropall').classList.add('show'); });
window.addEventListener('dragleave', () => { if (--dragDepth <= 0) { dragDepth = 0; $('#dropall').classList.remove('show'); } });
window.addEventListener('dragover', e => { if (hasFile(e)) e.preventDefault(); });
window.addEventListener('drop', e => {
  if (!hasFile(e)) return;
  e.preventDefault(); dragDepth = 0; $('#dropall').classList.remove('show');
  addSubFile(e.dataTransfer.files[0]);
});

function frame() {
  const p = P();
  if (p && p.title) {
    const dur = p.duration || 0, pos = curPos();
    const pct = dur ? Math.min(100, pos / dur * 100) : 0;
    if (!dragging) { $('#fill').style.width = pct + '%'; $('#knob').style.left = pct + '%'; }
    $('#buf').style.width = Math.min(100, (p.cached || 0) * 100) + '%';
    if (!dragging) $('#tpos').textContent = p.live ? 'LIVE' : fmt(pos);
    $('#tdur').textContent = p.live ? '' : fmt(dur);
  }
  requestAnimationFrame(frame);
}
requestAnimationFrame(frame);

async function control(action, value) {
  try { await api('/api/control', {device:S.selected, action, value}); setTimeout(poll, 250); }
  catch (e) { toast(e.message, 'err'); poll(); }
}
function togglePlay() {
  const p = P(); if (!p || !p.title) return;
  const next = state() === 'playing' ? 'paused' : 'playing';
  stateHold = next; stateUntil = performance.now() + 4000; render();
  control(next === 'paused' ? 'pause' : 'play');
}
let rawBase = 0;   // where the bar was when this burst of skips started
function nudge(delta) {
  const p = P(); if (!p || !p.can_seek || p.busy) return;
  if (pending === null) rawBase = curPos();
  pending = Math.max(0, Math.min((p.duration || 0) - 3, (pending ?? rawBase) + delta));
  const diff = Math.round(pending - rawBase);
  const n = $('#nudge'); n.textContent = (diff >= 0 ? '+' : '−') + Math.abs(diff) + 's';
  n.classList.remove('pop'); void n.offsetWidth; n.classList.add('pop');
  clearTimeout(pendingTimer); pendingTimer = setTimeout(commitSeek, 550);
}
function commitSeek() {
  if (pending === null) return;
  seekTarget = pending; seekUntil = performance.now() + 15000; pending = null;
  control('seek', seekTarget);
}
function seekTo(t) { pending = null; seekTarget = t; seekUntil = performance.now() + 15000; control('seek', t); }

$('#pp').onclick = togglePlay;
$('#back').onclick = () => nudge(-10);
$('#fwd').onclick = () => nudge(10);
$('#stop').onclick = () => { control('stop'); S.player = null; render(); };
$('#vup').onclick = () => control('vol_up');
$('#vdown').onclick = () => control('vol_down');
$('#mute').onclick = () => control('mute');

// seek bar
let dragging = false;
const track = $('#track');
const tAt = e => { const r = track.getBoundingClientRect(); const x = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)); return x * ((P() && P().duration) || 0); };
track.addEventListener('pointermove', e => {
  const t = tAt(e); const r = track.getBoundingClientRect();
  $('#tip').style.left = Math.min(r.width, Math.max(0, e.clientX - r.left)) + 'px'; $('#tip').textContent = fmt(t);
  if (dragging) { const pct = t / (P().duration || 1) * 100; $('#fill').style.width = pct + '%'; $('#knob').style.left = pct + '%'; $('#tpos').textContent = fmt(t); }
});
track.addEventListener('pointerdown', e => {
  const p = P(); if (!p || !p.can_seek || p.busy) return;
  dragging = true; track.classList.add('drag'); track.setPointerCapture(e.pointerId);
  const pct = tAt(e) / (p.duration || 1) * 100; $('#fill').style.width = pct + '%'; $('#knob').style.left = pct + '%';
});
track.addEventListener('pointerup', e => {
  if (!dragging) return; dragging = false; track.classList.remove('drag'); seekTo(tAt(e));
});

// ---------------------------------------------------------------- casting & search
async function cast(url, meta = {}, card) {
  const d = dev();
  if (!d) return toast('No TV selected yet. Turn a TV on and press the refresh button.', 'err');
  if (d.status === 'offline') return toast(`${d.name} is offline. Is it turned on?`, 'err');
  if (card) card.classList.add('sending');
  S.player = {title: meta.title || 'Loading…', thumb: meta.thumb || '', busy: 'Finding the video…', position: 0, duration: meta.duration || 0, site: ''};
  seekTarget = null; pending = null; render();
  try {
    const r = await api('/api/cast', {url, device:d.id});
    if (!r.preparing) toast(`Playing on ${d.name}`, 'ok', 2200);
  } catch (e) { toast(e.message, 'err', 7000); }
  finally { if (card) card.classList.remove('sending'); poll(); }
}

function skeleton() {
  $('#grid').innerHTML = Array.from({length:8}, () => '<div><div class="skel"></div><div class="skel" style="aspect-ratio:auto;height:14px;margin-top:12px;width:85%"></div></div>').join('');
}
async function doSearch(q) {
  $('#sec').hidden = false; $('#sech').textContent = `Results for “${q}”`; skeleton();
  try {
    const {results} = await api('/api/search?q=' + encodeURIComponent(q));
    const g = $('#grid'); g.innerHTML = '';
    if (!results.length) g.innerHTML = '<div class="empty">Nothing found.</div>';
    results.forEach((r, i) => {
      const c = document.createElement('div'); c.className = 'card'; c.style.animationDelay = (i * 30) + 'ms';
      const d = dev();
      c.innerHTML = `<div class="th"><img loading="lazy" alt=""><span class="dur ${r.live ? 'lv' : ''}">${r.live ? 'LIVE' : r.duration ? fmt(r.duration) : ''}</span>
        <div class="ov"><span>${ICON.cast}<b class="lbl">Play on ${esc(d ? d.name : 'TV')}</b></span></div></div>
        <div class="t"></div><div class="s"></div>`;
      c.querySelector('img').src = r.thumb; c.querySelector('.t').textContent = r.title;
      c.querySelector('.s').textContent = [r.channel, r.views ? views(r.views) + ' views' : ''].filter(Boolean).join(' · ');
      if (!r.duration && !r.live) c.querySelector('.dur').remove();
      c.onmouseenter = () => { const d = dev(); c.querySelector('.lbl').textContent = 'Play on ' + (d ? d.name : 'TV'); };
      c.onclick = () => cast(r.url, r, c);
      g.appendChild(c);
    });
  } catch (e) { $('#grid').innerHTML = ''; toast(e.message, 'err'); }
}

$('#f').onsubmit = e => {
  e.preventDefault(); const q = $('#q').value.trim(); if (!q) return $('#q').focus();
  if (isUrl(q)) { cast(q); $('#q').select(); } else doSearch(q);
};
$('#paste').onclick = async () => {
  try { const t = (await navigator.clipboard.readText()).trim(); if (!t) return toast('Clipboard is empty', 'err');
    $('#q').value = t; if (isUrl(t)) cast(t); else doSearch(t); }
  catch (e) { toast('Press Ctrl+V in the box instead (the browser blocked clipboard access).', 'err'); $('#q').focus(); }
};

// keyboard
document.addEventListener('keydown', e => {
  if (e.target.matches('input')) { if (e.key === 'Escape') e.target.blur(); return; }
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const k = e.key;
  if (k === '/') { e.preventDefault(); $('#q').focus(); $('#q').select(); }
  else if (k === ' ' || k === 'k') { e.preventDefault(); togglePlay(); }
  else if (k === 'ArrowLeft' || k === 'j') { e.preventDefault(); nudge(-10); }
  else if (k === 'ArrowRight' || k === 'l') { e.preventDefault(); nudge(10); }
  else if (k === 'ArrowUp') { e.preventDefault(); control('vol_up'); }
  else if (k === 'ArrowDown') { e.preventDefault(); control('vol_down'); }
  else if (k === 'm') control('mute');
});
</script></body></html>
"""


# ============================================================================ main

def quit_now():
    time.sleep(0.3)
    for s in list(SESSIONS.values()):
        s.close()
    os._exit(0)


def running_version():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/version", timeout=3) as r:
            return json.loads(r.read()).get("version")
    except Exception:
        return None


def replace_old_copy():
    """If an older Projecter holds the port, ask it to quit. True if the port is now free."""
    old = running_version()
    if not old or old == VERSION:
        return False
    log("an older Projecter is running: replacing it")
    try:
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{PORT}/api/quit", data=b"{}",
                                                      method="POST"), timeout=3).read()
    except Exception:
        pass
    for _ in range(40):
        time.sleep(0.25)
        try:
            socket.create_connection(("127.0.0.1", PORT), 0.3).close()
        except OSError:
            return True
    return False


def main():
    replace_old_copy()
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(WORK, exist_ok=True)
    try:
        server = Server(("::", PORT), Handler)
    except OSError:
        log(f"Projecter is already running. Open http://localhost:{PORT}")
        if "--no-browser" not in sys.argv:
            webbrowser.open(f"http://localhost:{PORT}")
        return
    threading.Thread(target=discovery_loop, daemon=True).start()
    threading.Thread(target=monitor_loop, daemon=True).start()
    url = f"http://localhost:{PORT}"
    log(f"Projecter is running: {url}   (close this window to quit)")
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for s in list(SESSIONS.values()):
            s.close()


if __name__ == "__main__":
    main()
