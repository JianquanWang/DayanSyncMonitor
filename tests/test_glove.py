import csv
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from glove import BACK_CHANNELS, PALM_CHANNELS, GloveClockError, is_glovestudio_csv, load_glovestudio_tracks


def write_export(path, rows, *, drop=(), extra=()):
    columns = ["timestamp_s", "sequence", "handedness", "status", "input_stage"] + BACK_CHANNELS + PALM_CHANNELS + ["frame_number", "timestamp_unix_s", "simulation", "back_channel_mapping", "wire_protocol_version", "device_timestamp_ns", "device_time_quality", "host_time_sync_json"]
    columns = [name for name in columns if name not in drop] + list(extra)
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for index, override in enumerate(rows):
            row = {name: i for i, name in enumerate(BACK_CHANNELS + PALM_CHANNELS)}
            row.update(timestamp_s=f"{100 + index / 100:.9f}", handedness="2", frame_number=index + 1,
                       timestamp_unix_s=f"1796190447.{index*10000:06d}", simulation=0,
                       device_timestamp_ns=1796190447000000001 + index * 10_000_000,
                       device_time_quality=1, host_time_sync_json=json.dumps({"valid": True}),
                       back_channel_mapping="2026-10-18-right-back-reversed")
            row.update(override)
            writer.writerow({name: row.get(name, "") for name in columns})
    return columns


def test_real_header_shape_device_acquisition_default_and_channels_unchanged(tmp_path):
    path = tmp_path / "glove.csv"
    columns = write_export(path, [{}, {}])
    assert is_glovestudio_csv(columns)
    result = load_glovestudio_tracks(path)
    back, palm = result.tracks
    assert result.timestamp_column == "device_timestamp_ns"
    assert back.timestamps_us == [1796190447000000, 1796190447010000]
    assert back.kind == "glove_back" and palm.kind == "glove_palm"
    assert len(back.numeric_columns) == 12 and len(palm.numeric_columns) == 210
    assert back.rows[0]["sensor_0"] == "0"  # No second right-hand reversal.
    assert palm.rows[0]["palm_209"] == "221"
    assert back.sample_ids == ["1", "2"]
    assert back.metadata["clock_source"] == "unix_device_acquisition"
    assert palm.metadata["grid_shape"] == [15, 14]
    assert any("纳秒" in message for message in result.warnings)


def test_legacy_and_invalid_host_sync_fall_back_entirely_to_host_receive(tmp_path):
    path = tmp_path / "old.csv"
    write_export(path, [{}, {"host_time_sync_json": '{"valid":false}'}])
    result = load_glovestudio_tracks(path)
    assert result.timestamp_column == "timestamp_unix_s"
    assert result.tracks[0].metadata["clock_source"] == "unix_host_receive"
    assert result.tracks[0].timestamps_us == [1796190447000000, 1796190447010000]
    write_export(path, [{"device_timestamp_ns": 0, "device_time_quality": 0}])
    assert load_glovestudio_tracks(path).timestamp_column == "timestamp_unix_s"


def test_explicit_device_preserves_source_and_excludes_invalid_rows(tmp_path):
    path = tmp_path / "device.csv"
    write_export(path, [{"host_time_sync_json": "{}"}, {"device_time_quality": 2}])
    result = load_glovestudio_tracks(path, clock="device")
    assert result.timestamp_column == "device_timestamp_ns"
    assert result.skipped_rows == 1
    assert len(result.tracks[0]) == 1
    assert any("不能据此声称" in warning for warning in result.warnings)


def test_monotonic_never_implicitly_treated_as_unix_and_anchor_is_exact(tmp_path):
    path = tmp_path / "monotonic.csv"
    write_export(path, [{}, {}], drop=("timestamp_unix_s", "device_timestamp_ns", "device_time_quality", "host_time_sync_json"))
    with pytest.raises(GloveClockError) as error:
        load_glovestudio_tracks(path)
    assert error.value.needs_anchor
    result = load_glovestudio_tracks(path, anchor_unix_us=1796190447010001, anchor_sample_index=1)
    assert result.tracks[0].timestamps_us == [1796190447000001, 1796190447010001]
    assert result.tracks[0].metadata["clock_source"] == "manual_monotonic_anchor"


def test_auto_never_promotes_quality_one_without_host_state_to_confirmed_time(tmp_path):
    path = tmp_path / "unconfirmed.csv"
    write_export(path, [{"host_time_sync_json": "{}"}], drop=("timestamp_unix_s",))
    with pytest.raises(GloveClockError) as error:
        load_glovestudio_tracks(path)
    assert error.value.needs_anchor
    anchored = load_glovestudio_tracks(path, anchor_unix_us=1796190447000000)
    assert anchored.tracks[0].metadata["clock_source"] == "manual_monotonic_anchor"
    explicit = load_glovestudio_tracks(path, clock="device")
    assert explicit.tracks[0].metadata["host_sync_valid_rows"] == 0
    assert any("不能据此声称" in warning for warning in explicit.warnings)


def test_auto_without_any_host_clock_requires_explicit_device_selection(tmp_path):
    path = tmp_path / "device_only.csv"
    write_export(path, [{"host_time_sync_json": "{}"}], drop=("timestamp_unix_s", "timestamp_s"))
    with pytest.raises(GloveClockError, match="显式选择"):
        load_glovestudio_tracks(path)
    assert len(load_glovestudio_tracks(path, clock="device").tracks) == 2


def test_each_hand_is_its_own_back_and_palm_track(tmp_path):
    path = tmp_path / "both.csv"
    write_export(path, [{"handedness": 1}, {"handedness": 2}])
    result = load_glovestudio_tracks(path)
    assert len(result.tracks) == 4
    assert "左手" in result.tracks[0].name
    assert "右手" in result.tracks[2].name
    assert result.tracks[2].sample_ids == ["2"]


def test_simulated_rows_and_sorted_device_time_are_disclosed(tmp_path):
    path = tmp_path / "sim.csv"
    write_export(path, [{"device_timestamp_ns": 1796190447020000000, "simulation": 1}, {"device_timestamp_ns": 1796190447010000000}])
    result = load_glovestudio_tracks(path)
    assert result.sorted_rows == 2
    assert result.tracks[0].sample_ids == ["2", "1"]
    assert result.tracks[0].metadata["simulation"]
    assert any("模拟" in message for message in result.warnings)


def test_host_prefers_complete_integer_receive_time_and_keeps_flags_and_raw_channels(tmp_path):
    path = tmp_path/'modern.csv'
    base = 1796190447000000000
    write_export(path, [
        dict(device_timestamp_ns=0, device_time_quality=0, host_receive_utc_ns=base+500,
             host_receive_reliable='0', host_receive_clock_jumped='0'),
        dict(device_timestamp_ns=0, device_time_quality=0, host_receive_utc_ns=base+1500,
             host_receive_reliable='1', host_receive_clock_jumped='0'),
        dict(device_timestamp_ns=0, device_time_quality=0, host_receive_utc_ns=base+1500,
             host_receive_reliable='1', host_receive_clock_jumped='1'),
    ], extra=('host_receive_utc_ns','host_receive_reliable','host_receive_clock_jumped'))
    for clock in ('auto','host'):
        result = load_glovestudio_tracks(path,clock=clock)
        back,palm = result.tracks
        assert result.timestamp_column == 'host_receive_utc_ns'
        assert back.timestamps_us == [base//1000, base//1000+2, base//1000+2]
        assert back.rows[0]['host_receive_utc_ns'] == str(base+500)
        assert back.rows[0]['device_timestamp_ns'] == '0'
        assert back.rows[0]['sensor_0'] == '0' and palm.rows[0]['palm_209'] == '221'
        assert result.skipped_rows == 0
        assert back.metadata['host_receive_unreliable_rows'] == 1
        assert back.metadata['host_receive_clock_jumped_rows'] == 1
        assert back.metadata['playback_only']
        assert back.metadata['clock_source'] == 'unix_host_serial_receive'
        assert any('不检验' in warning for warning in result.warnings)


def test_one_missing_receive_stamp_falls_back_whole_file_without_hybrid_axis(tmp_path):
    path = tmp_path/'incomplete.csv'
    write_export(path, [dict(device_time_quality=0,host_receive_utc_ns=1796190555000000000),
                        dict(device_time_quality=0,host_receive_utc_ns='')], extra=('host_receive_utc_ns',))
    result = load_glovestudio_tracks(path,clock='host')
    assert result.timestamp_column == 'timestamp_unix_s'
    assert result.tracks[0].timestamps_us == [1796190447000000,1796190447010000]
    assert not result.tracks[0].metadata['host_receive_usable_whole_file']
    assert any('不逐行混用' in warning for warning in result.warnings)


def test_host_receive_without_legacy_wall_time_is_usable_but_device_rule_stays_strict(tmp_path):
    path = tmp_path/'receive_only.csv'
    write_export(path,[dict(device_timestamp_ns=0,device_time_quality=0,
                            host_receive_utc_ns=1796190447000000100)],
                 drop=('timestamp_unix_s','timestamp_s'),extra=('host_receive_utc_ns',))
    assert load_glovestudio_tracks(path).timestamp_column == 'host_receive_utc_ns'
    with pytest.raises(GloveClockError,match='没有 quality=1'):
        load_glovestudio_tracks(path,clock='device')


def test_valid_device_clock_remains_auto_first_choice_when_receive_is_available(tmp_path):
    path = tmp_path/'both.csv'
    write_export(path,[dict(host_receive_utc_ns=1796190447111111100)],extra=('host_receive_utc_ns',))
    assert load_glovestudio_tracks(path).timestamp_column == 'device_timestamp_ns'
    assert load_glovestudio_tracks(path,clock='host').timestamp_column == 'host_receive_utc_ns'
