import json
import os
import struct
import sys
import wave

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

from services import sound_library  # noqa: E402


def _write_wav(path, n_frames=2400, rate=24000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{n_frames}h", *([0] * n_frames)))


def test_list_merges_sidecar(tmp_path):
    _write_wav(tmp_path / "arrival_a.wav")
    (tmp_path / "arrival_a.json").write_text(json.dumps({
        "label": "A站到站", "text": "已到達A站", "langs": ["zh", "en"], "seconds": 8.4,
    }), encoding="utf-8")
    (entry,) = sound_library.list_sounds(str(tmp_path))
    assert entry["name"] == "arrival_a"
    assert entry["label"] == "A站到站"
    assert entry["text"] == "已到達A站"
    assert entry["langs"] == ["zh", "en"]
    assert entry["seconds"] == 8.4
    assert entry["size_bytes"] > 0


def test_list_wav_without_sidecar_falls_back(tmp_path):
    _write_wav(tmp_path / "chime.wav", n_frames=24000)  # 1.0 s
    (entry,) = sound_library.list_sounds(str(tmp_path))
    assert entry["label"] == "chime"
    assert entry["text"] is None
    assert entry["langs"] == []
    assert entry["seconds"] == 1.0  # read from WAV header


def test_list_ignores_orphan_sidecar_and_bad_json(tmp_path):
    (tmp_path / "orphan.json").write_text("{}", encoding="utf-8")
    _write_wav(tmp_path / "ok.wav")
    (tmp_path / "ok.json").write_text("{not json", encoding="utf-8")
    (entry,) = sound_library.list_sounds(str(tmp_path))
    assert entry["name"] == "ok"
    assert entry["label"] == "ok"  # bad sidecar treated as absent


def test_list_skips_invalid_names_and_missing_dir(tmp_path):
    _write_wav(tmp_path / "good.wav")
    _write_wav(tmp_path / "bad name!.wav")
    assert [e["name"] for e in sound_library.list_sounds(str(tmp_path))] == ["good"]
    assert sound_library.list_sounds(str(tmp_path / "nope")) == []


def test_wav_path_valid(tmp_path):
    _write_wav(tmp_path / "a.wav")
    assert sound_library.wav_path(str(tmp_path), "a") == os.path.realpath(
        str(tmp_path / "a.wav"))


def test_wav_path_rejects_traversal_and_missing(tmp_path):
    _write_wav(tmp_path / "a.wav")
    assert sound_library.wav_path(str(tmp_path), "../a") is None
    assert sound_library.wav_path(str(tmp_path), "a/../a") is None
    assert sound_library.wav_path(str(tmp_path), "") is None
    assert sound_library.wav_path(str(tmp_path), "ghost") is None
