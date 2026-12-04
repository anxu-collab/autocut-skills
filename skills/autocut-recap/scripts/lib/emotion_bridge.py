"""Route local per-segment emotion through the bundled provider adapter safely."""
from __future__ import annotations

from threading import local


def install_local_emotion_bridge(stage, *, emotion_config_sha256: str):
    """Patch only this isolated TTS process; preserve provider retry and cache behavior."""
    active = local()
    original_controls = stage.index_provider.default_controls
    original_prosody = stage._provider_prosody_request
    original_run = stage._run_tts_engine

    def controls(segment):
        without_emotion = {k: v for k, v in segment.items() if k != "emotion"}
        return original_controls(without_emotion)

    def prosody(engine, rate, pitch, emotion):
        request = original_prosody(engine, rate, pitch, emotion)
        if engine == "index-tts" and emotion not in (None, "", "neutral"):
            return {**request, "emotion": emotion, "emotion_config_sha256": emotion_config_sha256}
        return request

    def run(engine, text, output_wav, **kwargs):
        if engine != "index-tts":
            return original_run(engine, text, output_wav, **kwargs)
        active.emotion = kwargs.get("emotion")
        try:
            return original_run(engine, text, output_wav, **kwargs)
        finally:
            active.emotion = None

    def current_emotion():
        value = getattr(active, "emotion", None)
        return value if value not in (None, "", "neutral") else None

    stage.index_provider.default_controls = controls
    stage._provider_prosody_request = prosody
    stage._run_tts_engine = run
    return current_emotion
