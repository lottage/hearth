"""Smart Turn v3.2 CPU ONNX endpoint detector (pure NumPy Whisper 80-mel + onnxruntime)."""

from __future__ import annotations

import io
import math
import time
from typing import Any, Dict, Optional

import numpy as np
import onnxruntime as ort
import soundfile as sf

MODEL_PATH = "/opt/models/voice/smart-turn-v3.2-cpu.onnx"
SAMPLE_RATE = 16000
N_FFT = 400
HOP_LENGTH = 160
N_MELS = 80
MAX_FRAMES = 800  # 8.0 seconds


def _hz_to_mel(hz: float) -> float:
    return 2595.0 * math.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: float) -> float:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _build_mel_filters(sr: int = SAMPLE_RATE, n_fft: int = N_FFT, n_mels: int = N_MELS) -> np.ndarray:
    n_freqs = n_fft // 2 + 1
    fft_freqs = np.linspace(0.0, sr / 2.0, n_freqs)
    mel_pts = np.linspace(_hz_to_mel(0.0), _hz_to_mel(sr / 2.0), n_mels + 2)
    hz_pts = np.array([_mel_to_hz(m) for m in mel_pts])
    fb = np.zeros((n_mels, n_freqs), dtype=np.float32)
    for i in range(n_mels):
        left, center, right = hz_pts[i], hz_pts[i + 1], hz_pts[i + 2]
        up = (fft_freqs - left) / max(1e-9, center - left)
        down = (right - fft_freqs) / max(1e-9, right - center)
        fb[i] = np.maximum(0.0, np.minimum(up, down))
        enorm = 2.0 / max(1e-9, right - left)
        fb[i] *= enorm
    return fb


_MEL_FB = _build_mel_filters()
_HANN = np.hanning(N_FFT + 1)[:-1].astype(np.float32)
_SESSION: Optional[ort.InferenceSession] = None


def _get_session() -> ort.InferenceSession:
    global _SESSION
    if _SESSION is None:
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        _SESSION = ort.InferenceSession(MODEL_PATH, sess_options=opts, providers=["CPUExecutionProvider"])
    return _SESSION


def _whisper_mel(audio: np.ndarray) -> np.ndarray:
    max_samples = MAX_FRAMES * HOP_LENGTH
    if len(audio) > max_samples:
        audio = audio[-max_samples:]
    elif len(audio) < max_samples:
        audio = np.pad(audio, (max_samples - len(audio), 0))
    pad = N_FFT // 2
    padded = np.pad(audio, (pad, pad), mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(padded, N_FFT)[::HOP_LENGTH][:MAX_FRAMES]
    spec = np.fft.rfft(frames * _HANN, axis=1)
    magnitudes = np.abs(spec) ** 2
    mel_spec = _MEL_FB @ magnitudes.T
    log_spec = np.log10(np.maximum(mel_spec, 1e-10))
    log_spec = np.maximum(log_spec, log_spec.max() - 8.0)
    log_spec = (log_spec + 4.0) / 4.0
    return log_spec[np.newaxis, :, :].astype(np.float32)


def predict_turn_bytes(audio_bytes: bytes, threshold: float = 0.5) -> Dict[str, Any]:
    t0 = time.perf_counter()
    audio, sr = sf.read(io.BytesIO(audio_bytes), dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    if sr != SAMPLE_RATE and len(audio) > 0:
        x_old = np.linspace(0.0, 1.0, len(audio))
        x_new = np.linspace(0.0, 1.0, max(1, int(len(audio) * SAMPLE_RATE / sr)))
        audio = np.interp(x_new, x_old, audio).astype(np.float32)
    feats = _whisper_mel(audio)
    logits = _get_session().run(["logits"], {"input_features": feats})[0]
    val = float(logits.reshape(-1)[0])
    prob = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, val))))
    ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {"ok": True, "complete": prob >= threshold, "probability": round(prob, 4), "ms": ms}
