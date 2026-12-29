from __future__ import annotations

import logging
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from capper_monitor.calibration import CalibrationError, CommandQueue, save_calibration, with_threshold
from capper_monitor.camera.factory import create_camera
from capper_monitor.config import AppConfig, ConfigError, RoiConfig, _parse_dates
from capper_monitor.detection.baseline_diff import BaselineDiffDetector
from capper_monitor.detection.color_mask import ColorMaskDetector, learn_hsv_range
from capper_monitor.detection.factory import (
    create_alignment_checker,
    create_detector,
    create_motion_detector,
    create_strategy,
)
from capper_monitor.detection.motion import MotionResult
from capper_monitor.detection.roi import RoiFractional
from capper_monitor.detection.score_filter import ScoreFilter
from capper_monitor.io.gpio import GpioResources, create_gpio_resources
from capper_monitor.logging_setup import log_event
from capper_monitor.notify.voice import BsvPulsePlayer, SpeakerPlayer, VoiceNotifier
from capper_monitor.runtime import SingletonLock, WatchdogNotifier
from capper_monitor.state_machine import AlarmStateMachine, DetectionDebouncer
from capper_monitor.web.frame_buffer import FrameBuffer

logger = logging.getLogger(__name__)

_NO_MOTION = MotionResult(motion_detected=False, ratio=0.0)

# 補充の動き量の「直近ピーク」を出す期間（秒）。しきい値を決める目安としてスマホ画面に出す
_MOTION_PEAK_WINDOW_S = 5.0

# 静止時の動き量の最大値に対する、自動設定しきい値の倍率と下限
_MOTION_AUTO_FACTOR = 2.0
_MOTION_AUTO_MIN = 0.02

# スマホ画面に出す「直近のスコアの最小〜最大」の期間（秒）。しきい値を決める目安
_SCORE_RANGE_WINDOW_S = 60.0

_POWEROFF_COMMAND = ["sudo", "-n", "/usr/bin/systemctl", "poweroff"]

_STRATEGY_LABELS = {"baseline_diff": "基準差分", "edge_density": "エッジ密度", "color_mask": "色マスク"}


_CAMERA_REOPEN_EVERY = 5  # カメラ異常が続くとき、この回数の失敗ごとに開き直す


class App:
    def __init__(self, config: AppConfig, gpio_pin_factory=None, config_path: Optional[str | Path] = None):
        self.config = config
        self._config_path = config_path
        # スマホからの調整で書き換わる検知設定（config自体はfrozenなので別に持つ）
        self._detection_cfg = config.detection
        self.camera = create_camera(config.camera)
        self.detector = create_detector(config.detection)
        self.alignment_checker = (
            create_alignment_checker(config.detection) if config.detection.alignment_check.enabled else None
        )
        self.motion_detector = (
            create_motion_detector(config.detection) if config.detection.refill_detection.enabled else None
        )

        debouncer = DetectionDebouncer(
            config.detection.debounce.on_delay_s, config.detection.debounce.off_delay_s
        )
        blink_interval_s = config.detection.refill_detection.blink_interval_ms / 1000.0
        refill = config.detection.refill_detection
        self.state_machine = AlarmStateMachine(
            debouncer,
            blink_interval_s,
            motion_hold_s=refill.motion_hold_ms / 1000.0,
            motion_enter_s=refill.motion_enter_ms / 1000.0,
        )

        self.gpio: GpioResources = create_gpio_resources(config.gpio, pin_factory=gpio_pin_factory)
        self.frame_buffer: Optional[FrameBuffer] = FrameBuffer() if config.web.enabled else None
        self._calibration_enabled = config.web.enabled and config.web.calibration_enabled
        self._shutdown_enabled = config.web.enabled and config.web.shutdown_enabled
        self._commands: Optional[CommandQueue] = (
            CommandQueue() if self._calibration_enabled or self._shutdown_enabled else None
        )
        self._poweroff = _run_poweroff

        self._lock = SingletonLock(config.app.lock_file_path)
        self._watchdog = WatchdogNotifier(enabled=config.app.watchdog_enabled)

        self._running = False
        self._consecutive_camera_failures = 0
        self._backoff_s = config.app.camera_retry.initial_backoff_s
        self._detection_error_active = False
        self._last_detection_error_log_at = 0.0
        self._last_reason = "startup"
        self._last_score: Optional[float] = None
        self._last_correlation: Optional[float] = None
        self._last_motion: MotionResult = _NO_MOTION
        self._motion_history: deque = deque()
        self._show_mask = False
        v = config.voice
        self.voice: Optional[VoiceNotifier] = None
        self.fault_voice: Optional[VoiceNotifier] = None
        self._camera_open = False
        self._camera_fault = False
        self._schedule_cfg = v.schedule
        if v.enabled:
            bsv = (
                BsvPulsePlayer(self.gpio.voice_output, v.pulse_ms / 1000.0)
                if self.gpio.voice_output is not None
                else None
            )
            self.voice = VoiceNotifier(
                bsv,
                SpeakerPlayer(v.command, v.file),
                v.repeat_interval_s,
                output=v.output,
                volume=v.volume,
                schedule=v.schedule.build() if v.schedule.enabled else None,
                state_path=v.state_file or None,
            )
            # カメラ異常のお知らせ（CH2 とスピーカー用の別の音声）。鳴らす先・音量・時間帯の制限は、キャップ補充の音声と共通
            self.fault_voice = VoiceNotifier(
                BsvPulsePlayer(self.gpio.voice_fault_output, v.pulse_ms / 1000.0)
                if self.gpio.voice_fault_output is not None
                else None,
                SpeakerPlayer(v.command, v.fault_file),
                v.repeat_interval_s,
                output=self._fault_output(v.output),
                volume=v.volume,
                schedule=v.schedule.build() if v.schedule.enabled else None,
            )
        sf = config.detection.score_filter
        self.score_filter = ScoreFilter(sf.window_frames, sf.release_ratio)
        self._last_raw_score: Optional[float] = None
        self._release_threshold: Optional[float] = None
        self._score_history: deque = deque()
        self._roi_hsv: Optional[list] = None

    def run(self, install_signal_handlers: bool = True) -> None:
        self._lock.acquire()
        try:
            self._run_locked(install_signal_handlers)
        finally:
            self._lock.release()

    def _run_locked(self, install_signal_handlers: bool) -> None:
        previous_sigint = previous_sigterm = None
        if install_signal_handlers:
            previous_sigint = signal.signal(signal.SIGINT, self._handle_stop_signal)
            previous_sigterm = signal.signal(signal.SIGTERM, self._handle_stop_signal)
        try:
            self._open_camera()  # 開けなくても止まらない（画面と音でカメラ異常を知らせ、つなぎ直しを試し続ける）
            if self.frame_buffer is not None:
                self._start_web_server()

            self._watchdog.notify_ready()
            logger.info("capper_monitor 起動しました")
            self._running = True
            while self._running:
                loop_start = time.monotonic()
                self._tick()
                self._watchdog.notify_watchdog()
                elapsed = time.monotonic() - loop_start
                remaining = self.config.app.loop_interval_s - elapsed
                if remaining > 0:
                    time.sleep(remaining)
        finally:
            if install_signal_handlers:
                signal.signal(signal.SIGINT, previous_sigint)
                signal.signal(signal.SIGTERM, previous_sigterm)
            self._shutdown()

    def _fault_output(self, output: str) -> str:
        """カメラ異常の音声の鳴らし先。CH2（gpio.voice_fault_output）がないときは、報知器の代わりにスピーカーで鳴らす。"""
        if self.gpio.voice_fault_output is None and output in ("bsv", "both"):
            return "speaker"
        return output

    def _open_camera(self) -> bool:
        try:
            self.camera.open()
        except Exception as exc:  # カメラが外れている・使用中など。落とさずに、あとで開き直す
            log_event(logger, logging.WARNING, "camera_open_failed", error=f"{type(exc).__name__}: {exc}")
            self._close_camera_quietly()
            self._camera_open = False
            return False
        self._camera_open = True
        return True

    def _close_camera_quietly(self) -> None:
        try:
            self.camera.close()
        except Exception as exc:
            logger.debug("カメラを閉じるときのエラー（無視します）: %s", exc)

    def _handle_stop_signal(self, signum, frame) -> None:
        self._running = False

    def _tick(self) -> None:
        frame = self._read_frame_with_retry()
        if frame is None:
            self._drain_commands_without_frame()
            return
        self._process_frame(frame)
        if self._commands is not None:
            self._commands.drain(lambda name, **kwargs: self._handle_command(name, frame, **kwargs))

    # カメラが映っていなくてもできる操作（音・時間帯の設定とシャットダウン）。ほかは映像が要る
    _FRAMELESS_COMMANDS = ("shutdown", "set_voice", "voice_test", "get_schedule", "set_schedule")

    def _drain_commands_without_frame(self) -> None:
        if self._commands is None:
            return

        def handle(name: str, **kwargs) -> dict:
            if name not in self._FRAMELESS_COMMANDS:
                raise CalibrationError("カメラが映っていないため、この操作はできません。カメラの接続を確認してください。")
            return self._handle_command(name, None, **kwargs)

        self._commands.drain(handle)

    def _process_frame(self, frame: np.ndarray) -> None:
        now = time.monotonic()
        reset_requested = self.gpio.reset_button.is_active or self.gpio.plc_reset_input.is_active

        if self.alignment_checker is not None and self.alignment_checker.is_ready:
            alignment = self.alignment_checker.check(frame)
            self._last_correlation = alignment.correlation
            if not alignment.ok:
                log_event(
                    logger, logging.WARNING, "camera_misalignment_detected", correlation=f"{alignment.correlation:.3f}"
                )
                self._apply_reset_only(reset_requested, now)
                # 映像は止めない（スマホで見ながら位置ズレ基準を撮り直せるように）
                self._publish(frame, "camera_misalignment")
                return

        try:
            detection_result = self.detector.detect(frame)
        except RuntimeError as exc:
            self._log_detection_error(str(exc))
            self._apply_reset_only(reset_requested, now)
            self._publish(frame, "detection_error")
            return
        self._clear_detection_error()
        threshold = getattr(self.detector, "threshold", None)
        if threshold is not None:
            filtered = self.score_filter.update(detection_result.score, threshold)
            line_visible = filtered.line_visible
            self._last_score = filtered.score
            self._release_threshold = filtered.release_threshold
        else:
            line_visible = detection_result.line_visible
            self._last_score = detection_result.score
        self._last_raw_score = detection_result.score
        self._record_score(detection_result.score, now)
        if isinstance(self.detector, ColorMaskDetector):
            self._roi_hsv = _median_hsv(self._detection_cfg.roi, frame)

        motion_result = self.motion_detector.detect(frame) if self.motion_detector is not None else _NO_MOTION
        self._record_motion(motion_result, now)

        result = self.state_machine.update(
            raw_line_visible=line_visible,
            motion_detected=motion_result.motion_detected,
            reset_requested=reset_requested,
            now=now,
        )
        self.gpio.alarm_output.set(result.output_on)
        self._update_voice(reset_requested, now)

        if result.transitioned:
            self._last_reason = result.reason
            log_event(
                logger,
                logging.INFO,
                "alarm_state_changed",
                state=result.state.value,
                reason=result.reason,
                score=f"{detection_result.score:.4f}",
                motion=motion_result.motion_detected,
            )

        self._publish(frame, self._last_reason)

    def _update_voice(self, reset_requested: bool, now: float) -> None:
        if self.voice is not None:
            self.voice.update(self.state_machine.state.value, reset_requested, now)

    def _apply_reset_only(self, reset_requested: bool, now: float) -> None:
        """検知結果を信用できないフレーム（位置ズレ・検知エラー）でも、リセットだけは
        常に独立して効かせる。デバウンサには触れずNORMALへ即座に強制する。"""
        if not reset_requested:
            return
        result = self.state_machine.force_normal(reason="reset")
        self.gpio.alarm_output.set(result.output_on)
        self._update_voice(True, now)
        if result.transitioned:
            self._last_reason = result.reason
            log_event(
                logger, logging.INFO, "alarm_state_changed", state=result.state.value, reason=result.reason
            )

    def _log_detection_error(self, message: str) -> None:
        now = time.monotonic()
        if not self._detection_error_active:
            log_event(logger, logging.ERROR, "detection_error", message=message)
            self._detection_error_active = True
            self._last_detection_error_log_at = now
        elif now - self._last_detection_error_log_at >= 30.0:
            log_event(logger, logging.ERROR, "detection_error_persisting", message=message)
            self._last_detection_error_log_at = now

    def _clear_detection_error(self) -> None:
        if self._detection_error_active:
            log_event(logger, logging.INFO, "detection_error_cleared")
            self._detection_error_active = False

    def _record_motion(self, result: MotionResult, now: float) -> None:
        self._last_motion = result
        self._motion_history.append((now, result.ratio))
        while self._motion_history and now - self._motion_history[0][0] > _MOTION_PEAK_WINDOW_S:
            self._motion_history.popleft()

    def _record_score(self, score: float, now: float) -> None:
        self._score_history.append((now, score))
        while self._score_history and now - self._score_history[0][0] > _SCORE_RANGE_WINDOW_S:
            self._score_history.popleft()

    def _reset_score_tracking(self) -> None:
        """ROI・しきい値・色・検知器を変えたら、変更前のスコアを判定や表示に混ぜない。"""
        self.score_filter.clear()
        self._score_history.clear()

    def _motion_peak(self) -> float:
        return max((ratio for _, ratio in self._motion_history), default=0.0)

    def _publish(self, frame: Optional[np.ndarray], reason: str) -> None:
        if self.frame_buffer is None:
            return
        web_cfg = self.config.web
        # 解像度が高いと縮小とJPEG化の負荷が大きいので、誰も見ていないときは作らない（カメラ異常で映像がないときも作らない）
        if frame is not None and self.frame_buffer.has_viewers():
            resized = cv2.resize(frame, (web_cfg.stream_width, web_cfg.stream_height))
            self._draw_overlay(resized)
            self._draw_mask_view(resized)
            ok, buf = cv2.imencode(".jpg", resized, [int(cv2.IMWRITE_JPEG_QUALITY), web_cfg.jpeg_quality])
            if ok:
                self.frame_buffer.update_frame(buf.tobytes())

        cfg = self._detection_cfg
        self.frame_buffer.update_status(
            state=self.state_machine.state.value,
            reason=reason,
            timestamp=time.time(),
            camera_fault=self._camera_fault,
            score=self._last_score,
            score_raw=self._last_raw_score,
            score_min_60s=min((s for _, s in self._score_history), default=None),
            score_max_60s=max((s for _, s in self._score_history), default=None),
            release_threshold=self._release_threshold,
            threshold=getattr(self.detector, "threshold", None),
            detector=getattr(self.detector, "strategy_name", type(self.detector).__name__),
            configured_strategy=cfg.strategy,
            baseline_ready=isinstance(self.detector, BaselineDiffDetector) and self.detector.is_ready,
            alignment_ready=self.alignment_checker is not None and self.alignment_checker.is_ready,
            alignment_correlation=self._last_correlation,
            calibration_enabled=self._calibration_enabled,
            shutdown_enabled=self._shutdown_enabled,
            voice_enabled=self.voice is not None,
            voice_muted=self.voice.muted if self.voice is not None else False,
            voice_output=self.voice.output if self.voice is not None else None,
            voice_volume=self.voice.volume if self.voice is not None else None,
            voice_bsv_available=self.voice.bsv_available if self.voice is not None else False,
            voice_error=self.voice.last_error if self.voice is not None else None,
            voice_schedule_mode=self.voice.schedule_mode if self.voice is not None else None,
            voice_plays_left=self.voice.plays_left if self.voice is not None else None,
            roi={"x": cfg.roi.x, "y": cfg.roi.y, "w": cfg.roi.w, "h": cfg.roi.h},
            color_hsv=list(self.detector.hsv_range[0]) + list(self.detector.hsv_range[1])
            if isinstance(self.detector, ColorMaskDetector)
            else None,
            roi_hsv=self._roi_hsv,
            show_mask=self._show_mask,
            motion_enabled=self.motion_detector is not None,
            motion_ratio=self._last_motion.ratio,
            motion_peak=self._motion_peak(),
            motion_threshold=cfg.refill_detection.motion_ratio,
            motion_detected=self._last_motion.motion_detected,
            motion_roi=_roi_dict(cfg.refill_detection.roi),
        )

    def _draw_mask_view(self, image: np.ndarray) -> None:
        """色マスク方式で「赤として数えている部分」を緑に塗って見せる（調整用）。"""
        if not self._show_mask or not isinstance(self.detector, ColorMaskDetector):
            return
        x0, y0, x1, y1 = RoiFractional(*_roi_tuple(self._detection_cfg.roi)).to_pixels(image.shape)
        region = image[y0:y1, x0:x1]
        mask = self.detector.mask_of(region) > 0
        region[mask] = (0.35 * region[mask] + 0.65 * np.array((0, 255, 0))).astype(np.uint8)

    def _draw_overlay(self, image: np.ndarray) -> None:
        cfg = self._detection_cfg
        _draw_roi(image, cfg.roi, (255, 200, 0), "ROI")
        if self.alignment_checker is not None:
            _draw_roi(image, cfg.alignment_check.roi, (255, 0, 255), "ALIGN")
        if self.motion_detector is not None and cfg.refill_detection.roi is not None:
            _draw_roi(image, cfg.refill_detection.roi, (0, 200, 0), "MOTION")

    def _handle_command(self, name: str, frame: np.ndarray, **kwargs) -> dict:
        handlers = {
            "set_roi": self._cmd_set_roi,
            "set_threshold": self._cmd_set_threshold,
            "set_motion_roi": self._cmd_set_motion_roi,
            "set_motion_ratio": self._cmd_set_motion_ratio,
            "auto_motion_ratio": self._cmd_auto_motion_ratio,
            "pick_color": self._cmd_pick_color,
            "toggle_mask": self._cmd_toggle_mask,
            "voice_test": self._cmd_voice_test,
            "set_voice": self._cmd_set_voice,
            "get_schedule": self._cmd_get_schedule,
            "set_schedule": self._cmd_set_schedule,
            "capture_baseline": self._cmd_capture_baseline,
            "capture_alignment": self._cmd_capture_alignment,
            "save": self._cmd_save,
        }
        if name == "shutdown":
            if not self._shutdown_enabled:
                raise CalibrationError("シャットダウン機能は無効です（web.shutdown_enabled: false）")
            return self._cmd_shutdown(frame)
        handler = handlers.get(name)
        if handler is None:
            raise CalibrationError(f"未知の操作です: {name}")
        if not self._calibration_enabled:
            raise CalibrationError("調整機能は無効です（web.calibration_enabled: false）")
        return handler(frame, **kwargs)

    def _cmd_set_motion_roi(self, frame: np.ndarray, x: float, y: float, w: float, h: float) -> dict:
        if self.motion_detector is None:
            raise CalibrationError("補充の動き検知（detection.refill_detection）が無効です")
        roi = RoiConfig(x=x, y=y, w=w, h=h)
        try:
            roi.validate("roi")
        except ConfigError as exc:
            raise CalibrationError(str(exc)) from exc
        refill = replace(self._detection_cfg.refill_detection, roi=roi)
        self._detection_cfg = replace(self._detection_cfg, refill_detection=refill)
        self.motion_detector = create_motion_detector(self._detection_cfg)
        self._motion_history.clear()
        log_event(logger, logging.INFO, "calibration_motion_roi_updated", x=f"{x:.3f}", y=f"{y:.3f}", w=f"{w:.3f}", h=f"{h:.3f}")
        return {"message": "補充の動きを見る範囲を更新しました。「保存」で確定してください。"}

    def _cmd_set_motion_ratio(self, frame: np.ndarray, value: float) -> dict:
        if self.motion_detector is None:
            raise CalibrationError("補充の動き検知（detection.refill_detection）が無効です")
        if not (0.0 < value < 1.0):
            raise CalibrationError("動きのしきい値は0より大きく1より小さい値にしてください")
        refill = replace(self._detection_cfg.refill_detection, motion_ratio=value)
        self._detection_cfg = replace(self._detection_cfg, refill_detection=refill)
        self.motion_detector.motion_ratio = value
        log_event(logger, logging.INFO, "calibration_motion_ratio_updated", value=f"{value:.4f}")
        return {"message": f"動きのしきい値を {value:.4f} にしました。「保存」で確定してください。"}

    def _cmd_voice_test(self, frame: np.ndarray) -> dict:
        if self.voice is None:
            raise CalibrationError("音声が無効です（voice.enabled: false）")
        output = self.voice.output
        if output == "off":
            raise CalibrationError("鳴らす先が「なし」になっています。鳴らす先を選んでからもう一度押してください。")
        if not self.voice.play():
            raise CalibrationError("前の音声を再生中です。終わってからもう一度押してください。")
        targets = {
            "bsv": "音声報知器（BSV）へ信号を送りました。鳴らない場合は、配線・電源・SDカード・音量を確認してください。",
            "speaker": "スピーカーで再生を始めました。聞こえない場合は、スピーカーの接続（Bluetooth）と音量を確認してください。",
            "both": "報知器（BSV）とスピーカーの両方で鳴らしました。",
        }
        return {"message": targets[output]}

    def _cmd_set_voice(self, frame: np.ndarray, output: str, volume: float) -> dict:
        if self.voice is None:
            raise CalibrationError("音声が無効です（voice.enabled: false）")
        try:
            self.voice.set_output(output)
            self.voice.set_volume(float(volume))
            if self.fault_voice is not None:
                self.fault_voice.set_output(self._fault_output(output))
                self.fault_voice.set_volume(float(volume))
        except ValueError as exc:
            raise CalibrationError(str(exc)) from exc
        log_event(logger, logging.INFO, "calibration_voice_updated", output=output, volume=f"{float(volume):g}")
        labels = {"bsv": "報知器（BSV）", "speaker": "スピーカー", "both": "報知器とスピーカーの両方", "off": "なし"}
        return {
            "message": f"鳴らす先を「{labels[output]}」、スピーカーの音量を {float(volume):g}% にしました。「保存」で確定してください。"
        }

    def _cmd_get_schedule(self, frame: np.ndarray) -> dict:
        c = self._schedule_cfg
        return {
            "voice_enabled": self.voice is not None,
            "schedule": {
                "enabled": c.enabled,
                "day_start": _hhmm_text(c.day_start),
                "day_end": _hhmm_text(c.day_end),
                "after_hours_max_plays": c.after_hours_max_plays,
                "weekend_silent": c.weekend_silent,
                "weekend_end": _hhmm_text(c.weekend_end),
                "japan_holidays": c.japan_holidays,
                "holidays": list(c.holidays),
            },
        }

    def _cmd_set_schedule(
        self,
        frame: np.ndarray,
        enabled: bool,
        day_start: str,
        day_end: str,
        after_hours_max_plays: int,
        weekend_silent: bool,
        weekend_end: str,
        japan_holidays: bool = True,
        holidays: Optional[list] = None,
    ) -> dict:
        if self.voice is None:
            raise CalibrationError("音声が無効です（voice.enabled: false）")
        try:
            candidate = replace(
                self._schedule_cfg,
                enabled=bool(enabled),
                day_start=_hhmm_text(day_start),
                day_end=_hhmm_text(day_end),
                after_hours_max_plays=int(after_hours_max_plays),
                weekend_silent=bool(weekend_silent),
                weekend_end=_hhmm_text(weekend_end),
                japan_holidays=bool(japan_holidays),
                holidays=tuple(d.isoformat() for d in _parse_dates(holidays or [], "休日")),
            )
            replace(candidate, enabled=True).validate()  # 無効のまま保存する場合も、値は検証する
        except ConfigError as exc:
            raise CalibrationError(str(exc)) from exc
        if self._config_path is None:
            raise CalibrationError("設定ファイルの場所が分からないため保存できません")
        save_calibration(
            self._config_path,
            voice_schedule={
                "enabled": candidate.enabled,
                "day_start": candidate.day_start,
                "day_end": candidate.day_end,
                "after_hours_max_plays": candidate.after_hours_max_plays,
                "weekend_silent": candidate.weekend_silent,
                "weekend_end": candidate.weekend_end,
                "japan_holidays": candidate.japan_holidays,
                "holidays": list(candidate.holidays),
            },
        )
        self._schedule_cfg = candidate
        self.voice.set_schedule(candidate.build() if candidate.enabled else None)
        if self.fault_voice is not None:
            self.fault_voice.set_schedule(candidate.build() if candidate.enabled else None)
        log_event(logger, logging.INFO, "voice_schedule_updated", enabled=candidate.enabled)
        return {"message": "保存しました。すぐに反映され、再起動後もこの設定で動作します。"}

    def _cmd_toggle_mask(self, frame: np.ndarray) -> dict:
        if not isinstance(self.detector, ColorMaskDetector):
            raise CalibrationError("色マスク方式ではないため、赤判定の表示は使えません")
        self._show_mask = not self._show_mask
        return {"message": "赤として数えている部分を緑で表示します。" if self._show_mask else "赤判定の表示を消しました。"}

    def _cmd_pick_color(self, frame: np.ndarray, x: float, y: float, w: float, h: float) -> dict:
        """テープの上を囲んだ範囲の色から、検知する色の範囲を作り直す。"""
        if not isinstance(self.detector, ColorMaskDetector):
            raise CalibrationError("色マスク方式ではないため、色は登録できません")
        roi = RoiConfig(x=x, y=y, w=w, h=h)
        try:
            roi.validate("範囲")
        except ConfigError as exc:
            raise CalibrationError(str(exc)) from exc
        sample = RoiFractional(x, y, w, h).crop(frame)
        try:
            lower, upper = learn_hsv_range(sample)
        except ValueError as exc:
            raise CalibrationError(str(exc)) from exc
        self.detector.set_hsv_range(lower, upper)
        self._reset_score_tracking()
        cm = replace(self._detection_cfg.color_mask, hsv_lower=lower, hsv_upper=upper)
        self._detection_cfg = replace(self._detection_cfg, color_mask=cm)
        score = self.detector.detect(frame).score
        log_event(logger, logging.INFO, "calibration_color_picked", lower=list(lower), upper=list(upper))
        return {
            "message": (
                f"テープの色を登録しました（色相 {lower[0]}〜{upper[0]}、彩度 {lower[1]}以上、明度 {lower[2]}以上）。"
                f"今のスコアは {score:.4f} です。テープが見えないときのスコアが小さくなることを確認し、"
                "「しきい値を適用」と「保存」を行ってください。"
            )
        }

    def _cmd_auto_motion_ratio(self, frame: np.ndarray) -> dict:
        """補充も人の出入りもしていない状態の動き量（直近5秒の最大）から、しきい値を決める。"""
        if self.motion_detector is None:
            raise CalibrationError("補充の動き検知（detection.refill_detection）が無効です")
        if not self._motion_history or self._motion_history[-1][0] - self._motion_history[0][0] < 2.0:
            raise CalibrationError("動き量がまだ測れていません。数秒待ってからもう一度押してください。")
        peak = self._motion_peak()
        value = min(0.9, max(_MOTION_AUTO_MIN, round(peak * _MOTION_AUTO_FACTOR, 3)))
        result = self._cmd_set_motion_ratio(frame, value)
        result["message"] = (
            f"静止時の動き量（最大 {peak:.3f}）から、しきい値を {value:.3f} にしました。"
            "補充して点滅するか確認し、「保存」で確定してください。"
        )
        return result

    def _cmd_shutdown(self, frame: np.ndarray) -> dict:
        # 停止中にPLCへ「キャップ減少」を出しっぱなしにしないよう、先に出力をOFFにする
        self.gpio.alarm_output.set(False)
        if self.voice is not None:
            self.voice.close()
        if self.fault_voice is not None:
            self.fault_voice.close()
        log_event(logger, logging.WARNING, "shutdown_requested")
        self._poweroff()
        return {
            "message": "シャットダウンを開始しました。約20秒後、ラズパイの緑LEDが消えてから電源を抜いてください。"
        }

    def _cmd_set_roi(self, frame: np.ndarray, x: float, y: float, w: float, h: float) -> dict:
        roi = RoiConfig(x=x, y=y, w=w, h=h)
        try:
            roi.validate("roi")
        except ConfigError as exc:
            raise CalibrationError(str(exc)) from exc
        self._detection_cfg = replace(self._detection_cfg, roi=roi)
        # 保存済みの基準画像は旧ROIのサイズなので読み込まない
        self.detector = create_detector(self._detection_cfg, load_reference=False)
        self._reset_score_tracking()
        log_event(logger, logging.INFO, "calibration_roi_updated", x=f"{x:.3f}", y=f"{y:.3f}", w=f"{w:.3f}", h=f"{h:.3f}")
        message = "ROIを更新しました。"
        if self._detection_cfg.strategy == "baseline_diff":
            message += "キャップ満杯の状態で「基準フレーム撮影」を押してください。"
        return {"message": message}

    def _cmd_set_threshold(self, frame: np.ndarray, value: float) -> dict:
        if not (0.0 < value < 1.0):
            raise CalibrationError("しきい値は0より大きく1より小さい値にしてください")
        name = self.detector.strategy_name
        self._detection_cfg = with_threshold(self._detection_cfg, name, value)
        self.detector.threshold = value
        self._reset_score_tracking()
        log_event(logger, logging.INFO, "calibration_threshold_updated", detector=name, value=f"{value:.4f}")
        return {"message": f"しきい値を {value:.4f} にしました（{_STRATEGY_LABELS.get(name, name)}）"}

    def _cmd_capture_baseline(self, frame: np.ndarray) -> dict:
        cfg = self._detection_cfg
        if cfg.strategy != "baseline_diff":
            raise CalibrationError("detection.strategy が baseline_diff ではないため、基準フレームは使いません")
        count = cfg.baseline_diff.num_calibration_frames
        frames = [frame]
        for _ in range(count * 3):
            if len(frames) >= count:
                break
            next_frame = self.camera.read()
            if next_frame is not None:
                frames.append(next_frame)
        detector = create_strategy("baseline_diff", cfg, load_reference=False)
        detector.build_reference_from_frames(frames)
        self.detector = detector
        self._reset_score_tracking()
        log_event(logger, logging.INFO, "calibration_baseline_captured", frames=len(frames))
        return {"message": f"基準フレームを{len(frames)}枚撮影しました。「保存」で確定してください。"}

    def _cmd_capture_alignment(self, frame: np.ndarray) -> dict:
        if self.alignment_checker is None:
            raise CalibrationError("位置ズレ検知（detection.alignment_check）が無効です")
        self.alignment_checker.build_reference_from_frame(frame)
        log_event(logger, logging.INFO, "calibration_alignment_captured")
        return {"message": "位置ズレ検知の基準を撮影しました。「保存」で確定してください。"}

    def _cmd_save(self, frame: np.ndarray) -> dict:
        if self._config_path is None:
            raise CalibrationError("設定ファイルの場所が分からないため保存できません")
        cfg = self._detection_cfg
        if cfg.strategy == "baseline_diff":
            if not (isinstance(self.detector, BaselineDiffDetector) and self.detector.is_ready):
                raise CalibrationError(
                    "基準フレームが未撮影です。キャップ満杯の状態で「基準フレーム撮影」を押してから保存してください。"
                )
            self.detector.save_reference(cfg.baseline_diff.reference_path)
        if self.alignment_checker is not None and self.alignment_checker.is_ready:
            self.alignment_checker.save_reference(cfg.alignment_check.reference_path)
        save_calibration(
            self._config_path,
            roi=cfg.roi,
            thresholds={
                "edge_density": cfg.edge_density.density_threshold,
                "baseline_diff": cfg.baseline_diff.density_threshold,
                "color_mask": cfg.color_mask.pixel_ratio_threshold,
            },
            motion_roi=cfg.refill_detection.roi,
            motion_ratio=cfg.refill_detection.motion_ratio,
            color_hsv=(cfg.color_mask.hsv_lower, cfg.color_mask.hsv_upper),
            voice=(self.voice.output, int(self.voice.volume)) if self.voice is not None else None,
        )
        log_event(logger, logging.INFO, "calibration_saved", path=self._config_path)
        return {"message": "保存しました。再起動後もこの設定で動作します。"}

    def _read_frame_with_retry(self) -> Optional[np.ndarray]:
        retry_cfg = self.config.app.camera_retry
        frame = None
        if self._camera_open or self._open_camera():
            frame = self.camera.read()

        if frame is not None:
            if self._consecutive_camera_failures >= retry_cfg.fault_after_failures:
                log_event(logger, logging.INFO, "camera_recovered")
                if self.gpio.fault_output is not None:
                    self.gpio.fault_output.set(False)
            self._consecutive_camera_failures = 0
            self._camera_fault = False
            self._backoff_s = retry_cfg.initial_backoff_s
            self._update_fault_voice()
            return frame

        self._consecutive_camera_failures += 1
        failures = self._consecutive_camera_failures
        if failures == retry_cfg.fault_after_failures:
            log_event(logger, logging.CRITICAL, "camera_fault", consecutive_failures=failures)
            if self.gpio.fault_output is not None:
                self.gpio.fault_output.set(True)
        else:
            log_event(
                logger,
                logging.WARNING,
                "camera_read_failed",
                backoff_s=f"{self._backoff_s:.2f}",
                consecutive_failures=failures,
            )
        self._camera_fault = failures >= retry_cfg.fault_after_failures
        # 異常が続くときは、カメラを開き直して復旧を試す（つなぎ直したあと、再起動なしで戻れるように）
        if self._camera_fault and (failures - retry_cfg.fault_after_failures) % _CAMERA_REOPEN_EVERY == 0:
            self._close_camera_quietly()
            self._camera_open = False
        self._update_fault_voice()
        self._publish(None, "camera_fault")

        self._sleep_serving_commands(self._backoff_s)
        self._backoff_s = min(self._backoff_s * 2, retry_cfg.max_backoff_s)
        return None

    def _sleep_serving_commands(self, seconds: float) -> None:
        """待っている間も、スマホからの音・時間帯の設定やシャットダウンに応える（待ちが長いと通信が切れるため）。"""
        deadline = time.monotonic() + seconds
        while self._running and (remaining := deadline - time.monotonic()) > 0:
            self._drain_commands_without_frame()
            time.sleep(min(0.2, remaining))

    def _update_fault_voice(self) -> None:
        if self.fault_voice is None:
            return
        reset_requested = self.gpio.reset_button.is_active or self.gpio.plc_reset_input.is_active
        self.fault_voice.update("steady" if self._camera_fault else "normal", reset_requested, time.monotonic())

    def _start_web_server(self) -> None:
        from capper_monitor.web.server import create_app, run_server

        app = create_app(self.frame_buffer, self.config.web, commands=self._commands)
        thread = threading.Thread(
            target=run_server,
            args=(app, self.config.web.host, self.config.web.port),
            daemon=True,
            name="capper-monitor-web",
        )
        thread.start()
        log_event(
            logger,
            logging.INFO,
            "web_server_started",
            port=self.config.web.port,
            calibration_enabled=self._commands is not None,
        )

    def _shutdown(self) -> None:
        try:
            if self.voice is not None:
                self.voice.close()
            if self.fault_voice is not None:
                self.fault_voice.close()
            self.gpio.alarm_output.set(False)
            if self.gpio.fault_output is not None:
                self.gpio.fault_output.set(False)
        finally:
            self.camera.close()
            self.gpio.close()
            self._watchdog.close()
        logger.info("capper_monitor を安全に終了しました")


def _draw_roi(image: np.ndarray, roi_cfg, color, label: str) -> None:
    # 枠線と文字の大きさは、幅640の映像を基準に、映像の幅に比例させる（高解像度でも同じ見た目にする）
    scale = max(1.0, image.shape[1] / 640.0)
    thickness = max(2, round(2 * scale))
    x0, y0, x1, y1 = RoiFractional(roi_cfg.x, roi_cfg.y, roi_cfg.w, roi_cfg.h).to_pixels(image.shape)
    cv2.rectangle(image, (x0, y0), (x1 - 1, y1 - 1), color, thickness)
    cv2.putText(
        image, label, (x0 + 3, max(y0 - round(6 * scale), round(18 * scale))),
        cv2.FONT_HERSHEY_SIMPLEX, 0.7 * scale, color, thickness,
    )


def _roi_dict(roi) -> Optional[dict]:
    return None if roi is None else {"x": roi.x, "y": roi.y, "w": roi.w, "h": roi.h}


def _hhmm_text(value) -> str:
    """"17:00" や 1020（引用符なしで読まれた値）を "HH:MM" にそろえる。"""
    from capper_monitor.config import _parse_hhmm

    t = _parse_hhmm(value, "時刻")
    return f"{t.hour:02d}:{t.minute:02d}"


def _run_poweroff() -> None:
    """sudoers で許可された `systemctl poweroff` だけを、パスワードなしで実行する。"""
    hint = "README の「シャットダウン用の sudo 設定」を行ったか確認してください。"
    try:
        result = subprocess.run(_POWEROFF_COMMAND, capture_output=True, text=True, timeout=10)
    except FileNotFoundError as exc:
        raise CalibrationError(f"sudo が見つかりません。{hint}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CalibrationError("シャットダウンの実行が時間内に終わりませんでした。") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise CalibrationError(f"シャットダウンを実行できませんでした（{detail}）。{hint}")


def _roi_tuple(roi) -> tuple:
    return (roi.x, roi.y, roi.w, roi.h)


def _median_hsv(roi_cfg, frame: np.ndarray) -> Optional[list]:
    """ROI内の色の中央値（H,S,V）。赤が0/180をまたぐため、色相は90ずらして集計してから戻す。"""
    crop = RoiFractional(*_roi_tuple(roi_cfg)).crop(frame)
    if crop.size == 0:
        return None
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV).reshape(-1, 3)
    hue = (int(np.median((hsv[:, 0].astype(int) + 90) % 180)) - 90) % 180
    return [hue, int(np.median(hsv[:, 1])), int(np.median(hsv[:, 2]))]
