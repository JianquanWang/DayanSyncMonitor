"""The separately stored controller evidence accompanies an imported video."""
import json
from clock_evidence import CAMERA_SCHEMA
from quick_sync import discover


def test_video_discovers_adjacent_glovestudio_log_without_loading_unrelated_json(tmp_path):
    video = tmp_path/'capture.mjpeg'
    video.write_bytes(b'\xff\xd8\xff\xd9')
    log = tmp_path/'DeyiEgo_20261204_155025.clock_evidence.jsonl'
    log.write_text(json.dumps(dict(schema=CAMERA_SCHEMA,type='session_start')),encoding='utf-8')
    (tmp_path/'unrelated.json').write_text('{"private":"not evidence"}')
    evidence, videos, warnings = discover([video])
    assert evidence == [log] and videos == [video]
    assert not warnings
    collision = tmp_path/'DeyiEgo_20261204_155025.clock_evidence.unique-session.jsonl'
    collision.write_bytes(log.read_bytes())
    evidence, videos, _ = discover([video, log])
    assert set(evidence) == {log, collision}
