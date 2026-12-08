"""Run the existing autocut-story GPU ASR once for a batch of original videos."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main(task_path: str) -> None:
    story_root = Path(os.environ.get('AUTOCUT_STORY_SKILL_ROOT') or
                      (Path(__file__).resolve().parents[2] / 'autocut-story')).resolve()
    story_scripts = story_root / 'scripts'
    if not (story_scripts / 'lib' / 'asr_engine.py').is_file():
        raise FileNotFoundError(f'缺少已安装的 autocut-story ASR：{story_scripts}')
    sys.path.insert(0, str(story_scripts))
    from lib.runtime import load_config, atomic_write_json, sha256
    from lib.asr_engine import run_asr_batch
    from lib.srt_io import parse_srt_file

    task_file = Path(task_path).resolve()
    data = json.loads(task_file.read_text(encoding='utf-8'))
    if data.get('source_kind') != 'raw' or not data.get('sources'):
        raise ValueError('仅允许对明确标记的原片任务进行批量 ASR')
    cfg = load_config()
    if str(cfg['story']['asr'].get('device', 'cuda')).lower() != 'cuda':
        raise ValueError('原片 ASR 需要现有 CUDA 配置，不允许 CPU 回退')
    items = [(i, Path(row['path']), task_file.parent / 'raw_asr' / f'{i:04d}')
             for i, row in enumerate(data['sources'], 1)]
    run_asr_batch(items, cfg, log_dir=task_file.parent / 'logs', tag='raw_asr')
    for _, _, folder in items:
        cues = parse_srt_file(folder / 'source.srt')
        if not cues:
            raise ValueError(f'本地 ASR 无对白：{folder}')
        rows = [
            {'start': cue.start_ms / 1000.0, 'end': cue.end_ms / 1000.0, 'text': cue.text}
            for cue in cues
        ]
        atomic_write_json(folder / 'transcript.json', {'srt_sha256': sha256(folder / 'source.srt'), 'rows': rows})


if __name__ == '__main__':
    main(sys.argv[1])
