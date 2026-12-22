"""音声メッセージのWAVファイルを作る（作り直したいときだけ使う。ラズパイでの実行は不要）。

  pip install pyopenjtalk
  python scripts/make_voice.py                              # assets/voice/refill.wav を作り直す
  python scripts/make_voice.py "キャップを補充してください" assets/voice/refill.wav

読み上げには Open JTalk（pyopenjtalk、初回に辞書をダウンロードする）を使う。
自分の声などで差し替える場合は、同じ名前の16bit・モノラルのWAVを置けばよい。
"""
from __future__ import annotations

import sys
import wave
from pathlib import Path

import numpy as np

DEFAULT_TEXT = "キャップを補充してください"
DEFAULT_OUT = Path(__file__).resolve().parents[1] / "assets" / "voice" / "refill.wav"
LEADING_SILENCE_S = 0.25   # USBスピーカーが鳴り始めに頭を欠かさないための無音
PEAK = 0.8                  # 音割れしないよう、最大音量の80%にそろえる


def synthesize(text: str):
    import pyopenjtalk

    samples, sample_rate = pyopenjtalk.tts(text)
    samples = np.asarray(samples, dtype=np.float64)
    peak = float(np.max(np.abs(samples))) or 1.0
    samples = samples / peak * PEAK * 32767
    silence = np.zeros(int(sample_rate * LEADING_SILENCE_S))
    return np.concatenate([silence, samples]).astype("<i2"), int(sample_rate)


def write_wav(path: Path, samples: np.ndarray, sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(samples.tobytes())


def main(argv) -> int:
    text = argv[1] if len(argv) > 1 else DEFAULT_TEXT
    out = Path(argv[2]) if len(argv) > 2 else DEFAULT_OUT
    samples, sample_rate = synthesize(text)
    write_wav(out, samples, sample_rate)
    print(f"{out} を作りました（{len(samples) / sample_rate:.1f}秒, {sample_rate}Hz）: {text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
