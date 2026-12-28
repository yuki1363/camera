from __future__ import annotations

import logging
import subprocess
import threading
from typing import Callable, Optional, Sequence

logger = logging.getLogger(__name__)

_ACTIVE_STATES = ("steady", "blink")
_ERROR_LOG_INTERVAL_S = 30.0

OUTPUTS = ("bsv", "speaker", "both", "off")


class BsvPulsePlayer:
    """音声報知器（パトライト BSV-24N）のCH1へパルスを送って、SDカードの音声を1回鳴らす。

    報知器は「動作モードA」（パルスで1回再生、保持すると繰り返し、再生中は入力無効）で使う。
    パルスの終了（出力OFF）は別スレッドのタイマーで行い、メインループが止まっても
    信号がONのまま残って繰り返し再生にならないようにする。
    """

    def __init__(
        self,
        output,
        pulse_s: float,
        timer_factory: Callable[..., threading.Timer] = threading.Timer,
    ):
        self._output = output
        self._pulse_s = pulse_s
        self._timer_factory = timer_factory
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None
        self._pulsing = False

    def play(self) -> bool:
        """パルスを1回送る。前のパルスが終わっていなければ重ねずに見送る。"""
        with self._lock:
            if self._pulsing:
                return False
            try:
                self._output.set(True)
            except Exception:
                logger.exception("音声報知器への信号出力に失敗しました")
                return False
            self._pulsing = True
            self._timer = self._timer_factory(self._pulse_s, self._end_pulse)
            self._timer.daemon = True
            self._timer.start()
            return True

    def _end_pulse(self) -> None:
        with self._lock:
            try:
                self._output.set(False)
            except Exception:
                logger.exception("音声報知器への信号出力のOFFに失敗しました")
            self._pulsing = False
            self._timer = None

    def close(self) -> None:
        """パルスを中断して、必ず出力をOFFにする。"""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._pulsing = False
            try:
                self._output.set(False)
            except Exception:
                logger.exception("音声報知器への信号出力のOFFに失敗しました")


class SpeakerPlayer:
    """ラズパイにつないだスピーカー（Bluetoothなど）で、音声ファイルを外部コマンドで再生する。

    コマンドの {file} は音声ファイル、{volume} は 0.0〜1.0、{volume_pa} は 0〜65536 に置き換える
    （{file} がなければ末尾に足す）。音量は再生ごとにコマンドへ渡すので、システム全体の音量や
    スピーカー本体の音量は変えない。再生は待たずに起動するだけで、検知ループを止めない。
    失敗（スピーカー未接続・切断など）はログと last_error に残すだけで、検知は続ける。
    """

    def __init__(
        self,
        command: Sequence[str],
        file: str,
        popen: Callable[..., "subprocess.Popen"] = subprocess.Popen,
    ):
        self._command = list(command)
        self._file = file
        self._popen = popen
        self._proc: Optional["subprocess.Popen"] = None
        self._last_error_log_at: Optional[float] = None
        self.last_error: Optional[str] = None

    def build_argv(self, volume_percent: float) -> list:
        volume = max(0.0, min(1.0, volume_percent / 100.0))
        values = {"{file}": self._file, "{volume}": f"{volume:.2f}", "{volume_pa}": str(int(volume * 65536))}
        argv = []
        for part in self._command:
            for key, value in values.items():
                part = part.replace(key, value)
            argv.append(part)
        if not any("{file}" in part for part in self._command):
            argv.append(self._file)
        return argv

    def play(self, volume_percent: float, now: float) -> bool:
        """再生を始める。前の再生が終わっていなければ重ねずに見送る。"""
        self._check_previous(now)
        if self._proc is not None and self._proc.poll() is None:
            return False
        argv = self.build_argv(volume_percent)
        try:
            self._proc = self._popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
        except OSError as exc:
            self._proc = None
            self._report_error(f"音声を再生できません（{argv[0]}）: {exc}", now)
            return False
        return True

    def _check_previous(self, now: float) -> None:
        """前回の再生が失敗で終わっていたら、原因をログに残す。"""
        proc = self._proc
        if proc is None or proc.poll() is None:
            return
        if not proc.returncode:
            self.last_error = None  # 前回は正常に再生できた
            return
        detail = ""
        try:
            detail = (proc.stderr.read() or b"").decode("utf-8", "replace").strip() if proc.stderr else ""
        except (OSError, ValueError):
            pass
        self._report_error(f"音声の再生に失敗しました（終了コード {proc.returncode}）: {detail}", now)

    def _report_error(self, message: str, now: float) -> None:
        self.last_error = message
        if self._last_error_log_at is None or now - self._last_error_log_at >= _ERROR_LOG_INTERVAL_S:
            self._last_error_log_at = now
            logger.error(message)

    def close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()


class VoiceNotifier:
    """キャップ減少中に、「キャップを補充してください」を繰り返し鳴らす。

    - 減少（steady/blink）になったら、すぐ1回鳴らし、その後 repeat_interval_s ごとに繰り返す
    - 正常に戻ったら止める（鳴っている最中の音は最後まで鳴る）
    - リセット（物理ボタン／PLC信号）が押されたら、その減少が終わるまで鳴らさない。
      赤がまだ見えていても鳴らず、いったん正常に戻ってから次に減少したとき、また鳴り始める

    鳴らす先は output で選ぶ（bsv=報知器へパルス／speaker=スピーカーで再生／both=両方／off=鳴らさない）。
    実行中に切り替えられる。off の間も、リセットのミュートの判定は続ける。
    """

    def __init__(
        self,
        bsv: Optional[BsvPulsePlayer],
        speaker: Optional[SpeakerPlayer],
        repeat_interval_s: float,
        output: str = "bsv",
        volume: float = 80.0,
    ):
        self._bsv = bsv
        self._speaker = speaker
        self._repeat_interval_s = repeat_interval_s
        self._output = "off"
        self.volume = volume
        self.set_output(output)
        self._muted = False
        self._was_active = False
        self._next_play_at: Optional[float] = None

    @property
    def output(self) -> str:
        return self._output

    @property
    def bsv_available(self) -> bool:
        return self._bsv is not None

    @property
    def muted(self) -> bool:
        return self._muted

    @property
    def last_error(self) -> Optional[str]:
        return self._speaker.last_error if self._speaker is not None else None

    def set_output(self, output: str) -> None:
        if output not in OUTPUTS:
            raise ValueError(f"鳴らす先が不正です: {output!r}")
        if output in ("bsv", "both") and self._bsv is None:
            raise ValueError("報知器（BSV）の出力が設定されていません（gpio.voice_output）")
        if output in ("speaker", "both") and self._speaker is None:
            raise ValueError("スピーカーの再生が設定されていません")
        self._output = output

    def set_volume(self, volume: float) -> None:
        if not (0 <= volume <= 100):
            raise ValueError("音量は0〜100で指定してください")
        self.volume = volume

    def update(self, state: str, reset_requested: bool, now: float) -> None:
        if reset_requested:
            # 減少中にリセットされたときだけミュートする（正常時のリセットで次の減少を黙らせない）
            if self._was_active:
                self._muted = True
            self._was_active = False
            self._next_play_at = None
            return

        active = state in _ACTIVE_STATES
        self._was_active = active
        if not active:
            self._muted = False
            self._next_play_at = None
            return
        if self._muted:
            return
        if self._next_play_at is None or now >= self._next_play_at:
            self._next_play_at = now + self._repeat_interval_s
            self.play(now)

    def play(self, now: Optional[float] = None) -> bool:
        """選んだ鳴らし先で1回鳴らす。どれも起動できなければ False。"""
        import time

        now = time.monotonic() if now is None else now
        started = False
        if self._output in ("bsv", "both") and self._bsv is not None:
            started = self._bsv.play() or started
        if self._output in ("speaker", "both") and self._speaker is not None:
            started = self._speaker.play(self.volume, now) or started
        return started

    def close(self) -> None:
        if self._bsv is not None:
            self._bsv.close()
        if self._speaker is not None:
            self._speaker.close()
