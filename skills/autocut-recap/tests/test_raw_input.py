from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))


def test_raw_directory_filters_episode_numbers_without_widening_range(tmp_path):
    from lib.recap_core import discover_raw_sources
    for name in ('剧名 010.mp4', '剧名 002.mkv', '剧名 001.mov', '剧名 003.webm'):
        (tmp_path / name).write_bytes(b'x')
    found = discover_raw_sources(tmp_path, start=1, end=3)
    assert [p.name for p in found['media']] == ['剧名 001.mov', '剧名 002.mkv', '剧名 003.webm']
    assert found['timeline_maps'] == {}
    assert found['manifest_path'] is None


def test_raw_single_file_is_accepted_without_a_fake_timeline(tmp_path):
    from lib.recap_core import discover_raw_sources
    clip = tmp_path / '原片.MP4'
    clip.write_bytes(b'x')
    found = discover_raw_sources(clip)
    assert found['media'] == [clip.resolve()]
    assert found['timeline_maps'] == {}
    with pytest.raises(ValueError, match='单个'):
        discover_raw_sources(clip, start=1, end=1)


def test_raw_selection_rejects_missing_duplicate_and_ambiguous_episodes(tmp_path):
    from lib.recap_core import discover_raw_sources
    (tmp_path / '第1集.mp4').write_bytes(b'x')
    (tmp_path / '第3集.mp4').write_bytes(b'x')
    with pytest.raises(ValueError, match='缺少'):
        discover_raw_sources(tmp_path, start=1, end=3)
    (tmp_path / 'another 01.mkv').write_bytes(b'x')
    with pytest.raises(ValueError, match='重复'):
        discover_raw_sources(tmp_path, start=1, end=3)
    (tmp_path / 'another 01.mkv').unlink()
    (tmp_path / '未编号.mov').write_bytes(b'x')
    with pytest.raises(ValueError, match='编号'):
        discover_raw_sources(tmp_path, start=1, end=3)


def test_new_raw_task_uses_story_first_even_with_legacy_genre_alias(tmp_path, monkeypatch):
    import step1_init
    video = tmp_path / 'raw.mp4'
    video.write_bytes(b'x')
    from lib.runtime import sha256
    task = tmp_path / 'autocut_task.json'
    captured = {}
    def create_task(**kwargs):
        captured.update(kwargs)
        return task
    monkeypatch.setattr(step1_init, 'load_config', lambda _: {
        'recap': {'manju_target_minutes': 3, 'target_minutes': 12},
        'env': {'ffmpeg': 'ffmpeg', 'ffprobe': 'ffprobe'},
        'runtime': {},
        'voice': {},
    })
    monkeypatch.setattr(step1_init, 'create_task', create_task)
    monkeypatch.setattr(step1_init, 'load_task', lambda _: {
        'title': 't', 'genre': captured['genre'], 'source_kind': 'raw',
        'sources': [{'path': str(video), 'sha256': sha256(video)}],
        'target_minutes': captured['target_minutes'], 'voice': 'v',
    })
    phases = []
    monkeypatch.setattr(step1_init, 'prepare_raw_asr', lambda *_: phases.append('raw_asr'))
    monkeypatch.setattr(step1_init, 'run_upstream_skill', lambda _: phases.append('understand'))
    monkeypatch.setattr(step1_init, 'build_clip_brief', lambda _: tmp_path / 'brief.json')
    monkeypatch.setattr(step1_init, 'print_json_result', lambda _: None)
    assert step1_init.main(['--input', str(video), '--work-root', str(tmp_path), '--genre', 'short_drama', '--skip-calibrate']) == 0
    assert captured['genre'] == 'manju'
    assert captured['target_minutes'] == 3
    assert captured['sources_info']['media'] == [video.resolve()]
    assert phases == ['raw_asr', 'understand']


def test_raw_asr_requires_valid_cached_transcript_and_source_identity(tmp_path):
    import json
    from lib.recap_core import source_identity
    from lib.stage_adapter import read_raw_asr
    from lib.runtime import sha256
    video = tmp_path / 'ep.mp4'
    video.write_bytes(b'original video')
    task = {'sources': [source_identity(video)]}
    with pytest.raises(FileNotFoundError):
        read_raw_asr(video, tmp_path, task)
    folder = tmp_path / 'raw_asr' / '0001'
    folder.mkdir(parents=True)
    srt = folder / 'source.srt'
    srt.write_text('1\n00:00:00,100 --> 00:00:02,000\n原话\n', encoding='utf-8')
    (folder / 'asr_manifest.json').write_text(json.dumps({'input_sha256': sha256(video), 'srt_sha256': sha256(srt)}), encoding='utf-8')
    (folder / 'transcript.json').write_text(json.dumps({'srt_sha256': sha256(srt), 'rows': [{'start': 0.1, 'end': 2, 'text': '原话'}]}, ensure_ascii=False), encoding='utf-8')
    assert read_raw_asr(video, tmp_path, task) == [{'start': 0.1, 'end': 2, 'text': '原话'}]
    video.write_bytes(b'changed source')
    with pytest.raises(ValueError, match='变更'):
        read_raw_asr(video, tmp_path, task)


def test_understanding_uses_verified_original_asr_without_timeline(tmp_path, monkeypatch):
    import types
    from lib import stage_adapter
    rows = [{'start': 0.1, 'end': 2.0, 'text': '真实识别内容'}]
    stage = types.SimpleNamespace(CONFIG={}, get_video_duration=lambda _: 3.0,
                                  write_asr_timing_evidence=lambda *a, **k: None)
    received = []
    stage.main = lambda: received.extend(stage.transcribe_audio(tmp_path / 'raw.mp4', tmp_path))
    monkeypatch.setitem(sys.modules, 'understanding_runner', stage)
    monkeypatch.setattr(stage_adapter, 'read_raw_asr', lambda *_: rows)
    monkeypatch.setenv('AUTOCUT_RECAP_TASK', str(tmp_path / 'task.json'))
    monkeypatch.setattr(sys, 'argv', ['understand.py'])
    stage_adapter.understanding({'source_kind': 'raw', 'sources': []})
    assert received == rows
    assert (tmp_path / 'asr_result.json').is_file()


def test_asr_python_uses_installed_environment_when_tts_python_lacks_whisper(monkeypatch):
    import step1_init
    import types
    monkeypatch.setattr(step1_init.sys, 'executable', 'tts-python')
    monkeypatch.setattr(step1_init.shutil, 'which', lambda _: 'asr-python')
    monkeypatch.delenv('AUTOCUT_ASR_PYTHON', raising=False)
    monkeypatch.setattr(step1_init.subprocess, 'run', lambda cmd, **kw: types.SimpleNamespace(returncode=0 if cmd[0] == 'asr-python' else 1))
    assert step1_init.find_asr_python({}) == 'asr-python'


def test_selection_flags_cannot_be_silently_ignored_for_other_input_types(tmp_path, monkeypatch):
    import step1_init
    monkeypatch.setattr(step1_init, 'load_config', lambda _: {'recap': {}})
    with pytest.raises(SystemExit):
        step1_init.main(['--manifest', str(tmp_path / 'delivery.json'), '--work-root', str(tmp_path), '--end', '10'])
    with pytest.raises(SystemExit):
        step1_init.main(['--input', str(tmp_path), '--work-root', str(tmp_path), '--outputs', '001'])


def test_asr_bridge_batches_all_sources_in_one_invocation(tmp_path):
    import json
    import os
    import subprocess
    skill = tmp_path / 'story'
    library = skill / 'scripts' / 'lib'
    library.mkdir(parents=True)
    (library / '__init__.py').write_text('', encoding='utf-8')
    (library / 'runtime.py').write_text(
        'import json, hashlib\n'
        'def load_config(): return {"story": {"asr": {"device": "cuda"}}}\n'
        'def atomic_write_json(path, value): path.write_text(json.dumps(value), encoding="utf-8")\n'
        'def sha256(path): return hashlib.sha256(path.read_bytes()).hexdigest()\n', encoding='utf-8')
    (library / 'asr_engine.py').write_text(
        'def run_asr_batch(items, cfg, **kwargs):\n'
        ' assert cfg["story"]["asr"]["device"] == "cuda"\n'
        ' assert len(items) == 2\n'
        ' for number, video, folder in items:\n'
        '  folder.mkdir(parents=True)\n'
        '  (folder / "source.srt").write_text("1\\n00:00:00,100 --> 00:00:01,000\\ntext\\n", encoding="utf-8")\n', encoding='utf-8')
    (library / 'srt_io.py').write_text(
        'from collections import namedtuple\n'
        'Cue = namedtuple("Cue", "start_ms end_ms text")\n'
        'def parse_srt_file(path): return [Cue(100, 1000, "text")]\n', encoding='utf-8')
    videos = [tmp_path / '01.mp4', tmp_path / '02.mp4']
    for p in videos:
        p.write_bytes(b'fixture')
    task = tmp_path / 'task.json'
    task.write_text(json.dumps({'source_kind': 'raw', 'sources': [{'path': str(p)} for p in videos]}), encoding='utf-8')
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'raw_asr_bridge.py'
    result = subprocess.run([sys.executable, str(script), str(task)],
                            env={**os.environ, 'AUTOCUT_STORY_SKILL_ROOT': str(skill)},
                            capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / 'raw_asr' / '0002' / 'transcript.json').read_text(encoding='utf-8'))['rows'][0]['text'] == 'text'


def test_understanding_can_find_configured_ffmpeg_and_ffprobe(tmp_path, monkeypatch):
    import os
    from lib.stage_adapter import configure_media_path
    folder = tmp_path / 'configured media tools'
    folder.mkdir()
    for name in ('ffmpeg.exe', 'ffprobe.exe'):
        (folder / name).write_bytes(b'fixture')
    monkeypatch.setenv('PATH', 'original-path')
    configure_media_path({'ffmpeg': str(folder / 'ffmpeg.exe'), 'ffprobe': str(folder / 'ffprobe.exe')})
    assert os.environ['PATH'].split(os.pathsep) == [str(folder), 'original-path']
