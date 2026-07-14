#!/usr/bin/env python3
"""mkvunlink - merge linked MKV segments into standalone files.

Supported linking mechanisms:
  * ordered chapters + segment linking (ChapterSegmentUID)
  * hard linking (previous/next segment UID in the segment header)
"""

import argparse
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pysubs2

__version__ = "0.1.0"

NS_PER_S = 1_000_000_000

# Consecutive chapters referencing the same source with a gap below this
# are cut as one span. The gap is rounding slack in the chapter
# timestamps and its content is included rather than cut around.
COALESCE_GAP_NS = 200_000_000

# Codecs mkvmerge only splits/appends behind its append_and_split_flac
# hack, whose own description says the resulting tracks are broken:
# https://codeberg.org/mbunkus/mkvtoolnix/src/commit/f585243786085d21279184a391ebd7568e7000a3/src/output/p_flac.cpp#L81-L105
# https://codeberg.org/mbunkus/mkvtoolnix/src/commit/f585243786085d21279184a391ebd7568e7000a3/src/common/hacks.cpp#L64-L65
# Membership only skips a known-failing attempt; any other codec that
# fails to split or append falls back to the same audio rebuild.
KNOWN_BAD_AUDIO = {"A_FLAC"}

# mkvmerge option per track-header flag reported by mkvmerge -J. Only
# flags present in the source properties are written.
FLAG_OPTIONS = {
    "default_track": "--default-track",
    "forced_track": "--forced-display-flag",
    "enabled_track": "--track-enabled-flag",
    "flag_hearing_impaired": "--hearing-impaired-flag",
    "flag_visual_impaired": "--visual-impaired-flag",
    "flag_text_descriptions": "--text-descriptions-flag",
    "flag_original": "--original-flag",
    "flag_commentary": "--commentary-flag",
}

if sys.platform == "win32":
    os.system("")    # enables ANSI escape processing in the legacy console

_COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ


def paint(code, text):
    return f"\x1b[{code}m{text}\x1b[0m" if _COLOR else text


def warn(msg):
    print(paint("33", f"    warning: {msg}"))


def error(msg):
    print(paint("31", f"    error: {msg}"))


def run(cmd, ok_codes=(0, 1)):
    """Run a command; mkvmerge exit code 1 means warnings only."""
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    if p.returncode not in ok_codes:
        raise RuntimeError(
            f"command failed ({p.returncode}): {' '.join(map(str, cmd))}\n"
            f"{p.stdout}\n{p.stderr}")
    return p.stdout


def identify(path):
    return json.loads(run(["mkvmerge", "-J", str(path)]))


def parse_ts(text):
    """'HH:MM:SS.nnnnnnnnn' -> integer nanoseconds."""
    m = re.match(r"(\d+):(\d+):(\d+)(?:\.(\d+))?", text.strip())
    if not m:
        raise ValueError(f"bad timestamp: {text!r}")
    h, mnt, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
    frac = (m.group(4) or "").ljust(9, "0")[:9]
    return ((h * 3600 + mnt * 60 + s) * NS_PER_S) + int(frac)


def fmt_ts(ns):
    s, frac = divmod(ns, NS_PER_S)
    h, rem = divmod(s, 3600)
    mnt, sec = divmod(rem, 60)
    return f"{h:02d}:{mnt:02d}:{sec:02d}.{frac:09d}"


def fmt_short(ns):
    s = ns / NS_PER_S
    return f"{int(s // 60)}:{s % 60:06.3f}"


class Source:
    def __init__(self, path):
        self.path = Path(path)
        self.info = identify(path)
        props = self.info["container"]["properties"]
        self.uid = (props.get("segment_uid") or "").lower()
        self.prev_uid = (props.get("previous_segment_uid") or "").lower()
        self.next_uid = (props.get("next_segment_uid") or "").lower()
        self.duration = props.get("duration") or 0
        self.sub_tracks = [t for t in self.info["tracks"]
                           if t["type"] == "subtitles"]
        self.attachments = self.info.get("attachments", [])
        self._chapters_xml = None

    def chapters_xml(self):
        if self._chapters_xml is None:
            out = run(["mkvextract", "chapters", str(self.path)])
            self._chapters_xml = ET.fromstring(out) if out.strip() else None
        return self._chapters_xml


_SCAN_CACHE = {}


def scan_directory(directory, cache=_SCAN_CACHE):
    """Map segment UID -> Source for every mkv in the directory."""
    directory = Path(directory).resolve()
    if directory not in cache:
        uid_map = {}
        for f in sorted(p for p in directory.iterdir()
                        if p.is_file() and p.suffix.lower() == ".mkv"):
            try:
                src = Source(f)
            except Exception:
                warn(f"{f.name} is not a readable Matroska file (corrupt "
                     f"or incomplete download?), ignored")
                continue
            if src.uid:
                uid_map[src.uid] = src
        cache[directory] = uid_map
    return cache[directory]


class Span:
    """A contiguous stretch [start, end) of one source file."""

    def __init__(self, source, start, end):
        self.source = source
        self.start = start
        self.end = end
        self.marks = []          # (offset-within-span ns, ChapterAtom or name)

    @property
    def length(self):
        return self.end - self.start


def pick_edition(root, index=None):
    """Pick the edition at the 1-based index, else the default, else the
    first.

    https://github.com/mpv-player/mpv/blob/e5486b96d7d06dd148337899bfdc46bf25101663/demux/demux_mkv.c#L1162-L1186
    """
    editions = root.findall("EditionEntry")
    if not editions:
        return None
    if index is not None:
        if not 1 <= index <= len(editions):
            raise RuntimeError(
                f"--edition {index} is out of range, the file has "
                f"{len(editions)} edition(s)")
        return editions[index - 1]
    if len(editions) > 1:
        warn(f"file has {len(editions)} editions; only the default one "
             f"is flattened, select another with --edition")
    for ed in editions:
        if (ed.findtext("EditionFlagDefault") or "0").strip() == "1":
            return ed
    return editions[0]


def build_ordered_timeline(main, uid_map, edition_index=None):
    """Resolve an ordered-chapters playlist into source spans.

    Virtual positions accumulate each chapter's end minus start in
    playlist order (see mpv's build_timeline_loop):
    https://github.com/mpv-player/mpv/blob/e5486b96d7d06dd148337899bfdc46bf25101663/demux/demux_mkv_timeline.c#L348-L367
    """
    root = main.chapters_xml()
    if root is None:
        return None
    edition = pick_edition(root, edition_index)
    if edition is None:
        return None
    if (edition.findtext("EditionFlagOrdered") or "0").strip() != "1":
        if edition_index is not None:
            raise RuntimeError(
                f"edition {edition_index} is not an ordered edition; "
                f"there is no timeline to flatten")
        return None

    spans = []
    missing = []
    for atom in edition.findall("ChapterAtom"):
        if (atom.findtext("ChapterFlagEnabled") or "1").strip() == "0":
            continue
        seg_uid = atom.findtext("ChapterSegmentUID")
        if seg_uid is not None:
            seg_uid = re.sub(r"\s", "", seg_uid).lower()
            source = uid_map.get(seg_uid)
            if source is None:
                missing.append(seg_uid)
                continue
        else:
            source = main
        start = parse_ts(atom.findtext("ChapterTimeStart") or "00:00:00")
        end_text = atom.findtext("ChapterTimeEnd")
        if end_text:
            end = parse_ts(end_text)
        else:
            end = source.duration
            warn(f"ordered chapter at {fmt_short(start)} has no end time; "
                 f"using the file duration of {source.path.name}, which "
                 f"may include content past the video")
        # Coalesce with the previous span when it continues the same
        # source.
        if (spans and spans[-1].source is source
                and 0 <= start - spans[-1].end < COALESCE_GAP_NS):
            span = spans[-1]
            span.marks.append((start - span.start, atom))
            span.end = end
        else:
            span = Span(source, start, end)
            span.marks.append((0, atom))
            spans.append(span)

    if missing:
        raise RuntimeError(
            "linked segment file(s) not found in directory, UIDs: "
            + ", ".join(missing))
    return spans


def build_hardlink_timeline(main, uid_map):
    """Spans for prev/next segment linking (whole files, chained)."""
    chain = [main]
    seen = {main.uid}
    cur = main
    while cur.prev_uid and cur.prev_uid in uid_map:
        cur = uid_map[cur.prev_uid]
        if cur.uid in seen:
            break
        seen.add(cur.uid)
        chain.insert(0, cur)
    cur = main
    while cur.next_uid and cur.next_uid in uid_map:
        cur = uid_map[cur.next_uid]
        if cur.uid in seen:
            break
        seen.add(cur.uid)
        chain.append(cur)
    if len(chain) == 1:
        return None
    spans = []
    for src in chain:
        span = Span(src, 0, src.duration)
        root = src.chapters_xml()
        if root is not None:
            edition = pick_edition(root)
            if edition is not None:
                for atom in edition.findall("ChapterAtom"):
                    st = parse_ts(atom.findtext("ChapterTimeStart")
                                  or "00:00:00")
                    span.marks.append((st, atom))
        if not span.marks:
            span.marks.append((0, src.path.stem))
        spans.append(span)
    return spans




def styles_equal(a, b):
    return a.__dict__ == b.__dict__


def merge_subs(pieces, out_path, out_format, base_index=0):
    """pieces: list of (SSAFile, span_start_ns, span_end_ns, virt_start_ns).

    The script header ([Script Info], PlayRes...) comes from the track at
    base_index. Styles keep their names; a style is aliased (name#2, ...)
    only when two sources define the same name differently.
    """
    merged = pysubs2.SSAFile()
    merged.info = dict(pieces[base_index][0].info)
    base_res = (merged.info.get("PlayResX"), merged.info.get("PlayResY"))
    styles = {}
    events = []
    for subs, s_start, s_end, v_start in pieces:
        s0 = round(s_start / 1_000_000)          # pysubs2 works in ms
        s1 = round(s_end / 1_000_000)
        shift = round(v_start / 1_000_000) - s0
        in_span = [ev for ev in subs.events if s0 <= ev.start < s1]
        if not in_span:
            continue
        # A segment typeset at a different PlayRes gets its styles
        # resampled to the base resolution (Aegisub factors: horizontal
        # fields by x-ratio, vertical/size fields by y-ratio). Inline
        # positioning tags cannot be fixed at the style level.
        piece_styles = subs.styles
        res = (subs.info.get("PlayResX"), subs.info.get("PlayResY"))
        bx, by = base_res
        px, py = res
        if res != base_res and bx and by and px and py:
            rx = float(bx) / float(px)
            ry = float(by) / float(py)
            piece_styles = {}
            for name, sty in subs.styles.items():
                sty = sty.copy()
                sty.fontsize *= ry
                sty.marginv = int(sty.marginv * ry)
                sty.marginl = int(sty.marginl * rx)
                sty.marginr = int(sty.marginr * rx)
                sty.outline *= ry
                sty.shadow *= ry
                sty.spacing *= rx
                piece_styles[name] = sty
            tagged = sum(1 for ev in in_span
                         if re.search(r"\\(pos|move|org|clip|fs[^p]|p\d)",
                                      ev.text))
            msg = (f"segment typeset at PlayRes {px}x{py} resampled to "
                   f"{bx}x{by}")
            if tagged:
                warn(f"{msg}; {tagged} event(s) use inline positioning "
                     f"and may render misplaced")
            else:
                print(f"    {msg}")
        remap = {}
        for name, sty in piece_styles.items():
            if name not in styles:
                styles[name] = sty
            elif not styles_equal(styles[name], sty):
                alias, n = name, 2
                while alias in styles and not styles_equal(styles[alias],
                                                           sty):
                    alias = f"{name}#{n}"
                    n += 1
                styles[alias] = sty
                if alias != name:
                    remap[name] = alias
        for ev in in_span:
            ne = ev.copy()
            ne.start = ev.start + shift
            ne.end = min(ev.end, s1) + shift
            if ne.style in remap:
                ne.style = remap[ne.style]
            events.append(ne)
    merged.styles = styles
    merged.events = sorted(events, key=lambda e: (e.start, e.end))
    merged.save(str(out_path), format_=out_format)


def match_track(canon_track, canon_pos, source):
    """Find the source track corresponding to one of the main file's.

    Exact match on language and name first, then the track in the same
    position among tracks of the same type.
    """
    cp = canon_track["properties"]
    pool = [t for t in source.info["tracks"]
            if t["type"] == canon_track["type"]]
    for t in pool:
        tp = t["properties"]
        if (tp.get("language") == cp.get("language")
                and tp.get("track_name") == cp.get("track_name")):
            return t
    if canon_pos < len(pool):
        # A single candidate is unambiguous; warn only when the
        # positional pick had alternatives.
        if len(pool) > 1:
            warn(f"no exact {canon_track['type']} track match in "
                 f"{source.path.name}, using the track in the same "
                 f"position")
        return pool[canon_pos]
    return None


def lossless_encoder(track):
    """ffmpeg encoder that re-encodes the track's codec losslessly.

    Codec ids per the Matroska codec mappings registry:
    https://www.matroska.org/technical/codec_specs.html
    Only lossless formats are mapped, and PCM only at depths ffmpeg
    encodes natively. Returns None otherwise; those tracks are stream
    copied per span.
    """
    p = track["properties"]
    codec = p.get("codec_id", "")
    bits = p.get("audio_bits_per_sample")
    if codec in ("A_PCM/INT/LIT", "A_PCM/INT/BIG"):
        if bits not in (16, 24, 32):
            return None
        return f"pcm_s{bits}{'le' if codec.endswith('LIT') else 'be'}"
    if codec == "A_PCM/FLOAT/IEEE":
        return {32: "pcm_f32le", 64: "pcm_f64le"}.get(bits)
    return {
        "A_FLAC": "flac",
        "A_ALAC": "alac",
        "A_TTA1": "tta",
        "A_WAVPACK4": "wavpack",
    }.get(codec)


def header_opts(props, tid):
    """mkvmerge options mirroring a track's header fields onto track tid."""
    lang = props.get("language_ietf") or props.get("language") or "und"
    opts = ["--language", f"{tid}:{lang}",
            "--track-name", f"{tid}:{props.get('track_name') or ''}"]
    for key, opt in FLAG_OPTIONS.items():
        if key in props:
            opts += [opt, f"{tid}:{'yes' if props[key] else 'no'}"]
    return opts


def chapter_name(mark):
    return (mark if isinstance(mark, str)
            else mark.findtext("ChapterDisplay/ChapterString") or "")


def build(main_path, outdir, edition_index=None, verify=True,
          keep_temp=False):
    main = Source(main_path)
    uid_map = scan_directory(main.path.parent)
    if main.uid and main.uid not in uid_map:
        uid_map[main.uid] = main

    spans = build_ordered_timeline(main, uid_map, edition_index)
    mechanism = "ordered chapters"
    if spans is None:
        spans = build_hardlink_timeline(main, uid_map)
        mechanism = "hard linking"
    if spans is None:
        print(f"  {main.path.name}: not linked, skipping")
        return None
    if all(s.source is main and s.start == 0 and s.end >= main.duration
           for s in spans) and len(spans) == 1:
        print(f"  {main.path.name}: timeline equals the file itself, skipping")
        return None

    print(f"  {main.path.name}: {mechanism}, {len(spans)} span(s)")
    for sp in spans:
        print(f"    {sp.source.path.name}  {fmt_short(sp.start)} -> "
              f"{fmt_short(sp.end)}")

    tmp = Path(tempfile.mkdtemp(prefix="mkvunlink-", dir=outdir))
    try:
        # Bitmap subtitle tracks (PGS/VobSub) cannot be merged as text;
        # they stay inside the parts and are appended by mkvmerge, which
        # requires every span's source to carry a matching track.
        bitmap_keep = {}          # source path -> [track ids]
        text_subs = []            # (position among sub tracks, track)
        for pos, canon in enumerate(main.sub_tracks):
            codec = canon["properties"].get("codec_id", "")
            if codec in ("S_HDMV/PGS", "S_VOBSUB"):
                matches = {}
                for src in dict.fromkeys(s.source for s in spans):
                    t = (canon if src is main
                         else match_track(canon, pos, src))
                    if t is None:
                        break
                    matches[src.path] = t["id"]
                else:
                    for path, tid in matches.items():
                        bitmap_keep.setdefault(path, []).append(tid)
                    continue
                warn(f"bitmap subtitle track "
                     f"{canon['properties'].get('track_name') or canon['id']}"
                     f" missing from a linked segment, track dropped")
            else:
                text_subs.append((pos, canon))

        # Cut each span. Text subtitles are rebuilt separately; audio
        # codecs mkvmerge cannot split or append are excluded here and
        # rebuilt from the sources.
        audio_tracks = [t for t in main.info["tracks"] if t["type"] == "audio"]
        rebuild = any(t["properties"].get("codec_id") in KNOWN_BAD_AUDIO
                      for t in audio_tracks)

        def cut_parts(no_audio):
            parts = []
            for i, sp in enumerate(spans):
                part = tmp / f"part{i}.mkv"
                keep = bitmap_keep.get(sp.source.path)
                cmd = ["mkvmerge", "-o", str(part), "--no-chapters",
                       "--no-attachments", "--no-global-tags"]
                cmd += (["--subtitle-tracks", ",".join(map(str, keep))]
                        if keep else ["--no-subtitles"])
                if no_audio:
                    cmd.append("--no-audio")
                if not (sp.start == 0 and sp.end >= sp.source.duration):
                    cmd += ["--split",
                            f"parts:{fmt_ts(sp.start)}-{fmt_ts(sp.end)}"]
                cmd.append(str(sp.source.path))
                run(cmd)
                actual = identify(part)["container"]["properties"]["duration"]
                parts.append((part, actual))
            return parts

        # Failures are not diagnosed by error message: the audio rebuild
        # is lossless and its output is verified, so any split failure
        # escalates to it, and if that fails too the original error is
        # the one reported.
        try:
            parts = cut_parts(rebuild)
        except RuntimeError as first:
            if rebuild:
                raise
            print("    mkvmerge could not split the parts, retrying with "
                  "the audio rebuild")
            rebuild = True
            try:
                parts = cut_parts(True)
            except RuntimeError:
                raise first

        # Chapter positions accumulate the measured part durations; the
        # video is copied 1:1, so marks keep their offsets within the
        # span.
        chapters = []
        vpos = 0
        for sp, (part, actual) in zip(spans, parts):
            for off, mark in sp.marks:
                chapters.append((vpos + min(off, actual), mark))
            vpos += actual
        total = vpos

        # ChapterDisplay elements are copied from the source atoms
        # verbatim, keeping names in every language.
        ch_xml = tmp / "chapters.xml"
        ed = ET.Element("EditionEntry")
        ET.SubElement(ed, "EditionFlagDefault").text = "1"
        for i, (start, mark) in enumerate(chapters):
            end = chapters[i + 1][0] if i + 1 < len(chapters) else total
            atom = ET.SubElement(ed, "ChapterAtom")
            ET.SubElement(atom, "ChapterTimeStart").text = fmt_ts(start)
            ET.SubElement(atom, "ChapterTimeEnd").text = fmt_ts(end)
            if isinstance(mark, str):
                disp = ET.SubElement(atom, "ChapterDisplay")
                ET.SubElement(disp, "ChapterString").text = mark
            else:
                for disp in mark.findall("ChapterDisplay"):
                    atom.append(copy.deepcopy(disp))
        root = ET.Element("Chapters")
        root.append(ed)
        ET.ElementTree(root).write(ch_xml, encoding="UTF-8",
                                   xml_declaration=True)

        # Global tags are copied from the main file. Track tags are not:
        # they reference track UIDs that do not survive the remux, and
        # mkvmerge regenerates the statistics tags itself.
        tags_xml = None
        tags_out = run(["mkvextract", "tags", str(main.path)])
        if tags_out.strip():
            troot = ET.fromstring(tags_out)
            for tag in list(troot):
                targets = tag.find("Targets")
                if targets is not None and targets.find("TagTrackUID") \
                        is not None:
                    troot.remove(tag)
            if len(troot):
                tags_xml = tmp / "tags.xml"
                ET.ElementTree(troot).write(tags_xml, encoding="UTF-8",
                                            xml_declaration=True)

        # Merge text subtitle tracks along the joined timeline.
        sub_args = []
        for pos, canon in text_subs:
            codec = canon["properties"].get("codec_id", "")
            if "ASS" in codec or "SSA" in codec:
                fmt = "ass"
            elif "UTF8" in codec or "SRT" in codec:
                fmt = "srt"
            elif "WEBVTT" in codec:
                fmt = "srt"
                warn("WebVTT track remerged as SRT; VTT styling is dropped")
            else:
                warn(f"subtitle codec {codec} not supported, track dropped")
                continue
            pieces = []
            base_index = 0
            vpos = 0
            for sp, (part, actual) in zip(spans, parts):
                t = (canon if sp.source is main
                     else match_track(canon, pos, sp.source))
                if t is not None:
                    if sp.source is main:
                        base_index = len(pieces)
                    raw = tmp / f"s{canon['id']}_{sp.source.uid[:8]}.dat"
                    if not raw.exists():
                        run(["mkvextract", "tracks", str(sp.source.path),
                             f"{t['id']}:{raw}"])
                    subs = pysubs2.load(str(raw), encoding="utf-8-sig")
                    pieces.append((subs, sp.start, sp.end, vpos))
                vpos += actual
            if not pieces:
                continue
            merged = tmp / f"sub{canon['id']}.{fmt}"
            merge_subs(pieces, merged, fmt, base_index)
            sub_args += header_opts(canon["properties"], 0) + [str(merged)]

        # Attachments are deduplicated by name and size across all
        # sources; a name collision with different content gets a
        # disambiguated extract path.
        seen = set()
        used_names = set()
        attach_args = []
        adir = tmp / "attach"
        adir.mkdir()
        for sp in dict.fromkeys(s.source for s in spans):
            specs = []
            for att in sp.attachments:
                key = (att["file_name"], att["size"])
                if key in seen:
                    continue
                seen.add(key)
                name = att["file_name"]
                if name in used_names:
                    name = f"{att['id']}_{name}"
                used_names.add(name)
                specs.append((att, adir / name))
            if specs:
                run(["mkvextract", "attachments", str(sp.path)]
                    + [f"{att['id']}:{p}" for att, p in specs])
                for att, p in specs:
                    if att.get("content_type"):
                        attach_args += ["--attachment-mime-type",
                                        att["content_type"]]
                    if att.get("description"):
                        attach_args += ["--attachment-description",
                                        att["description"]]
                    attach_args += ["--attachment-name", att["file_name"],
                                    "--attach-file", str(p)]

        def sample_trim_graph(j, sr):
            """ffmpeg inputs and filter graph cutting audio track j to
            the spans. Trimming is by sample index; second-based bounds
            lose the final audio frame to Matroska ms timestamp
            rounding."""
            inputs = []
            fc = []
            for k, sp in enumerate(spans):
                inputs += ["-i", str(sp.source.path)]
                s0 = round(sp.start * sr / NS_PER_S)
                s1 = round(sp.end * sr / NS_PER_S)
                fc.append(f"[{k}:a:{j}]atrim=start_sample={s0}"
                          f":end_sample={s1},asetpts=PTS-STARTPTS[p{k}]")
            graph = (";".join(fc) + ";"
                     + "".join(f"[p{k}]" for k in range(len(spans)))
                     + f"concat=n={len(spans)}:v=0:a=1[out]")
            return inputs, graph

        def sample_rate(t):
            sr = t["properties"].get("audio_sampling_frequency")
            if not sr:
                raise RuntimeError(
                    f"audio track {t['id']} reports no sampling frequency; "
                    f"cannot cut it sample-accurately")
            return sr

        def rebuild_audio():
            args = []
            for j, t in enumerate(audio_tracks):
                afile = tmp / f"audio{j}.mka"
                enc = lossless_encoder(t)
                codec = t["properties"].get("codec_id", "")
                if enc:
                    print(f"    audio track {j} ({codec}): re-encoding "
                          f"losslessly with {enc}")
                elif codec.startswith("A_PCM"):
                    bits = t["properties"].get("audio_bits_per_sample")
                    print(f"    audio track {j} ({codec}): bit depth "
                          f"{bits or 'unknown'} has no native ffmpeg "
                          f"encoder, stream copying per span")
                else:
                    print(f"    audio track {j} ({codec}): stream copying "
                          f"per span")
                if enc:
                    inputs, graph = sample_trim_graph(j, sample_rate(t))
                    run(["ffmpeg", "-y", "-v", "error"] + inputs
                        + ["-filter_complex", graph, "-map", "[out]",
                           "-c:a", enc, str(afile)], ok_codes=(0,))
                else:
                    clist = tmp / f"audio{j}.txt"
                    pieces = []
                    for k, sp in enumerate(spans):
                        piece = tmp / f"a{j}p{k}.mka"
                        run(["ffmpeg", "-y", "-v", "error",
                             "-ss", f"{sp.start / NS_PER_S:.6f}",
                             "-to", f"{sp.end / NS_PER_S:.6f}",
                             "-i", str(sp.source.path),
                             "-map", f"0:a:{j}", "-c", "copy", str(piece)],
                            ok_codes=(0,))
                        pieces.append(piece)
                    clist.write_text(
                        "\n".join(f"file '{str(p).replace(chr(92), '/')}'"
                                  for p in pieces) + "\n", encoding="utf-8")
                    run(["ffmpeg", "-y", "-v", "error", "-f", "concat",
                         "-safe", "0", "-i", str(clist), "-map", "0:a",
                         "-c", "copy", str(afile)], ok_codes=(0,))
                args += header_opts(t["properties"], 0) + [str(afile)]
            return args

        # mkvmerge takes the output track headers from the first appended
        # file, and the first span's source is not necessarily the main
        # file; mirror the main file's headers onto the first part.
        def first_part_opts():
            if spans[0].source is main:
                return []
            by_type = {}
            for t in main.info["tracks"]:
                by_type.setdefault(t["type"], []).append(t)
            opts = []
            counts = {}
            for t in identify(parts[0][0])["tracks"]:
                pos = counts.get(t["type"], 0)
                counts[t["type"]] = pos + 1
                pool = by_type.get(t["type"], [])
                if pos < len(pool):
                    opts += header_opts(pool[pos]["properties"], t["id"])
            return opts

        def assemble(out_path, part_opts, audio_args):
            title = main.info["container"]["properties"].get("title", "")
            cmd = (["mkvmerge", "-o", str(out_path), "--title", title]
                   + attach_args)
            if tags_xml:
                cmd += ["--global-tags", str(tags_xml)]
            first_opts = first_part_opts()
            for i, (part, _) in enumerate(parts):
                if i:
                    cmd.append("+")
                cmd += part_opts + (first_opts if i == 0 else []) + [str(part)]
            cmd += audio_args + sub_args
            run(cmd)

        out_path = Path(outdir) / main.path.name
        rebuilt = rebuild
        if rebuild:
            assemble(out_path, [], rebuild_audio())
        else:
            try:
                assemble(out_path, [], [])
            except RuntimeError as first:
                print("    mkvmerge could not append the parts, retrying "
                      "with the audio rebuild")
                rebuilt = True
                try:
                    assemble(out_path, ["--no-audio"], rebuild_audio())
                except RuntimeError:
                    raise first

        # A --chapters given to the append is duplicated once per
        # appended file; setting them afterwards writes one edition.
        run(["mkvpropedit", str(out_path), "--chapters", str(ch_xml)])

        # Re-encoded audio is checked against the sources: the decoded
        # PCM of the output track must equal the decoded PCM of the
        # trimmed, concatenated source spans.
        if rebuilt and verify:
            for j, t in enumerate(audio_tracks):
                if not lossless_encoder(t):
                    continue     # stream copied per span
                inputs, graph = sample_trim_graph(j, sample_rate(t))
                ref = run(["ffmpeg", "-v", "error"] + inputs
                          + ["-filter_complex", graph, "-map", "[out]",
                             "-f", "md5", "-"], ok_codes=(0,)).strip()
                got = run(["ffmpeg", "-v", "error", "-i", str(out_path),
                           "-map", f"0:a:{j}", "-f", "md5", "-"],
                          ok_codes=(0,)).strip()
                if ref == got:
                    print("    audio track " + str(j) + ": "
                          + paint("32", "decoded checksum matches the "
                                        "sources"))
                else:
                    error(f"audio track {j} checksum mismatch "
                          f"({ref} vs {got})")

        got = identify(out_path)["container"]["properties"]["duration"]
        drift = abs(got - total) / NS_PER_S
        print(f"    -> {out_path.name}  {fmt_short(got)} "
              f"(expected {fmt_short(total)}, drift {drift:.3f}s)")
        for start, mark in chapters:
            print(f"       {fmt_short(start):>10}  {chapter_name(mark)}")
        if drift > 2:
            warn("duration drift above 2 s, please inspect")
        return out_path
    finally:
        if keep_temp:
            print(f"    temp kept: {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


def main():
    missing = [t for t in ("mkvmerge", "mkvextract", "mkvpropedit", "ffmpeg")
               if shutil.which(t) is None]
    if missing:
        sys.exit(f"error: required tool(s) not on PATH: {', '.join(missing)}"
                 " - install MKVToolNix / FFmpeg first")
    ver = subprocess.run(["mkvmerge", "-V"], capture_output=True,
                         text=True).stdout
    m = re.search(r"v(\d+)", ver)
    if m and int(m.group(1)) < 52:
        warn("mkvmerge is older than v52; some track flag options are "
             "unavailable and runs may fail")

    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("inputs", nargs="+",
                    help="mkv file(s) or a directory of them")
    ap.add_argument("--outdir",
                    help="output directory (default: an 'unlinked' folder "
                         "next to each input)")
    ap.add_argument("--edition", type=int, metavar="N",
                    help="1-based edition to flatten when the file has "
                         "several (default: the edition mpv would play)")
    ap.add_argument("--no-verify", action="store_true",
                    help="skip the decoded-checksum check of re-encoded "
                         "audio tracks")
    ap.add_argument("--keep-temp", action="store_true",
                    help="keep the working directory for inspection")
    ap.add_argument("--version", action="version",
                    version=f"mkvunlink {__version__}")
    args = ap.parse_args()

    files = []
    for item in args.inputs:
        p = Path(item)
        if p.is_dir():
            files += sorted(f for f in p.iterdir()
                            if f.is_file() and f.suffix.lower() == ".mkv")
        else:
            files.append(p)

    failed = 0
    for f in files:
        outdir = Path(args.outdir) if args.outdir else f.parent / "unlinked"
        outdir.mkdir(parents=True, exist_ok=True)
        try:
            build(f, outdir, edition_index=args.edition,
                  verify=not args.no_verify, keep_temp=args.keep_temp)
        except Exception as e:
            failed += 1
            print(paint("31", f"  error: {f.name}: {e}"))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
