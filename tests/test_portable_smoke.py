"""The delivered smoke runner is self-contained and preserves its report."""
import json
import os

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')

import pytest
from portable_smoke import run_smoke


def test_self_contained_synthetic_runtime_smoke_and_report_no_overwrite(tmp_path):
    output=tmp_path/'验收 report.json'
    result=run_smoke(output)
    assert result['success'],result['errors']
    assert result['synthetic_only'] and not result['physical_accuracy_certified']
    assert json.loads(output.read_text(encoding='utf-8'))==result
    names={item['name'] for item in result['checks']}
    assert {'mjpeg_decode_pause_zoom_and_sensor_tracks','one_click_glove_and_native_qpc',
            'zero_device_time','stale_clock_log','missing_clock_log','invalid_camera_probe_rejected',
            'report_export_and_input_immutability','windows_file_handle_release',
            'timeline_reorder_source_identity_and_palm_sensitivity'} <= names
    before=output.read_bytes()
    with pytest.raises(FileExistsError):run_smoke(output)
    assert output.read_bytes()==before
