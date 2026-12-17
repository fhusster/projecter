"""Checks subtitle auto-sync against known-correct timing.

    python tests/sync_test.py

Uses the open movie Tears of Steel (CC-BY, Blender Foundation) and its official subtitles:
the subtitles are shifted, stretched and messed up on purpose, and auto-sync has to put them
back. The first run downloads the movie's soundtrack (~200 MB, kept in tests/.cache as a
small file); it needs ffmpeg and numpy.
"""
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import projecter as P  # noqa: E402

CACHE = os.path.join(HERE, ".cache")
BASE = "https://download.blender.org/demo/movies/ToS/"
AUDIO, SRT, SRT_FR, NOISY = (os.path.join(CACHE, n) for n in ("tos.m4a", "tos-en.srt", "tos-fr.srt", "tos-noisy.m4a"))
DURATION = 734.0


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def prepare():
    os.makedirs(CACHE, exist_ok=True)
    os.makedirs(P.WORK, exist_ok=True)
    if not os.path.exists(SRT):
        with open(SRT, "wb") as f:
            f.write(P.http_get(BASE + "subtitles/TOS-en.srt", timeout=30))
    if not os.path.exists(AUDIO):
        print("downloading the soundtrack (once)...")
        ffmpeg("-i", BASE + "TOS_DVDSTEREOMIX.aif", "-c:a", "aac", "-b:a", "128k", AUDIO)
    if not os.path.exists(NOISY):   # the same, under loud hiss and droning "music"
        tones = ("0.08*sin(2*PI*220*t)*(1+sin(2*PI*0.5*t))+0.06*sin(2*PI*330*t+sin(t))"
                 "+0.05*sin(2*PI*523*t)*gt(sin(2*PI*2*t),0)")
        ffmpeg("-i", AUDIO, "-filter_complex",
               f"anoisesrc=c=pink:a=0.1:d=800,aresample=44100[n];aevalsrc='{tones}':d=800,aresample=44100[m];"
               "[0:a]aresample=44100,pan=mono|c0=c0[s];[s][n][m]amix=inputs=3:duration=first:normalize=0[o]",
               "-map", "[o]", "-c:a", "aac", NOISY)


def sync(cues, audio=AUDIO, duration=DURATION):
    media = {"key": audio, "duration": duration, "sources": []}
    return P.auto_sync(media, {"text": P.cues_to_srt(cues)}, local=audio)


FAILED = []


def check(name, ok, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'} {name}  {detail}")
    if not ok:
        FAILED.append(name)


def main():
    prepare()
    with open(SRT, encoding="utf-8") as f:
        true = sorted(P.parse_cues(f.read()))
    P.log = lambda *a: None

    def error(out, moved=lambda t: t):
        """Median distance (seconds) of the synced lines from where they belong."""
        want = {text: a for a, _, text in true}
        errs = sorted(abs(a - want[text]) for a, _, text in out if text in want)
        return errs[len(errs) // 2]

    # every shift and frame-rate stretch, clean and noisy sound
    for audio, limit, tag in ((AUDIO, 0.04, "clean"), (NOISY, 0.12, "noisy")):
        for scale, shift in ((1, 4.37), (1, -23.1), (1, 97.0), (1, 0.0), (25 / 23.976, 2.0), (23.976 / 25, -6.5)):
            bad = [(max(0, a * scale + shift), max(0.01, b * scale + shift), t) for a, b, t in true
                   if a * scale + shift > 0]
            try:
                out, rep = sync(bad, audio)
                e = error(out)
                check(f"{tag}: stretched x{scale:.4f}, shifted {shift:+.2f}s", e < limit, f"off by {e * 1000:.0f} ms")
            except RuntimeError as ex:
                check(f"{tag}: stretched x{scale:.4f}, shifted {shift:+.2f}s", False, str(ex))

    # hearing-impaired lines ([MUSIC], ♪ ... ♪) dropped all over the quiet parts
    extra, t = [], 5.0
    while t < DURATION - 5:
        if not any(a - 3 < t < b + 3 for a, b, _ in true):
            extra.append((t, t + 2.5, "[TENSE MUSIC]" if len(extra) % 2 else "♪ la la la ♪"))
        t += 6.0
    out, rep = sync(sorted((a + 3.3, b + 3.3, x) for a, b, x in true + extra))
    check(f"with {len(extra)} sound-effect lines mixed in", error(out) < 0.04, f"off by {error(out) * 1000:.0f} ms")
    check("sound-effect lines are told apart", P.spoken("- Hello?\n- [sighs] Hi.") and not P.spoken("<i>[door slams]</i>")
          and not P.spoken("♪ Never gonna ♪") and not P.spoken("(MUSIC PLAYING)"))

    # subtitles for another video must be refused, not "fixed"
    other = [(10 + i * 7.3 + (i * 37 % 11) * 0.4, 12.5 + i * 7.3 + (i * 37 % 11) * 0.4 + (i % 3), f"line {i}")
             for i in range(95)]
    try:
        _, rep = sync(other)
        check("subtitles of another video are refused", False, f"accepted: {rep}")
    except RuntimeError as ex:
        check("subtitles of another video are refused", True, f"({ex})")

    # a stretch of the movie that can't be downloaded: retried, then done without
    real, calls = P.read_audio, []

    def flaky(src, t0, dur, stop=None):
        calls.append(t0)
        if 1500 < t0 < 2500:
            raise RuntimeError("server hiccup")
        return real(src, t0 % 500, dur)[0], t0   # the short film, over and over, as a "long movie"

    P.read_audio = flaky
    try:
        spans = P.sync_windows(3600)
        lines = []     # subtitles that fit what each stretch will hear, 2 s late
        for t0, d in spans:
            lines += [(a - t0 % 500 + t0 + 2.0, b - t0 % 500 + t0 + 2.0, f"{t0:.0f} {x}") for a, b, x in true
                      if t0 % 500 <= a and b <= t0 % 500 + d]
        media = {"key": "long", "duration": 3600, "sources": []}
        out, rep = P.auto_sync(media, {"text": P.cues_to_srt(sorted(lines))}, local=AUDIO)
        moved = sorted(o[0] - c[0] for o, c in zip(out, sorted(lines)))[len(out) // 2]
        check("one stretch of the movie fails to download", abs(moved + 2.0) < 0.05 and len(calls) > len(spans),
              f"moved {moved:+.2f}s, {rep['agree']} of {rep['usable']} stretches agree")
    except RuntimeError as ex:
        check("one stretch of the movie fails to download", False, str(ex))
    finally:
        P.read_audio = real

    # a different cut: a scene added a third of the way in. One timing can't fix that: say so.
    cut = [(a + (25.0 if a > 250 else 0) + 1.0, b + (25.0 if a > 250 else 0) + 1.0, t) for a, b, t in true]
    try:
        out, rep = sync(cut)
        check("a different cut is noticed", rep["differ"] > 0, f"applied, {rep['differ']} stretch(es) flagged")
    except RuntimeError as ex:
        check("a different cut is noticed", True, f"({ex})")

    # ---- finding subtitles: reading titles (no internet needed)
    for raw, want in (("Inception (2010) Full Movie Online Free | SomeSite", ("Inception", 2010, None, None)),
                      ("Free Solo (2018)", ("Free Solo", 2018, None, None)),
                      ("Breaking Bad S01E01 - Pilot", ("Breaking Bad", None, 1, 1)),
                      ("Breaking Bad - Season 2 Episode 3 - Watch Online", ("Breaking Bad", None, 2, 3)),
                      ("The.Matrix.1999.1080p.BluRay.x264", ("The Matrix", 1999, None, None)),
                      ("The Office 3x05", ("The Office", None, 3, 5)),
                      ("1917 (2019)", ("1917", 2019, None, None))):
        q = P.parse_title(raw)
        check(f"title read: {raw}", (q["query"], q["year"], q["season"], q["episode"]) == want, str(q))
    q = P.parse_title("Fmovies | Watch Free Guy 2021")
    check("title read: a leading 'Watch' is tried both ways", "Free Guy" in q["also"] and q["year"] == 2021, str(q))
    q = P.parse_title("Blade Runner 2049")
    check("title read: a number that isn't a year stays in the title", q["query"] == "Blade Runner 2049", str(q))
    q = P.parse_title("Wonder Woman 1984")
    check("title read: a year-like number is tried as part of the title too", "Wonder Woman 1984" in q["also"], str(q))
    check("the page's own French track is recognised",
          P.sub_language({"lang": "fra", "label": "Français"}) == "fr" and P.sub_language({"label": "English [CC]"}) == "en"
          and P.sub_language({"lang": "es", "label": "Español"}) is None, "")

    # ---- reading just a stretch of a stream: the playlist is cut to the segments it needs
    nl = chr(10)
    pl = nl.join(["#EXTM3U", "#EXT-X-MEDIA-SEQUENCE:7"] + [f"#EXTINF:4.0,{nl}seg{i}.ts" for i in range(10)]
                 + ["#EXT-X-ENDLIST", ""])
    cut_pl, at = P.trim_playlist(pl, 13.0, 8.0)
    check("a stream's playlist is cut to the stretch wanted", at == 12.0 and re.findall(r"seg\d", cut_pl) == ["seg3", "seg4", "seg5"]
          and "#EXT-X-MEDIA-SEQUENCE:10" in cut_pl, f"starts at {at}")
    import numpy as np
    curve = np.array([0, .1, .5, 1, 2, 3, 4.001, 5, 6])
    check("a peak on the edge of its range stays in it", 2 <= P.peak(curve, 2, 7) <= 6, str(P.peak(curve, 2, 7)))

    # ---- the whole "find, pick the file that fits, sync" step, with stand-in subtitle sites
    import shutil
    P.FOUND_DIR = os.path.join(CACHE, "found")
    shutil.rmtree(P.FOUND_DIR, ignore_errors=True)
    P.identify = lambda raw, page="": {"imdb": "tt0", "title": "Tears of Steel", "year": 2012, "kind": "movie",
                              "season": None, "episode": None}
    right = P.cues_to_srt([(a + 7.7, b + 7.7, t) for a, b, t in true])
    P.subtitle_candidates = lambda info, lang: [("x", lambda: P.cues_to_srt(other)), ("x", lambda: right)]
    media = {"key": "find", "title": "x", "duration": DURATION, "sources": [{"url": AUDIO, "protocol": "https", "headers": {}}]}
    try:
        sub = P.find_subtitles(media, "en", {})
        e = error(P.parse_cues(sub["text"]))
        check("the file that fits is picked, the other one passed over", e < 0.04, f"off by {e * 1000:.0f} ms")
    except RuntimeError as ex:
        check("the file that fits is picked, the other one passed over", False, str(ex))

    # ---- the best file, not just one that fits: a shortened transcript loses to the full one
    short = [(a + 2, b + 2, " ".join(w for i, w in enumerate(t.split()) if i % 4 != 3)) for a, b, t in true]
    P.subtitle_candidates = lambda info, lang: [("x", lambda: P.cues_to_srt(short)), ("x", lambda: right)]
    shutil.rmtree(P.FOUND_DIR, ignore_errors=True)
    sub = P.find_subtitles(media, "en", {})
    full = len(P.parse_cues(sub["text"])) and sum(len(t.split()) for _, _, t in P.parse_cues(sub["text"]))
    check("the full transcript beats a shortened one", full > 0.9 * sum(len(t.split()) for _, _, t in true),
          f"{full} words, version {sub['nth']} of {sub['of']}")
    again = P.find_subtitles(media, "en", {}, another=True)
    check("'try another' gives the next one, and it's remembered", again["nth"] == 2 and again["text"] != sub["text"]
          and P.find_subtitles(media, "en", {})["nth"] == 2)
    if P.HEARD["find"]["said"]:
        # right timing, wrong words: timing alone would accept it
        wrong = [(a, b, "completely different dialogue from elsewhere") for a, b, t in true]
        P.subtitle_candidates = lambda info, lang: [("x", lambda: P.cues_to_srt(wrong))]
        shutil.rmtree(P.FOUND_DIR, ignore_errors=True)
        try:
            P.find_subtitles(media, "en", {})
            check("right timing but wrong words: refused", False)
        except RuntimeError as ex:
            check("right timing but wrong words: refused", True)
    else:
        print("--   no speech recognition (pip install faster-whisper): word checks skipped")

    # ---- another language than the one spoken
    if not os.path.exists(SRT_FR):
        with open(SRT_FR, "wb") as f:
            f.write(P.http_get(BASE + "subtitles/TOS-fr-Goofy.srt", timeout=30))
    with open(SRT_FR, encoding="utf-8-sig") as f:
        french = sorted(P.parse_cues(f.read()))
    late = P.cues_to_srt([(a * 25 / 23.976 + 4, b * 25 / 23.976 + 4, t) for a, b, t in french])
    P.subtitle_candidates = lambda info, lang: [("x", lambda: P.cues_to_srt(other)), ("x", lambda: late)]
    sub = P.find_subtitles(media, "fr", {})
    out = P.parse_cues(sub["text"])
    errs = sorted(abs(o[0] - c[0]) for o, c in zip(out, french))
    check("French subtitles for English speech", len(out) == len(french) and errs[len(errs) // 2] < 0.1,
          f"off by {errs[len(errs) // 2] * 1000:.0f} ms")
    clean = P.tidy_cues([(0, 1, "Subtitles by SomeOne\nwww.example.com"), (1, 2, "[door slams]"), (2, 3, "JOHN: Hello. (sighs)"),
                         (3, 4, "Sync your watches."), (4, 5, "- What?\n- Nothing: go.")])
    check("adverts, sounds and speaker names are cleaned out",
          [c[2] for c in clean] == ["Hello.", "Sync your watches.", "- What?\n- Nothing: go."], str(clean))
    P.subtitle_candidates = lambda info, lang: [("x", lambda: P.cues_to_srt(other))]
    shutil.rmtree(P.FOUND_DIR, ignore_errors=True)
    try:
        P.find_subtitles(media, "en", {})
        check("no file fits: none is used", False)
    except RuntimeError as ex:
        check("no file fits: none is used", "none matched" in str(ex), f"({ex})")
    shutil.rmtree(P.FOUND_DIR, ignore_errors=True)

    print("\nall good" if not FAILED else f"\n{len(FAILED)} failed: {', '.join(FAILED)}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
