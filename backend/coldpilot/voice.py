"""CPU voice engines: STT (faster-whisper / Moonshine / Parakeet) and TTS (Kokoro ONNX / Piper).

Heavy ML packages are imported lazily so the core backend runs without them;
when an engine is not installed the API reports exactly what is missing instead
of crashing.  All model/cache paths are inside the ColdPilot root, and the GPU
is left free for the LLM (STT/TTS always run on CPU).
"""
from __future__ import annotations

import importlib.util
import io
import os
import re
import shutil
import subprocess
import threading
import wave
from pathlib import Path
from typing import Any

import httpx

from .config import get_paths
from .db import get_all_settings, log_app
from .util import read_json, write_json

KOKORO_MODEL_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"
KOKORO_VOICES_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"
STT_ENGINES = ("faster-whisper", "moonshine", "parakeet")
KOKORO_VOICES = ["af_heart", "af_alloy", "af_aoede", "af_bella", "af_jessica", "af_kore", "af_nicole", "af_nova", "af_river", "af_sarah", "af_sky",
                 "am_adam", "am_echo", "am_eric", "am_fenrir", "am_liam", "am_michael", "am_onyx", "am_puck", "am_santa",
                 "bf_emma", "bf_isabella", "bm_george", "bm_lewis"]


def split_sentences(text: str, max_len: int = 220) -> list[str]:
    """Split text into speakable sentence chunks for low-latency streaming playback."""
    text = re.sub(r"[ \t]+", " ", (text or "").replace("\r\n", "\n")).strip()
    if not text:
        return []
    # Don't split after common abbreviations or decimals.
    protected = re.sub(r"\b(Mr|Mrs|Ms|Dr|Prof|Sr|Jr|vs|etc|e\.g|i\.e|No)\.", lambda m: m.group(0).replace(".", "∯"), text)
    parts = re.split(r"(?<=[.!?…])\s+|\n{2,}", protected)
    chunks: list[str] = []
    for part in parts:
        part = part.replace("∯", ".").strip()
        if not part:
            continue
        while len(part) > max_len:
            cut = -1
            for sep in (", ", "; ", ": ", " — ", " - ", " "):
                idx = part.rfind(sep, 0, max_len)
                if idx > max_len * 0.4:
                    cut = idx + len(sep)
                    break
            if cut <= 0:
                cut = max_len
            chunks.append(part[:cut].strip())
            part = part[cut:].strip()
        if part:
            chunks.append(part)
    return chunks


def _spec(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _engine_available(engine: str) -> bool:
    return {
        "faster-whisper": _spec("faster_whisper"),
        "moonshine": _spec("sherpa_onnx"),
        "parakeet": _spec("onnx_asr") or _spec("nemo"),
    }.get(engine, False)


# ---------------------------------------------------------------------------
# STT
# ---------------------------------------------------------------------------
class SpeechToText:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._models: dict[str, Any] = {}

    def status(self) -> dict[str, Any]:
        settings = get_all_settings()
        p = get_paths()
        return {
            "engine": settings.get("stt_engine", "faster-whisper"),
            "model": settings.get("stt_model", "small"),
            "compute_type": settings.get("stt_compute_type", "int8"),
            "device": "cpu",
            "vad": bool(settings.get("stt_vad", True)),
            "always_on_mic": bool(settings.get("always_on_mic", False)),
            "engines": [
                {"id": "faster-whisper", "name": "faster-whisper", "installed": _engine_available("faster-whisper"), "default_model": "small", "note": "Default: Whisper on CPU int8 with VAD."},
                {"id": "moonshine", "name": "Moonshine", "installed": _engine_available("moonshine"), "default_model": "tiny-en-int8", "note": "English dictation on CPU."},
                {"id": "parakeet", "name": "Parakeet TDT", "installed": _engine_available("parakeet"), "default_model": "parakeet-tdt-0.6b", "note": "High-accuracy English; heavier CPU load."},
            ],
            "models_dir": str(p.stt_models),
        }

    def transcribe(self, audio_path: str | Path, engine: str | None = None, model: str | None = None) -> dict[str, Any]:
        p = get_paths()
        path = p.assert_inside(audio_path)
        if not path.exists() or path.stat().st_size == 0:
            raise ValueError("Audio file is missing or empty")
        settings = get_all_settings()
        engine = engine or settings.get("stt_engine", "faster-whisper")
        model = model or settings.get("stt_model", "small")
        vad = bool(settings.get("stt_vad", True))
        if not _engine_available(engine):
            raise RuntimeError(
                f"STT engine '{engine}' is not installed. Run scripts/setup-voice.ps1 (or pip install -r backend/requirements-voice.txt) "
                "into the local runtime, then restart ColdPilot."
            )
        if engine == "faster-whisper":
            r = self._faster_whisper(path, model, vad)
        elif engine == "moonshine":
            model = "tiny-en-int8"
            r = self._moonshine(path, model)
        elif engine == "parakeet":
            model = "nemo-parakeet-tdt-0.6b-v2"
            r = self._parakeet(path, model)
        else:
            raise ValueError(f"Unknown STT engine: {engine}")
        r.update({"engine": engine, "model": model})
        log_app("INFO", "voice", "Transcribed audio", {"engine": engine, "chars": len(r.get("text", "")), "language": r.get("language")})
        return r

    def _faster_whisper(self, path: Path, model: str, vad: bool) -> dict[str, Any]:
        from faster_whisper import WhisperModel  # lazy optional dependency

        p = get_paths()
        cache_dir = p.stt_models / "faster-whisper"
        cache_dir.mkdir(parents=True, exist_ok=True)
        key = f"fw:{model}"
        with self._lock:
            m = self._models.get(key)
            if m is None:
                m = WhisperModel(model, device="cpu", compute_type="int8", download_root=str(cache_dir), local_files_only=False)
                self._models[key] = m
        segments, info = m.transcribe(str(path), beam_size=1, vad_filter=vad, condition_on_previous_text=False,
                                      vad_parameters={"min_silence_duration_ms": 350} if vad else None)
        segs = [{"start": round(float(s.start), 2), "end": round(float(s.end), 2), "text": s.text.strip()} for s in segments]
        text = " ".join(s["text"] for s in segs).strip()
        return {"text": text, "segments": segs, "language": getattr(info, "language", None), "duration_s": round(float(getattr(info, "duration", 0) or 0), 2)}

    def _moonshine(self, path: Path, model: str) -> dict[str, Any]:
        import sherpa_onnx
        from faster_whisper.audio import decode_audio

        key = "moonshine-tiny-en-int8"
        with self._lock:
            m = self._models.get(key)
            if m is None:
                folder = download_voice_model("moonshine")
                m = sherpa_onnx.OfflineRecognizer.from_moonshine(
                    preprocessor=str(folder / "preprocess.onnx"), encoder=str(folder / "encode.int8.onnx"),
                    cached_decoder=str(folder / "cached_decode.int8.onnx"),
                    uncached_decoder=str(folder / "uncached_decode.int8.onnx"), tokens=str(folder / "tokens.txt"), num_threads=2)
                self._models[key] = m
            audio = decode_audio(str(path), sampling_rate=16000)
            segments = []
            for start in range(0, len(audio), 16000 * 20):
                segment = audio[start:start + 16000 * 20]
                stream = m.create_stream()
                stream.accept_waveform(16000, segment)
                m.decode_stream(stream)
                segments.append({"start": start / 16000, "end": (start + len(segment)) / 16000, "text": stream.result.text.strip()})
        return {"text": " ".join(s["text"] for s in segments).strip(), "segments": segments, "language": "en", "duration_s": len(audio) / 16000}

    def _parakeet(self, path: Path, model: str) -> dict[str, Any]:
        p = get_paths()
        cache_dir = p.stt_models / "parakeet"
        cache_dir.mkdir(parents=True, exist_ok=True)
        key = f"parakeet:{model}"
        with self._lock:
            m = self._models.get(key)
            if m is None:
                if _spec("onnx_asr"):
                    import onnx_asr  # type: ignore

                    os.environ.setdefault("ONNX_ASR_CACHE_DIR", str(cache_dir))
                    m = onnx_asr.load_model("nemo-parakeet-tdt-0.6b-v2", providers=["CPUExecutionProvider"])
                else:
                    import nemo.collections.asr as nemo_asr  # type: ignore

                    os.environ.setdefault("NEMO_CACHE_DIR", str(cache_dir))
                    m = nemo_asr.models.ASRModel.from_pretrained("nvidia/parakeet-tdt-0.6b-v2")
                self._models[key] = m
        if hasattr(m, "recognize"):
            from faster_whisper.audio import decode_audio
            text = m.recognize(decode_audio(str(path), sampling_rate=16000))
        else:
            out = m.transcribe([str(path)])
            text = getattr(out[0], "text", str(out[0])) if out else ""
        return {"text": str(text).strip(), "segments": [{"start": 0, "end": 0, "text": str(text).strip()}], "language": "en", "duration_s": None}


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------
VOICE_MODELS = {
    "moonshine": ("csukuangfj/sherpa-onnx-moonshine-tiny-en-int8", "bf2b762c076d8ea61e2af0b3851c9564fb77552e",
                  ("LICENSE", "tokens.txt", "preprocess.onnx", "encode.int8.onnx", "uncached_decode.int8.onnx", "cached_decode.int8.onnx")),
    "piper": ("csukuangfj/vits-piper-en_US-lessac-medium", "83f7470750b36549037551ef7007fa3b4b8697e0",
              ("MODEL_CARD", "tokens.txt", "en_US-lessac-medium.onnx")),
}


def download_voice_model(engine: str) -> Path:
    from huggingface_hub import hf_hub_download
    repo, revision, names = VOICE_MODELS[engine]
    paths = get_paths()
    folder = (paths.stt_models if engine == "moonshine" else paths.tts_models) / engine
    for name in names:
        target = paths.assert_inside(folder / name)
        if not target.is_file() or not target.stat().st_size:
            hf_hub_download(repo, name, revision=revision, local_dir=folder)
    return folder


def piper_ready() -> bool:
    folder = get_paths().tts_models / "piper"
    return _spec("sherpa_onnx") and all((folder / name).is_file() for name in VOICE_MODELS["piper"][2])


class TextToSpeech:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._kokoro: Any = None
        self._piper_model: Any = None
        self._asset_state: dict[str, Any] | None = None

    @property
    def kokoro_dir(self) -> Path:
        return get_paths().tts_models / "kokoro"

    def kokoro_model_path(self) -> Path:
        return self.kokoro_dir / "kokoro-v1.0.onnx"

    def kokoro_voices_path(self) -> Path:
        return self.kokoro_dir / "voices-v1.0.bin"

    def piper_exe(self) -> Path | None:
        p = get_paths()
        for c in (p.bin / "piper" / "piper.exe", p.bin / "piper.exe"):
            if c.exists():
                return c
        return None

    def piper_voice(self) -> Path | None:
        voices = sorted((get_paths().tts_models / "piper").glob("*.onnx")) if (get_paths().tts_models / "piper").exists() else []
        return voices[0] if voices else None

    def assets_present(self) -> bool:
        return self.kokoro_model_path().exists() and self.kokoro_voices_path().exists()

    def status(self) -> dict[str, Any]:
        settings = get_all_settings()
        pkg = _spec("kokoro_onnx")
        piper_exe = self.piper_exe()
        return {
            "engine": "kokoro" if pkg and self.assets_present() else ("piper" if piper_ready() or (piper_exe and self.piper_voice()) else "unavailable"),
            "kokoro": {"package_installed": pkg, "assets_present": self.assets_present(), "model_path": str(self.kokoro_model_path()),
                       "voices_path": str(self.kokoro_voices_path()), "license": "Apache-2.0 (Kokoro-82M)",
                       "size_bytes": 327_000_000, "asset_state": self._asset_state},
            "piper": {"installed": piper_ready() or bool(piper_exe and self.piper_voice()), "exe": str(piper_exe or ""), "voice": str(self.piper_voice() or "")},
            "voice": settings.get("tts_voice", "af_heart"), "speed": float(settings.get("tts_speed", 1.0)),
            "volume": float(settings.get("tts_volume", 0.9)), "voices": KOKORO_VOICES, "device": "cpu",
            "install_hint": "Download Kokoro or Piper from Models & voice.",
        }

    def download_kokoro_assets(self) -> dict[str, Any]:
        """Download Kokoro ONNX model + voices into <root>/models/tts/kokoro (resumable)."""
        self.kokoro_dir.mkdir(parents=True, exist_ok=True)
        out: dict[str, Any] = {}
        for url, dest in ((KOKORO_MODEL_URL, self.kokoro_model_path()), (KOKORO_VOICES_URL, self.kokoro_voices_path())):
            out[dest.name] = self._download(url, dest)
        self._asset_state = out
        return out

    @staticmethod
    def _download(url: str, dest: Path) -> dict[str, Any]:
        from .downloads import check_space

        part = dest.with_suffix(dest.suffix + ".part")
        existing = part.stat().st_size if part.exists() else 0
        headers = {"User-Agent": "ColdPilot/1.0"}
        if existing:
            headers["Range"] = f"bytes={existing}-"
        with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(120, connect=30)) as c:
            with c.stream("GET", url, headers=headers) as resp:
                resp.raise_for_status()
                mode = "ab" if existing and resp.status_code == 206 else "wb"
                if mode == "wb":
                    existing = 0
                total = int(resp.headers.get("content-length") or 0) + existing
                if total:
                    check_space(max(0, total - existing), dest.parent)
                with open(part, mode) as fh:
                    for chunk in resp.iter_bytes(256 * 1024):
                        fh.write(chunk)
        os.replace(part, dest)
        return {"path": str(dest), "size_bytes": dest.stat().st_size}

    def _ensure_kokoro(self) -> Any:
        if self._kokoro is not None:
            return self._kokoro
        if not _spec("kokoro_onnx"):
            raise RuntimeError("kokoro-onnx is not installed. Run scripts/setup-voice.ps1 first.")
        if not self.assets_present():
            raise RuntimeError("Kokoro model assets are missing. Download them on Models & Voice -> Voice.")
        from kokoro_onnx import Kokoro  # lazy optional dependency

        self._kokoro = Kokoro(str(self.kokoro_model_path()), str(self.kokoro_voices_path()))
        return self._kokoro

    def synthesize(self, text: str, voice: str | None = None, speed: float | None = None, volume: float | None = None) -> tuple[bytes, str]:
        """Return (wav_bytes, engine_used).  Falls back to Piper when Kokoro is unavailable."""
        settings = get_all_settings()
        voice = voice or settings.get("tts_voice", "af_heart")
        speed = float(settings.get("tts_speed", 1.0) if speed is None else speed)
        volume = float(settings.get("tts_volume", 0.9) if volume is None else volume)
        speed = max(0.5, min(2.0, speed))
        volume = max(0.0, min(1.0, volume))
        text = (text or "").strip()
        if not text:
            raise ValueError("Text is empty")
        kokoro_ok = _spec("kokoro_onnx") and self.assets_present()
        if kokoro_ok:
            import numpy as np  # dependency of kokoro-onnx

            try:
                with self._lock:
                    k = self._ensure_kokoro()
                    samples, sr = k.create(text[:2000], voice=voice, speed=speed, lang="en-gb" if voice.startswith(("bm_", "bf_")) else "en-us")
                arr = np.asarray(samples, dtype=np.float32) * volume
                arr = np.clip(arr, -1.0, 1.0)
                pcm = (arr * 32767.0).astype("<i2").tobytes()
                return _wav_from_pcm(pcm, int(sr), 1), "kokoro"
            except Exception as exc:
                if not piper_ready() and not (self.piper_exe() and self.piper_voice()):
                    raise
                log_app("WARNING", "voice", "Kokoro unavailable, using Piper", {"reason": type(exc).__name__})
        if piper_ready():
            from kokoro_onnx.tokenizer import Tokenizer
            import numpy as np
            import sherpa_onnx as so
            with self._lock:
                if self._piper_model is None:
                    folder = get_paths().tts_models / "piper"
                    vits = so.OfflineTtsVitsModelConfig(model=str(folder / "en_US-lessac-medium.onnx"),
                                                       tokens=str(folder / "tokens.txt"))
                    cfg = so.OfflineTtsConfig(model=so.OfflineTtsModelConfig(vits=vits, num_threads=2))
                    if not cfg.validate():
                        raise RuntimeError("Piper voice files are incomplete")
                    self._piper_model = so.OfflineTts(cfg)
                tokenizer = Tokenizer()
                generation = so.GenerationConfig()
                generation.speed = speed
                generation.phoneme_codepoints = [list(map(ord, tokenizer.phonemize(chunk))) for chunk in split_sentences(text[:2000])]
                audio = self._piper_model.generate(text[:2000], generation)
                if not audio.sample_rate or not len(audio.samples):
                    raise RuntimeError("Piper returned empty audio")
                pcm = (np.clip(np.asarray(audio.samples) * volume, -1, 1) * 32767).astype("<i2").tobytes()
                return _wav_from_pcm(pcm, audio.sample_rate, 1), "piper"
        if self.piper_exe() and self.piper_voice():
            return self._piper(text, speed, volume), "piper"
        raise RuntimeError(
            "No voice installed. Download Kokoro or Piper from Models & voice."
        )

    def _piper(self, text: str, speed: float, volume: float) -> bytes:
        exe, voice = self.piper_exe(), self.piper_voice()
        assert exe is not None and voice is not None
        out = get_paths().tmp / f"piper-{os.getpid()}-{threading.get_ident()}.wav"
        try:
            proc = subprocess.run([str(exe), "--model", str(voice), "--output_file", str(out), "--length_scale", str(round(1.0 / speed, 3))],
                                  input=text.encode("utf-8"), capture_output=True, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                  env={**os.environ, "TMP": str(get_paths().tmp), "TEMP": str(get_paths().tmp)})
            if proc.returncode != 0 or not out.exists():
                raise RuntimeError(f"Piper failed: {proc.stderr.decode('utf-8', 'replace')[:300]}")
            data = out.read_bytes()
            if volume < 0.999:
                data = _scale_wav(data, volume)
            return data
        finally:
            try:
                if out.exists():
                    out.unlink()
            except OSError:
                pass

    def synthesize_chunks(self, text: str, voice: str | None = None, speed: float | None = None, volume: float | None = None) -> list[dict[str, Any]]:
        chunks = split_sentences(text)
        result: list[dict[str, Any]] = []
        for chunk in chunks:
            wav, engine = self.synthesize(chunk, voice=voice, speed=speed, volume=volume)
            result.append({"text": chunk, "engine": engine, "audio": wav})
        return result


def _wav_from_pcm(pcm: bytes, rate: int, channels: int = 1, width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _scale_wav(wav_bytes: bytes, volume: float) -> bytes:
    try:
        import numpy as np

        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            params = wf.getparams()
            frames = wf.readframes(wf.getnframes())
        arr = np.frombuffer(frames, dtype="<i2").astype(np.float32) * volume
        pcm = np.clip(arr, -32768, 32767).astype("<i2").tobytes()
        return _wav_from_pcm(pcm, params.framerate, params.nchannels, params.sampwidth)
    except Exception:
        return wav_bytes


STT = SpeechToText()
TTS = TextToSpeech()

