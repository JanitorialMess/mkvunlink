import shutil
import subprocess

import pytest

import mkvunlink

pytestmark = pytest.mark.skipif(
    any(shutil.which(t) is None for t in ("mkvmerge", "mkvextract",
                                          "ffmpeg")),
    reason="mkvtoolnix and ffmpeg are required")

OP_UID = "aa" * 16
EP_UID = "bb" * 16

ORDERED_CHAPTERS = f"""<?xml version="1.0"?>
<Chapters><EditionEntry>
<EditionFlagOrdered>1</EditionFlagOrdered>
<EditionFlagDefault>1</EditionFlagDefault>
<ChapterAtom>
<ChapterTimeStart>00:00:00.000000000</ChapterTimeStart>
<ChapterTimeEnd>00:00:04.000000000</ChapterTimeEnd>
<ChapterSegmentUID format="hex">{OP_UID}</ChapterSegmentUID>
<ChapterDisplay><ChapterString>Opening</ChapterString></ChapterDisplay>
</ChapterAtom>
<ChapterAtom>
<ChapterTimeStart>00:00:00.000000000</ChapterTimeStart>
<ChapterTimeEnd>00:00:08.000000000</ChapterTimeEnd>
<ChapterDisplay><ChapterString>Episode</ChapterString></ChapterDisplay>
</ChapterAtom>
</EditionEntry></Chapters>
"""

SECOND_EDITION = """<ChapterAtom>
<ChapterTimeStart>00:00:00.000000000</ChapterTimeStart>
<ChapterTimeEnd>00:00:08.000000000</ChapterTimeEnd>
<ChapterDisplay><ChapterString>Episode only</ChapterString></ChapterDisplay>
</ChapterAtom>
"""


def run(cmd):
    subprocess.run(cmd, check=True, capture_output=True)


def generate(root, name, seconds, tone_hz):
    raw = root / f"{name}-raw.mkv"
    run(["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i",
         f"testsrc2=duration={seconds}:size=128x72:rate=24",
         "-f", "lavfi", "-i",
         f"sine=frequency={tone_hz}:duration={seconds}:sample_rate=48000",
         "-map", "0:v", "-map", "1:a", "-map", "1:a",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "24",
         "-pix_fmt", "yuv420p",
         "-c:a:0", "flac", "-c:a:1", "aac", str(raw)])
    return raw


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    root = tmp_path_factory.mktemp("media")
    op_raw = generate(root, "op", 4, 440)
    ep_raw = generate(root, "ep", 8, 880)

    (root / "op.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,000\nOP LINE\n", encoding="utf-8")
    (root / "ep.srt").write_text(
        "1\n00:00:02,000 --> 00:00:05,000\nEP LINE\n", encoding="utf-8")

    chapters = root / "chapters.xml"
    chapters.write_text(ORDERED_CHAPTERS, encoding="utf-8")
    two_editions = root / "two-editions.xml"
    two_editions.write_text(ORDERED_CHAPTERS.replace(
        "</EditionEntry></Chapters>",
        "</EditionEntry><EditionEntry><EditionFlagOrdered>1"
        "</EditionFlagOrdered>" + SECOND_EDITION
        + "</EditionEntry></Chapters>"), encoding="utf-8")

    op = root / "OP.mkv"
    ep = root / "Episode.mkv"
    multi = root / "TwoEditions.mkv"
    run(["mkvmerge", "-o", str(op), "--segment-uid", OP_UID,
         str(op_raw), "--language", "0:eng", str(root / "op.srt")])
    run(["mkvmerge", "-o", str(ep), "--segment-uid", EP_UID,
         "--chapters", str(chapters),
         str(ep_raw), "--language", "0:eng", str(root / "ep.srt")])
    run(["mkvmerge", "-o", str(multi), "--segment-uid", "cc" * 16,
         "--chapters", str(two_editions), str(ep_raw)])
    return root


def duration_s(path):
    info = mkvunlink.identify(path)
    return info["container"]["properties"]["duration"] / 1e9


def chapter_names(path):
    import xml.etree.ElementTree as ET
    out = subprocess.run(["mkvextract", "chapters", str(path)],
                         capture_output=True, text=True,
                         encoding="utf-8").stdout
    root = ET.fromstring(out)
    return [a.findtext("ChapterDisplay/ChapterString")
            for a in root.iter("ChapterAtom")]


def decoded_md5(args):
    return subprocess.run(["ffmpeg", "-v", "error"] + args
                          + ["-f", "md5", "-"],
                          capture_output=True, text=True).stdout.strip()


def test_flatten_ordered(media, tmp_path):
    out = mkvunlink.build(media / "Episode.mkv", tmp_path)
    assert out is not None
    assert abs(duration_s(out) - 12.0) < 0.1
    assert chapter_names(out) == ["Opening", "Episode"]


def test_flac_bit_exact(media, tmp_path):
    out = mkvunlink.build(media / "Episode.mkv", tmp_path)
    ref = decoded_md5(["-i", str(media / "OP.mkv"),
                       "-i", str(media / "Episode.mkv"),
                       "-filter_complex",
                       "[0:a:0][1:a:0]concat=n=2:v=0:a=1[o]",
                       "-map", "[o]"])
    got = decoded_md5(["-i", str(out), "-map", "0:a:0"])
    assert ref == got


def test_srt_shifted(media, tmp_path):
    out = mkvunlink.build(media / "Episode.mkv", tmp_path)
    srt = tmp_path / "out.srt"
    tracks = mkvunlink.identify(out)["tracks"]
    sub_id = next(t["id"] for t in tracks if t["type"] == "subtitles")
    run(["mkvextract", "tracks", str(out), f"{sub_id}:{srt}"])
    text = srt.read_text(encoding="utf-8-sig")
    assert "00:00:01,000 --> 00:00:03,000" in text      # OP cue unshifted
    assert "00:00:06,000 --> 00:00:09,000" in text      # EP cue +4 s
    assert "OP LINE" in text and "EP LINE" in text


def test_edition_selection(media, tmp_path):
    out = mkvunlink.build(media / "TwoEditions.mkv", tmp_path,
                          edition_index=2)
    assert abs(duration_s(out) - 8.0) < 0.1
    assert chapter_names(out) == ["Episode only"]
    with pytest.raises(RuntimeError, match="out of range"):
        mkvunlink.build(media / "TwoEditions.mkv", tmp_path,
                        edition_index=5)


def test_escalation_without_fast_path(media, tmp_path, monkeypatch):
    monkeypatch.setattr(mkvunlink, "KNOWN_BAD_AUDIO", set())
    out = mkvunlink.build(media / "Episode.mkv", tmp_path)
    assert abs(duration_s(out) - 12.0) < 0.1


def test_not_linked(media, tmp_path):
    assert mkvunlink.build(media / "OP.mkv", tmp_path) is None
