from __future__ import annotations

import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import numpy as np


class AudioError(RuntimeError):
    pass


# ffmpeg is sometimes absent from a background process's PATH even though it is
# installed (Homebrew lives in /opt/homebrew/bin, which login shells add but
# non-interactive ones may not). Check the usual locations explicitly.
_FFMPEG_FALLBACK_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")


def require_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if path:
        return path
    for d in _FFMPEG_FALLBACK_DIRS:
        candidate = Path(d) / "ffmpeg"
        if candidate.exists():
            return str(candidate)
    raise AudioError(
        "ffmpeg not found on PATH. Install with `brew install ffmpeg` "
        "or your package manager."
    )


# --------------------------------------------------------------------------
# ffmpeg-based audio I/O.
#
# torchaudio's file I/O (`torchaudio.load`/`info`/`save`) was removed in
# torchaudio 2.11 in favour of torchcodec, so we never touch it. ffmpeg is the
# one decoder we can rely on, and the enhancement models (Demucs, DeepFilterNet)
# accept raw tensors directly, so we feed numpy in and out of ffmpeg.
# --------------------------------------------------------------------------


def _ffmpeg_decode(input_path: Path, sample_rate: int, channels: int) -> np.ndarray:
    """Decode any media to a float32 array of shape [channels, samples]."""
    ffmpeg = require_ffmpeg()
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(input_path),
        "-vn",
        "-ac", str(channels),
        "-ar", str(sample_rate),
        "-f", "f32le",
        "-acodec", "pcm_f32le",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        raise AudioError(f"ffmpeg decode failed: {proc.stderr.decode(errors='replace').strip()}")
    arr = np.frombuffer(proc.stdout, dtype=np.float32)
    if channels > 1:
        arr = arr.reshape(-1, channels).T
    else:
        arr = arr.reshape(1, -1)
    return np.ascontiguousarray(arr)


def _ffmpeg_encode_loudnorm(
    mono_f32: np.ndarray,
    in_sr: int,
    output_path: Path,
    *,
    target_sr: int,
    loudnorm: dict[str, float],
) -> None:
    """Pipe a mono float32 signal through ffmpeg loudnorm → 16-bit PCM wav."""
    ffmpeg = require_ffmpeg()
    af = (
        f"loudnorm=I={loudnorm['I']}:TP={loudnorm['TP']}:LRA={loudnorm['LRA']},"
        "highpass=f=70"
    )
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "f32le", "-ar", str(in_sr), "-ac", "1",
        "-i", "pipe:0",
        "-af", af,
        "-ar", str(target_sr), "-ac", "1",
        "-acodec", "pcm_s16le",
        str(output_path),
    ]
    proc = subprocess.run(cmd, input=mono_f32.astype(np.float32).tobytes(), capture_output=True)
    if proc.returncode != 0:
        raise AudioError(f"ffmpeg loudnorm failed: {proc.stderr.decode(errors='replace').strip()}")


# --------------------------------------------------------------------------
# Enhancement stages.
# --------------------------------------------------------------------------


def _pick_device(requested: str) -> str:
    import torch

    if requested == "cpu":
        return "cpu"
    if requested in ("mps", "auto") and torch.backends.mps.is_available():
        return "mps"
    if requested in ("cuda", "auto") and torch.cuda.is_available():
        return "cuda"
    return "cpu"


def _separate_vocals(stereo: np.ndarray, in_sr: int, model_name: str, device: str) -> np.ndarray:
    """Isolate the vocal stem with Demucs. Returns mono float32 at in_sr.

    `stereo` is [channels, samples] at in_sr. Demucs runs at its own sample rate
    (44.1 kHz); we resample in/out with torchaudio's functional resampler, which
    does not depend on the removed file-I/O backend.
    """
    import torch
    import torchaudio.functional as AF
    from demucs.apply import apply_model
    from demucs.pretrained import get_model

    model = get_model(model_name)
    model.eval()
    dev = _pick_device(device)
    model.to(dev)
    model_sr = model.samplerate

    wav = torch.from_numpy(stereo)
    if wav.shape[0] == 1:
        wav = wav.repeat(model.audio_channels, 1)
    if in_sr != model_sr:
        wav = AF.resample(wav, in_sr, model_sr)

    ref = wav.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    wav = (wav - mean) / std

    with torch.no_grad():
        stems = apply_model(model, wav[None].to(dev), device=dev, split=True, overlap=0.25, progress=False)[0]
    stems = stems * std + mean

    vocals = stems[model.sources.index("vocals")]  # [channels, samples] @ model_sr
    vocals_mono = vocals.mean(0, keepdim=True).cpu()
    if model_sr != in_sr:
        vocals_mono = AF.resample(vocals_mono, model_sr, in_sr)
    return vocals_mono.numpy()


def _install_torchaudio_backend_shim() -> None:
    """DeepFilterNet 0.5.6 imports torchaudio.backend.common.AudioMetaData, which
    no longer exists in torchaudio 2.11. df only uses it as a type annotation, so a
    stand-in class is enough to let the import succeed."""
    if "torchaudio.backend.common" in sys.modules:
        return
    try:
        import torchaudio.backend.common  # noqa: F401
        return
    except ModuleNotFoundError:
        pass

    class AudioMetaData:  # minimal stand-in
        pass

    backend = types.ModuleType("torchaudio.backend")
    common = types.ModuleType("torchaudio.backend.common")
    common.AudioMetaData = AudioMetaData
    backend.common = common
    sys.modules["torchaudio.backend"] = backend
    sys.modules["torchaudio.backend.common"] = common


def _denoise(mono: np.ndarray, in_sr: int) -> tuple[np.ndarray, int]:
    """Denoise + dereverb with DeepFilterNet3. Returns (mono float32, df_sr)."""
    import torch
    import torchaudio.functional as AF

    _install_torchaudio_backend_shim()
    from df.enhance import enhance, init_df

    model, df_state, _ = init_df()
    df_sr = df_state.sr()

    wav = torch.from_numpy(mono)
    if in_sr != df_sr:
        wav = AF.resample(wav, in_sr, df_sr)

    with torch.no_grad():
        enhanced = enhance(model, df_state, wav)
    return enhanced.cpu().numpy(), df_sr


# --------------------------------------------------------------------------
# Public API.
# --------------------------------------------------------------------------


def preprocess_params(cfg: dict[str, Any]) -> dict[str, Any]:
    """Config subset that, when changed, must invalidate downstream ASR cache."""
    pp = cfg.get("preprocess", {})
    return {
        "enabled": pp.get("enabled", False),
        "separation_enabled": pp.get("separation", {}).get("enabled", False),
        "separation_model": pp.get("separation", {}).get("model", "htdemucs"),
        "denoise_enabled": pp.get("denoise", {}).get("enabled", False),
        "loudnorm": pp.get("loudnorm", {"I": -16.0, "TP": -1.5, "LRA": 11.0}),
        "target_sr": pp.get("target_sr", 16_000),
        "intermediate_sr": pp.get("intermediate_sr", 44_100),
    }


def preprocess_audio(input_path: Path, output_path: Path, cfg: dict[str, Any]) -> Path:
    """Produce the 16 kHz mono WAV fed to ASR, optionally cleaned up first.

    Chain (each stage optional via config):
        decode → Demucs vocal isolation → DeepFilterNet denoise/dereverb
               → ffmpeg loudnorm (+ high-pass) → 16 kHz mono PCM

    A clean, loudness-normalised, single-source vocal signal is the single
    biggest lever on ASR quality and is language-agnostic.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        return output_path

    pp = cfg.get("preprocess", {})
    params = preprocess_params(cfg)

    if not params["enabled"]:
        return extract_normalized_wav(input_path, output_path, sample_rate=params["target_sr"])

    inter_sr = params["intermediate_sr"]

    if params["separation_enabled"]:
        stereo = _ffmpeg_decode(input_path, inter_sr, channels=2)
        device = pp.get("separation", {}).get("device", "auto")
        mono = _separate_vocals(stereo, inter_sr, params["separation_model"], device)
        cur_sr = inter_sr
    else:
        mono = _ffmpeg_decode(input_path, inter_sr, channels=1)
        cur_sr = inter_sr

    if params["denoise_enabled"]:
        mono, cur_sr = _denoise(mono, cur_sr)

    _ffmpeg_encode_loudnorm(
        mono.reshape(-1),
        cur_sr,
        output_path,
        target_sr=params["target_sr"],
        loudnorm=params["loudnorm"],
    )
    return output_path


def extract_normalized_wav(input_path: Path, output_path: Path, *, sample_rate: int = 16_000) -> Path:
    """Decode any input media to mono PCM WAV at `sample_rate` Hz (no enhancement)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        return output_path

    ffmpeg = require_ffmpeg()
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(input_path),
        "-vn", "-ac", "1", "-ar", str(sample_rate),
        "-acodec", "pcm_s16le",
        str(output_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise AudioError(f"ffmpeg failed: {proc.stderr.strip()}")
    return output_path
