from __future__ import annotations

import logging
import subprocess
from typing import Callable, Optional, Sequence

logger = logging.getLogger(__name__)

_ERROR_LOG_INTERVAL_S = 30.0

_ACTIVE_STATES = ("steady", "blink")


class VoiceNotifier:
    """キャップ減少中に「キャップを補充してください」の音声を繰り返し再生する。

    - 減少（steady/blink）になったら、すぐ1回鳴らし、その後 repeat_interval_s ごとに繰り返す
    - 正常に戻ったら止める（再生中の音は最後まで鳴らす）
    - リセット（物理ボタン／PLC信号）が押されたら、その減少が終わるまで鳴らさない。
      赤がまだ見えていても鳴らず、いったん正常に戻ってから次に減少したとき、また鳴り始める
    再生は外部コマンド（aplay等）を起動するだけで待たないので、検知ループを止めない。
    再生の失敗（スピーカー未接続など）はログに出すだけで、検知は続ける。
    """

    def __init__(
        self,
        file: str,
        command: Sequence[str],
        repeat_interval_s: float,
        popen: Callable[..., "subprocess.Popen"] = subprocess.Popen,
    ):
        self._argv = [*command, file]
        self._repeat_interval_s = repeat_interval_s
        self._popen = popen
        self._proc: Optional["subprocess.Popen"] = None
        self._muted = False
        self._was_active = False
        self._next_play_at: Optional[float] = None
        self._last_error_log_at: Optional[float] = None
        self.last_error: Optional[str] = None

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
            self.play(now)

    def play(self, now: float) -> bool:
        """再生を始める。前の再生が終わっていなければ重ねずに見送る。"""
        self._check_previous(now)
        if self._proc is not None and self._proc.poll() is None:
            return False
        try:
            self._proc = self._popen(
                self._argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
        except OSError as exc:
            self._proc = None
            self._report_error(f"音声を再生できません（{self._argv[0]}）: {exc}", now)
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
