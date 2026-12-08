import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from timeline import SyncSession, Track, format_unix_us, load_csv_tracks, timestamp_to_us


def test_exact_epoch_conversion_and_format():
    assert timestamp_to_us("1796190447.853257", "s") == 1796190447853257
    assert timestamp_to_us("1796190447853257", "us") == 1796190447853257
    assert timestamp_to_us("1796190447853257000", "ns") == 1796190447853257
    assert timestamp_to_us("1796190447853.257", "ms") == 1796190447853257
    assert format_unix_us(1796190447853257) == "2026-12-02 13:47:27.853257+08:00"
    with pytest.raises(ValueError):
        timestamp_to_us("NaN", "s")


def test_nearest_ties_duplicate_stability_and_delta():
    base = 1796190447853256
    track = Track("100Hz", [base, base + 10_000, base + 10_000, base + 20_000], sample_ids=["a", "b", "c", "d"])
    assert track.nearest(base + 5_000).index == 0
    assert track.nearest(base + 10_000).sample_id == "b"
    assert track.nearest(base + 15_001).delta_us == 4_999
    assert track.nearest(base - 100).in_range is False
    assert track.nearest(base + 30_000).index == 3
    empty = Track("empty", [])
    assert empty.nearest(base) is None


def test_explicit_offset_and_device_frame_seek():
    a = Track("camera", [1_000_000, 1_033_333])
    b = Track("glove", [999_000, 1_009_000], offset_us=1_000)
    session = SyncSession([a, b])
    assert session.bounds_us == (1_000_000, 1_033_333)
    assert session.seek_sample(1, 1) == 1_010_000
    match = b.nearest(1_010_000)
    assert match.raw_us == 1_009_000
    assert match.aligned_us == 1_010_000
    assert match.delta_us == 0
    with pytest.raises(IndexError):
        session.seek_sample(1, 2)


def test_playback_advance_preserves_integer_time_and_clamps_at_end():
    session = SyncSession([Track("camera", [1_000_000, 2_000_000])])
    assert session.advance(1_000_000, 50_000) == 1_050_000
    assert session.advance(1_033_333, 0) == 1_033_333
    assert session.advance(1_050_000, 50_000) == 1_100_000
    assert session.advance(1_990_000, 50_000) == 2_000_000
    with pytest.raises(ValueError):
        session.advance(1_000_000, -1)


def test_csv_split_stable_sort_invalid_count_and_duplicate_ids(tmp_path):
    path = tmp_path / "imu.csv"
    path.write_text("frame_index,sample_type,pts_us,x,y,z\n3,gyro,1796190447020000,3,4,5\n1,gyro,1796190447000000,1,2,3\n2,gyro,1796190447000000,2,3,4\n4,acc,1796190447010000,7,8,9\n5,acc,,7,8,9\n6,acc,wrong,7,8,9\n")
    result = load_csv_tracks(path)
    assert result.timestamp_column == "pts_us"
    assert result.unit == "us"
    assert result.skipped_rows == 2
    assert result.sorted_rows == 3
    assert len(result.tracks) == 2
    gyro, acc = result.tracks
    assert gyro.sample_ids == ["1", "2", "3"]
    assert gyro.rows[1]["x"] == "2"
    assert gyro.numeric_columns == ["x", "y", "z"]
    assert acc.timestamps_us == [1796190447010000]
    assert gyro.nearest(1796190447000000).sample_id == "1"


def test_csv_manual_timestamp_column_units_and_tsv(tmp_path):
    path = tmp_path / "tactile.tsv"
    path.write_text("id\tdevice_clock\tc0\tc1\nA\t1796190447.000001\t12\t13\nB\t1796190447.010001\t14\t15\n")
    result = load_csv_tracks(path, timestamp_column="device_clock", unit="s", split_column=None)
    track = result.tracks[0]
    assert track.timestamps_us == [1796190447000001, 1796190447010001]
    assert track.numeric_columns == ["c0", "c1"]
    assert track.sample_ids == ["A", "B"]
    assert track.rows[1]["device_clock"] == "1796190447.010001"


def test_csv_nanosecond_rounding_is_disclosed(tmp_path):
    path = tmp_path / "clock.csv"
    path.write_text("timestamp_ns,x\n1796190447000001001,5\n")
    result = load_csv_tracks(path)
    assert result.tracks[0].timestamps_us == [1796190447000001]
    assert any("舍入" in message for message in result.warnings)


def test_track_unsorted_input_reorders_data_together():
    track = Track("sensor", [30, 10, 20], [{"x": 3}, {"x": 1}, {"x": 2}], ["c", "a", "b"])
    assert track.timestamps_us == [10, 20, 30]
    assert track.rows[0] == {"x": 1}
    assert track.sample_ids == ["a", "b", "c"]
