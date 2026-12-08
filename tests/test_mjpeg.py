from pathlib import Path
import json
import struct
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mjpeg import IndexCancelled, MjpegSource, parse_yctc


BASE = 1_796_190_447_853_256


def segment(marker, payload):
    return b"\xff" + bytes([marker]) + struct.pack(">H", len(payload)+2) + payload


def yctc(timestamp, extension=b"", version=3):
    body = bytearray(88 + len(extension))
    body[:4] = b"YCTC"
    struct.pack_into("<HH", body, 4, version, len(body))
    for offset in (8,16,40,48,72):
        struct.pack_into("<Q", body, offset, timestamp + (20 if offset==48 else 0))
    struct.pack_into("<I", body, 56, 42)
    body[88:] = extension
    return bytes(body)


def jpeg(timestamp=None, extension=b"", entropy=None, second_scan=False):
    app = segment(0xEF, yctc(timestamp, extension)) if timestamp is not None else b""
    scan = segment(0xDA,b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00")
    entropy = entropy if entropy is not None else b"\x12\x34\x56"
    more = segment(0xC4,b"abc") + scan + b"\x56\x78" if second_scan else b""
    return b"\xff\xd8" + segment(0xE0,b"JFIF\x00") + app + scan + entropy + more + b"\xff\xd9"


def source_file(tmp_path, data):
    path = tmp_path / "capture.mjpeg"
    path.write_bytes(data)
    return path


def test_real_metadata_variable_size_and_entropy_stuffing(tmp_path):
    first = jpeg(BASE, extension=b"\x00"*140,
                 entropy=b"a\xff\x00\xd9b\xff\xd0c\xff\xff\xd7d",second_scan=True)
    second = jpeg(BASE+33_333)
    progress = []
    with MjpegSource(source_file(tmp_path,first+second),progress=progress.append) as source:
        assert len(source.frames)==2
        assert source.frames[0].offset==0
        assert source.frames[1].offset==len(first)
        assert source.frames[0].metadata["user_data_seq"]==42
        assert source.frames[0].metadata["yctc_payload_length"]==228
        assert source.timestamps_us==[BASE,BASE+33_333]
        assert source.read_jpeg(0)==first
        assert source.read_jpeg(1)==second
        assert source.has_unix_timestamps
        assert source.missing_count==0
        assert not source.errors
    assert progress[-1]==100
    with pytest.raises(ValueError,match="closed"):
        source.read_jpeg(0)


def test_missing_timestamp_interpolated_without_inventing_raw_values(tmp_path):
    path = source_file(tmp_path,jpeg()+jpeg(BASE)+jpeg()+jpeg(BASE+66_666)+jpeg())
    with MjpegSource(path) as source:
        assert source.timestamps_us==[BASE-33_333,BASE,BASE+33_333,BASE+66_666,BASE+99_999]
        assert source.missing_count==3
        assert source.frames[2].timestamp_us is None
        assert source.frames[2].estimated_timestamp_us==BASE+33_333
        assert source.frames[2].timestamp_is_estimated
        assert source.frames[1].estimated_timestamp_us is None
        source.set_timestamp_field("right_exposure_start_pts_us")
        assert source.timestamps_us[2]==BASE+33_333+20
        assert source.frames[2].timestamp_us is None


def test_unstamped_file_has_only_relative_fps_timeline(tmp_path):
    with MjpegSource(source_file(tmp_path,jpeg()*3)) as source:
        assert source.timestamps_us==[0,33_333,66_667]
        assert source.missing_count==3
        assert not source.has_unix_timestamps
        assert all(f.timestamp_us is None for f in source.frames)
        assert source.timing_warnings


def test_truncated_tail_keeps_complete_frames_and_reports_error(tmp_path):
    good = jpeg(BASE)
    truncated = jpeg(BASE+33_333)[:-2]
    with MjpegSource(source_file(tmp_path,good+truncated)) as source:
        assert len(source.frames)==1
        assert source.read_jpeg(0)==good
        assert any("truncated" in e for e in source.errors)


def test_bad_frame_can_recover_at_next_complete_jpeg(tmp_path):
    path = source_file(tmp_path,b"junk"+jpeg(BASE)[:-2]+jpeg(BASE+33_333))
    with MjpegSource(path) as source:
        assert len(source.frames)==1
        assert source.timestamps_us==[BASE+33_333]
        assert source.errors


def test_cache_invalidates_on_source_change_and_bad_json(tmp_path):
    path = source_file(tmp_path,jpeg(BASE))
    cache = tmp_path/"indexes"/"capture.json"
    with MjpegSource(path,cache_path=cache) as source:
        assert len(source.frames)==1
    saved = json.loads(cache.read_text())
    assert saved["source"]["size"]==path.stat().st_size
    with MjpegSource(path,cache_path=cache) as source:
        assert source.frames[0].timestamp_us==BASE
    path.write_bytes(path.read_bytes()+jpeg(BASE+33_333))
    with MjpegSource(path,cache_path=cache) as source:
        assert len(source.frames)==2
    cache.write_text("malformed JSON")
    with MjpegSource(path,cache_path=cache) as source:
        assert len(source.frames)==2


def test_unknown_version_and_invalid_header_size_not_guessed():
    assert parse_yctc(yctc(BASE,version=4))=={}
    assert parse_yctc(yctc(BASE)[:-1])=={}
    assert parse_yctc(b"other")=={}


def test_cancel_and_empty_or_incomplete_files(tmp_path):
    path=source_file(tmp_path,jpeg(BASE))
    with pytest.raises(IndexCancelled):
        MjpegSource(path,cancelled=lambda:True)
    path.write_bytes(b"")
    with pytest.raises(ValueError,match="empty"):
        MjpegSource(path)
    path.write_bytes(jpeg(BASE)[:-2])
    with pytest.raises(ValueError,match="No complete"):
        MjpegSource(path)


def test_clock_backwards_not_silently_corrected(tmp_path):
    with MjpegSource(source_file(tmp_path,jpeg(BASE+100)+jpeg(BASE))) as source:
        assert source.timestamps_us==[BASE+100,BASE]
        assert source.nonmonotonic_count==1
        assert source.timing_warnings
