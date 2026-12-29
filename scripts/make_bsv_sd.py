"""音声報知器（パトライト BSV-24）のSDカードに入れるデータを作る（作り直したいときだけ使う）。

  pip install pyopenjtalk          # 読み上げ（初回に辞書をダウンロードする）
  # ffmpeg（libmp3lame入り）も必要
  python scripts/make_bsv_sd.py                         # assets/bsv_sd/ と assets/voice/refill.wav を作り直す
  python scripts/make_bsv_sd.py "文章" 出力フォルダ      # 出力フォルダだけ（WAVは作らない）

出力フォルダには次の2つができる（既定の実行では、カメラ異常用の 002.MP3 も入る。CH2 の音声）。これをSDカード（SDV-2GP□、FAT16）のルートにコピーする。
  001.MP3     CH1（ラズパイのパルス）で鳴る音声。MP3タグなし・64kbps固定・モノラル
  MODE-A.TXT  動作モードA（ビット入力ノーマル再生）を指定する空ファイル
既定の実行では、ラズパイのスピーカー（Bluetooth）用に、同じ音声のWAV（assets/voice/refill.wav）も作る。

取扱説明書の条件：MPEG-1 Layer III、32/64kbps、MP3タグ(ID3/APE/RIFF)を付けない、
BSV-24□□は508KBまで（BSV-24□L□は4090KBまで）。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

DEFAULT_TEXT = "キャップを補充してください"
FAULT_TEXT = "カメラが外れています。確認してください"  # カメラ異常のお知らせ（CH2 の 002.MP3 とスピーカー用WAV）
DEFAULT_OUT = Path(__file__).resolve().parents[1] / "assets" / "bsv_sd"
DEFAULT_WAV = Path(__file__).resolve().parents[1] / "assets" / "voice" / "refill.wav"
FAULT_WAV = Path(__file__).resolve().parents[1] / "assets" / "voice" / "camera_fault.wav"
LEADING_SILENCE_S = 0.2   # 再生の頭が欠けないための無音
PEAK = 0.8                 # 音割れしないよう、最大音量の80%にそろえる
SAMPLE_RATE = 44100        # MPEG-1 Layer III は 32/44.1/48kHz
BITRATE = "64k"            # 取扱説明書の標準ビットレート
MAX_BYTES = 508 * 1024     # BSV-24□□ のメモリ容量


def synthesize(text: str):
    import pyopenjtalk

    samples, sample_rate = pyopenjtalk.tts(text)
    samples = np.asarray(samples, dtype=np.float64)
    samples = samples / (float(np.max(np.abs(samples))) or 1.0) * PEAK * 32767
    silence = np.zeros(int(sample_rate * LEADING_SILENCE_S))
    return np.concatenate([silence, samples]).astype("<i2"), int(sample_rate)


def write_wav(path: Path, samples: np.ndarray, sample_rate: int) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(samples.tobytes())


def to_mp3(wav_path: Path, mp3_path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error", "-i", str(wav_path),
            "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-c:a", "libmp3lame", "-b:a", BITRATE, "-abr", "0",   # CBR
            "-map_metadata", "-1",                                  # メタデータを付けない
            "-id3v2_version", "0", "-write_id3v1", "0",             # ID3タグなし
            "-write_xing", "0",                                     # Xing/Infoフレームなし
            str(mp3_path),
        ],
        check=True,
    )


def make_sound(text: str, mp3_path: Path, wav_path: Path | None) -> int:
    """text を読み上げて mp3_path（BSV用）と、あれば wav_path（スピーカー用）を作る。MP3のバイト数を返す。"""
    samples, sample_rate = synthesize(text)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_wav = Path(tmp) / "voice.wav"
        write_wav(tmp_wav, samples, sample_rate)
        to_mp3(tmp_wav, mp3_path)
        if wav_path is not None:
            wav_path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3_path), "-ac", "1", "-ar", str(SAMPLE_RATE),
                 "-c:a", "pcm_s16le", str(wav_path)],
                check=True,
            )
    return mp3_path.stat().st_size


def main(argv) -> int:
    text = argv[1] if len(argv) > 1 else DEFAULT_TEXT
    out = Path(argv[2]) if len(argv) > 2 else DEFAULT_OUT
    out.mkdir(parents=True, exist_ok=True)
    samples, sample_rate = synthesize(text)
    with tempfile.TemporaryDirectory() as tmp:
        wav_path = Path(tmp) / "voice.wav"
        write_wav(wav_path, samples, sample_rate)
        to_mp3(wav_path, out / "001.MP3")
        if len(argv) <= 2:  # 既定の実行のときだけ、スピーカー用のWAVも同じ音声で作る
            DEFAULT_WAV.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", str(out / "001.MP3"), "-ac", "1", "-ar", str(SAMPLE_RATE),
                 "-c:a", "pcm_s16le", str(DEFAULT_WAV)],
                check=True,
            )
    (out / "MODE-A.TXT").write_text("", encoding="ascii")
    if len(argv) <= 2:  # 既定の実行のときだけ、カメラ異常の音声（CH2 = 002.MP3）も作る
        fault_size = make_sound(FAULT_TEXT, out / "002.MP3", FAULT_WAV)
        print(f"{out}/002.MP3（{fault_size / 1024:.1f}KB）を作りました: {FAULT_TEXT}")
        if fault_size > MAX_BYTES:
            print("警告: 002.MP3 が508KBを超えています。", file=sys.stderr)
    size = (out / "001.MP3").stat().st_size
    print(f"{out}/001.MP3（{size / 1024:.1f}KB, {len(samples) / sample_rate:.1f}秒）と MODE-A.TXT を作りました: {text}")
    if size > MAX_BYTES:
        print("警告: 508KBを超えています。BSV-24□□ には書き込めません。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
