from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from datetime import date, datetime, time as dtime, timedelta
from typing import Callable, Optional, Sequence

logger = logging.getLogger(__name__)

_ACTIVE_STATES = ("steady", "blink")
_ERROR_LOG_INTERVAL_S = 30.0

OUTPUTS = ("bsv", "speaker", "both", "off")

# 現在時刻がこれより前なら、時計が合っていない（RTC未設定でネットにも未接続）とみなす
_CLOCK_VALID_FROM = datetime(2026, 1, 1)


class VoiceSchedule:
    """時刻と曜日で、音声の鳴らし方を3つのモードに分ける（純粋なロジック）。

    unlimited  平日の day_start〜day_end：赤が見えている間は、繰り返す
    limited    それ以外（夜間：day_end〜翌day_start）：1回の減少につき max_plays 回で止める
    silent     休日（土日・祝日・手入力の休日）の0:00〜休み明けの weekend_end（weekend_silent のとき）：鳴らさない
               休み明けの朝も silent にして、無人の夜中に鳴るのを避ける

    時計が信用できないときは limited（安全側）。
    """

    def __init__(self, day_start: dtime, day_end: dtime, max_plays: int, weekend_silent: bool,
                 weekend_end: Optional[dtime] = None, holidays: Sequence[date] = (), japan_holidays: bool = False):
        self.day_start = day_start
        self.day_end = day_end
        self.max_plays = max_plays
        self.weekend_silent = weekend_silent
        self.weekend_end = weekend_end if weekend_end is not None else day_start  # 月曜のこの時刻まで無音
        self.holidays = frozenset(holidays)  # 会社の休みなど、手で入れた休日
        self.japan_holidays = japan_holidays  # 日本の祝日（jpholiday が入っているとき）
        self._warned_clock = False
        self._warned_jpholiday = False

    def is_day_off(self, day: date) -> bool:
        """土日、手入力の休日、日本の祝日のどれか。"""
        if day.weekday() >= 5 or day in self.holidays:
            return True
        return self.japan_holidays and self._is_japan_holiday(day)

    def _is_japan_holiday(self, day: date) -> bool:
        try:
            import jpholiday
        except ImportError:
            if not self._warned_jpholiday:
                self._warned_jpholiday = True
                logger.warning("jpholiday が入っていないため、日本の祝日は判定できません（pip install jpholiday）")
            return False
        return bool(jpholiday.is_holiday(day))

    def mode(self, now: datetime) -> str:
        if now < _CLOCK_VALID_FROM:
            if not self._warned_clock:
                self._warned_clock = True
                logger.warning("時計が合っていないようです（%s）。夜間と同じ扱い（回数を制限）にします", now)
            return "limited"
        t = now.time()
        today = now.date()
        # 休日（土日・祝日・手入力の休日）の0:00から、休み明けの weekend_end まで鳴らさない
        if self.weekend_silent and (
            self.is_day_off(today) or (t < self.weekend_end and self.is_day_off(today - timedelta(days=1)))
        ):
            return "silent"
        if self.day_start <= t < self.day_end:
            return "unlimited"
        return "limited"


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
        schedule: Optional[VoiceSchedule] = None,
        clock: Callable[[], datetime] = datetime.now,
        state_path: Optional[str] = None,
        restore_grace_s: float = 60.0,
    ):
        self._bsv = bsv
        self._speaker = speaker
        self._schedule = schedule
        self._clock = clock
        self._mode = "unlimited"
        self._plays = 0  # 今のモードで、この減少のあいだに鳴らした回数
        self._repeat_interval_s = repeat_interval_s
        self._output = "off"
        self.volume = volume
        self.set_output(output)
        self._muted = False
        self._was_active = False
        self._next_play_at: Optional[float] = None
        # ミュートを再起動後も残す。起動直後は検知が安定するまで「減少中」にならないので、
        # 復元したミュートは、猶予時間のあいだ「正常」を見ても解除しない（減少中を見たら通常の扱いに戻る）
        self._state_path = state_path
        self._restore_grace_s = restore_grace_s
        self._restored = self._load_muted()
        self._restore_until: Optional[float] = None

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

    @property
    def schedule_mode(self) -> Optional[str]:
        """今の時刻のモード（unlimited / limited / silent）。時間による制限がなければ None。"""
        return self._schedule.mode(self._clock()) if self._schedule is not None else None

    @property
    def plays_left(self) -> Optional[int]:
        """limited のとき、この減少であと何回鳴るか。それ以外は None。"""
        if self._schedule is None or self.schedule_mode != "limited":
            return None
        return max(0, self._schedule.max_plays - self._plays)

    def set_output(self, output: str) -> None:
        if output not in OUTPUTS:
            raise ValueError(f"鳴らす先が不正です: {output!r}")
        if output in ("bsv", "both") and self._bsv is None:
            raise ValueError("報知器（BSV）の出力が設定されていません（gpio.voice_output）")
        if output in ("speaker", "both") and self._speaker is None:
            raise ValueError("スピーカーの再生が設定されていません")
        self._output = output

    def set_schedule(self, schedule: Optional[VoiceSchedule]) -> None:
        """時刻による制限を、実行中に差し替える（None で制限なし）。"""
        self._schedule = schedule
        self._mode = "unlimited"
        self._plays = 0

    def set_volume(self, volume: float) -> None:
        if not (0 <= volume <= 100):
            raise ValueError("音量は0〜100で指定してください")
        self.volume = volume

    def _load_muted(self) -> bool:
        if self._state_path is None:
            return False
        try:
            with open(self._state_path, encoding="utf-8") as f:
                muted = bool(json.load(f).get("muted", False))
        except FileNotFoundError:
            return False
        except (OSError, ValueError, AttributeError) as exc:
            logger.warning("音声のミュート状態を読めませんでした（無視します）: %s", exc)
            return False
        if muted:
            self._muted = True
            logger.info("リセット済みのミュートを復元しました（赤が消えるまで鳴らしません）")
        return muted

    def _set_muted(self, muted: bool) -> None:
        if muted == self._muted:
            return
        self._muted = muted
        if self._state_path is None:
            return
        try:
            tmp = f"{self._state_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"muted": muted}, f)
            os.replace(tmp, self._state_path)
        except OSError as exc:
            logger.warning("音声のミュート状態を保存できませんでした: %s", exc)

    def update(self, state: str, reset_requested: bool, now: float) -> None:
        if self._restore_until is None:
            self._restore_until = now + self._restore_grace_s
        if reset_requested:
            # 減少中にリセットされたときだけミュートする（正常時のリセットで次の減少を黙らせない）
            self._restored = False
            if self._was_active:
                self._set_muted(True)
            self._was_active = False
            self._next_play_at = None
            return

        active = state in _ACTIVE_STATES
        self._was_active = active
        if active:
            self._restored = False
        if not active:
            if self._restored and now < self._restore_until:
                return  # 再起動直後：検知が安定するまで、復元したミュートを保つ
            self._restored = False
            self._set_muted(False)
            self._next_play_at = None
            self._plays = 0
            return
        if self._muted:
            return

        mode = self._schedule.mode(self._clock()) if self._schedule is not None else "unlimited"
        if mode != self._mode:
            if self._mode == "silent":
                self._next_play_at = None  # 休日が明けたら、すぐ鳴らせるようにする
            self._plays = 0
            self._mode = mode
        if mode == "silent":
            self._next_play_at = None
            return
        if mode == "limited" and self._plays >= self._schedule.max_plays:
            return  # 夜間の上限に達した。赤が消えるまで鳴らさない
        if self._next_play_at is None or now >= self._next_play_at:
            self._next_play_at = now + self._repeat_interval_s
            self._plays += 1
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
