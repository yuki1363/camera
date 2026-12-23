from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_ACTIVE_STATES = ("steady", "blink")


class VoiceNotifier:
    """キャップ減少中に、音声報知器（パトライト BSV-24N）へパルスを送って
    「キャップを補充してください」を繰り返し鳴らす。

    - 減少（steady/blink）になったら、すぐ1回パルスを送り、その後 repeat_interval_s ごとに繰り返す
    - 正常に戻ったら止める（鳴っている最中の音は最後まで鳴る）
    - リセット（物理ボタン／PLC信号）が押されたら、その減少が終わるまで鳴らさない。
      赤がまだ見えていても鳴らず、いったん正常に戻ってから次に減少したとき、また鳴り始める

    報知器は「動作モードA」（パルスで1回再生、保持すると繰り返し、再生中は入力無効）で使う。
    パルスの終了（出力OFF）は別スレッドのタイマーで行い、メインループが止まっても
    信号がONのまま残って繰り返し再生にならないようにする。
    """

    def __init__(
        self,
        output,
        repeat_interval_s: float,
        pulse_s: float,
        timer_factory: Callable[..., threading.Timer] = threading.Timer,
    ):
        self._output = output
        self._repeat_interval_s = repeat_interval_s
        self._pulse_s = pulse_s
        self._timer_factory = timer_factory
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None
        self._pulsing = False
        self._muted = False
        self._was_active = False
        self._next_play_at: Optional[float] = None

    @property
    def muted(self) -> bool:
        return self._muted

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
            self.play()

    def play(self) -> bool:
        """報知器へパルスを1回送る。前のパルスが終わっていなければ重ねずに見送る。"""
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
