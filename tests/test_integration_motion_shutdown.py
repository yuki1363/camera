import pytest

from capper_monitor.app import App
from capper_monitor.calibration import CalibrationError
from capper_monitor.config import RoiConfig, load_config
from tests.helpers import make_frame
from tests.test_integration_calibration import CONFIG_YAML

MOTION_YAML = CONFIG_YAML.replace(
    "  refill_detection:\n    enabled: false", "  refill_detection:\n    enabled: true"
).replace("  calibration_enabled: true", "  calibration_enabled: true\n  shutdown_enabled: true")


def make_app(tmp_path, yaml_text):
    path = tmp_path / "config.yaml"
    path.write_text(yaml_text.format(lock_path=str(tmp_path / "lock")), encoding="utf-8")
    return App(load_config(path), config_path=path), path


@pytest.fixture
def app(tmp_path):
    app, _ = make_app(tmp_path, MOTION_YAML)
    yield app
    app.gpio.close()


def test_motion_roi_and_ratio_commands_update_detector_and_config(app):
    app._handle_command("set_motion_roi", make_frame(), x=0.2, y=0.3, w=0.4, h=0.5)
    app._handle_command("set_motion_ratio", make_frame(), value=0.02)
    refill = app._detection_cfg.refill_detection
    assert refill.roi == RoiConfig(x=0.2, y=0.3, w=0.4, h=0.5)
    assert refill.motion_ratio == 0.02
    assert app.motion_detector.motion_ratio == 0.02


@pytest.mark.parametrize("value", [0.0, 1.0, 1.5])
def test_motion_ratio_out_of_range_is_rejected(app, value):
    with pytest.raises(CalibrationError):
        app._handle_command("set_motion_ratio", make_frame(), value=value)


def test_invalid_motion_roi_is_rejected(app):
    with pytest.raises(CalibrationError):
        app._handle_command("set_motion_roi", make_frame(), x=0.8, y=0.1, w=0.5, h=0.2)


def test_motion_settings_survive_save_and_reload(app, tmp_path):
    frame = make_frame()
    app._handle_command("set_motion_roi", frame, x=0.2, y=0.3, w=0.4, h=0.5)
    app._handle_command("set_motion_ratio", frame, value=0.02)
    app._handle_command("set_threshold", frame, value=0.04)
    app._handle_command("capture_alignment", frame)
    app._handle_command("capture_baseline", frame)
    app._handle_command("save", frame)
    refill = load_config(tmp_path / "config.yaml").detection.refill_detection
    assert refill.roi == RoiConfig(x=0.2, y=0.3, w=0.4, h=0.5)
    assert refill.motion_ratio == 0.02


def test_status_reports_motion_fields(app):
    app._process_frame(make_frame())
    app._publish(make_frame(), "test")
    status = app.frame_buffer.get_status()
    assert status["motion_enabled"] is True
    assert status["motion_threshold"] == 0.05
    assert status["motion_ratio"] == 0.0
    assert status["motion_peak"] == 0.0
    assert status["motion_roi"] is None
    assert status["shutdown_enabled"] is True


def test_shutdown_turns_output_off_then_powers_off(app):
    calls = []
    app._poweroff = lambda: calls.append(app.gpio.alarm_output.is_on)
    app.gpio.alarm_output.set(True)
    result = app._handle_command("shutdown", make_frame())
    assert calls == [False]  # 電源を切る時点でアラーム出力はOFF
    assert "シャットダウン" in result["message"]


def test_shutdown_failure_is_reported_and_output_stays_off(app):
    def deny():
        raise CalibrationError("シャットダウンを実行できませんでした")

    app._poweroff = deny
    with pytest.raises(CalibrationError, match="実行できませんでした"):
        app._handle_command("shutdown", make_frame())
    assert app.gpio.alarm_output.is_on is False


def test_shutdown_is_refused_when_disabled(tmp_path):
    app, _ = make_app(tmp_path, MOTION_YAML.replace("shutdown_enabled: true", "shutdown_enabled: false"))
    try:
        app._poweroff = lambda: pytest.fail("must not power off")
        with pytest.raises(CalibrationError):
            app._handle_command("shutdown", make_frame())
    finally:
        app.gpio.close()


def test_calibration_commands_are_refused_when_only_shutdown_is_enabled(tmp_path):
    app, _ = make_app(tmp_path, MOTION_YAML.replace("calibration_enabled: true", "calibration_enabled: false"))
    try:
        with pytest.raises(CalibrationError):
            app._handle_command("set_threshold", make_frame(), value=0.04)
        app._poweroff = lambda: None
        assert app._handle_command("shutdown", make_frame())["message"]
    finally:
        app.gpio.close()


def feed_motion(app, ratios, step=1.0):
    """動き量の履歴（時刻, 比率）を直接入れる。"""
    from capper_monitor.detection.motion import MotionResult

    for i, ratio in enumerate(ratios):
        app._record_motion(MotionResult(motion_detected=False, ratio=ratio), now=100.0 + i * step)


def test_auto_motion_ratio_uses_twice_the_idle_peak(app):
    feed_motion(app, [0.01, 0.03, 0.02, 0.01])
    result = app._handle_command("auto_motion_ratio", make_frame())
    assert app._detection_cfg.refill_detection.motion_ratio == 0.06
    assert app.motion_detector.motion_ratio == 0.06
    assert "0.060" in result["message"]


def test_auto_motion_ratio_has_a_floor_and_a_ceiling(app):
    feed_motion(app, [0.0, 0.0, 0.0, 0.0])
    app._handle_command("auto_motion_ratio", make_frame())
    assert app.motion_detector.motion_ratio == 0.02
    feed_motion(app, [0.8, 0.9, 0.8, 0.9])
    app._handle_command("auto_motion_ratio", make_frame())
    assert app.motion_detector.motion_ratio == 0.9


def test_auto_motion_ratio_needs_a_few_seconds_of_samples(app):
    with pytest.raises(CalibrationError):
        app._handle_command("auto_motion_ratio", make_frame())
    feed_motion(app, [0.01], step=1.0)
    with pytest.raises(CalibrationError):
        app._handle_command("auto_motion_ratio", make_frame())


def test_state_machine_gets_stabilizer_values_from_config(app):
    assert app.state_machine._motion_hold_s == 3.0
    assert app.state_machine._motion_enter_s == 0.5


# --- 色マスク: テープの色の登録・赤判定の表示 ---

import cv2  # noqa: E402

# コード上の色マスク既定値は白用なので、実機のひな形と同じ赤の範囲を明示する
COLOR_YAML = MOTION_YAML.replace("strategy: baseline_diff", "strategy: color_mask").replace(
    "  baseline_diff:",
    "  color_mask:\n    hsv_lower: [170, 80, 60]\n    hsv_upper: [10, 255, 255]\n    pixel_ratio_threshold: 0.02\n  baseline_diff:",
)


def reddish_silver_with_tape():
    """赤みを帯びた銀色の面（ROIいっぱい）に赤テープが1本。"""
    frame = make_frame(color=(120, 125, 190))
    cv2.rectangle(frame, (150, 150), (330, 170), (20, 20, 215), -1)
    cv2.rectangle(frame, (0, 0), (40, 40), (190, 190, 190), -1)  # 色のついていない灰色の部分
    return frame


@pytest.fixture
def color_app(tmp_path):
    app, path = make_app(tmp_path, COLOR_YAML)
    yield app, path
    app.gpio.close()


def test_default_red_range_counts_reddish_silver_and_picking_the_tape_fixes_it(color_app):
    app, _ = color_app
    frame = reddish_silver_with_tape()
    app._handle_command("set_roi", frame, x=0.2, y=0.3, w=0.6, h=0.5)
    before = app.detector.detect(frame).score
    assert before > 0.5  # 実機と同じ症状: 銀色の面を赤として数えている

    result = app._handle_command("pick_color", frame, x=0.75, y=0.75, w=0.2, h=0.1)  # テープ上
    after = app.detector.detect(frame).score
    assert "登録しました" in result["message"]
    assert after < 0.2  # 銀色の面は数えず、テープだけ


def test_pick_color_needs_a_colored_sample(color_app):
    app, _ = color_app
    frame = reddish_silver_with_tape()
    with pytest.raises(CalibrationError):
        app._handle_command("pick_color", frame, x=0.0, y=0.0, w=0.1, h=0.1)  # 色の薄い範囲


def test_picked_color_is_saved_and_survives_reload(color_app):
    app, path = color_app
    frame = reddish_silver_with_tape()
    app._handle_command("set_roi", frame, x=0.2, y=0.3, w=0.6, h=0.5)
    app._handle_command("pick_color", frame, x=0.75, y=0.75, w=0.2, h=0.1)
    app._handle_command("capture_alignment", frame)
    app._handle_command("save", frame)
    saved = load_config(path).detection.color_mask
    assert saved.hsv_lower == app._detection_cfg.color_mask.hsv_lower
    assert saved.hsv_upper == app._detection_cfg.color_mask.hsv_upper


def test_pick_color_is_refused_for_other_strategies(app):
    with pytest.raises(CalibrationError):
        app._handle_command("pick_color", make_frame(), x=0.1, y=0.1, w=0.2, h=0.2)
    with pytest.raises(CalibrationError):
        app._handle_command("toggle_mask", make_frame())


def test_mask_view_and_status_report_the_color_info(color_app):
    app, _ = color_app
    frame = reddish_silver_with_tape()
    app._handle_command("set_roi", frame, x=0.2, y=0.3, w=0.6, h=0.5)
    app._process_frame(frame)
    app._handle_command("toggle_mask", frame)
    app._publish(frame, "test")
    status = app.frame_buffer.get_status()
    assert status["show_mask"] is True
    assert len(status["color_hsv"]) == 6
    assert status["roi_hsv"] is not None and len(status["roi_hsv"]) == 3
    # 赤判定の表示は映像だけを変え、検知の結果には影響しない
    assert app.detector.detect(frame).score > 0.5


def test_wobbling_score_near_threshold_does_not_flip_the_output(color_app):
    """スコアがしきい値付近で上下しても、出力（PLCへの信号）が往復しないこと。"""
    app, _ = color_app
    app._handle_command("set_roi", make_frame(), x=0.2, y=0.3, w=0.6, h=0.5)

    class FixedScore:
        strategy_name = "color_mask"
        threshold = 0.1

        def __init__(self):
            self.scores = iter([0.12] * 6 + [0.09, 0.11, 0.08, 0.10, 0.09, 0.11, 0.08] * 6)

        def detect(self, frame):
            from capper_monitor.detection.base import DetectionResult

            s = next(self.scores)
            return DetectionResult(line_visible=s >= 0.1, score=s, debug_frame=None)

    app.detector = FixedScore()
    outputs = []
    for _ in range(6 + 7 * 6):
        app._process_frame(make_frame())
        outputs.append(app.gpio.alarm_output.is_on)
    assert outputs[-30:] == [True] * 30
    status = app.frame_buffer.get_status()
    assert status["score_min_60s"] == 0.08 and status["score_max_60s"] == 0.12
    assert abs(status["release_threshold"] - 0.06) < 1e-9


# --- 音声メッセージ（報知器 BSV へのパルス出力） ---

class ManualTimer:
    """パルスの終了を、テストが好きなときに起こす（実時間を待たない）。"""

    instances = []

    def __init__(self, interval, function):
        self.function = function
        self.daemon = False
        self.cancelled = False
        ManualTimer.instances.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.function()


def make_voice_app(tmp_path):
    ManualTimer.instances = []
    yaml_text = COLOR_YAML.replace(
        "web:\n  enabled: true",
        "voice:\n  enabled: true\n  repeat_interval_s: 30\nweb:\n  enabled: true",
    ).replace("gpio:\n  pin_factory: mock", "gpio:\n  pin_factory: mock\n  voice_output:\n    pin: 24")
    app, path = make_app(tmp_path, yaml_text)
    assert app.voice is not None
    app.voice._bsv._timer_factory = ManualTimer
    pin = app.gpio.voice_output._device.pin
    return app, pin


def pulses(pin):
    """GPIO24 の ON になった回数（MockPinの状態履歴から数える）。"""
    states = [s.state for s in pin.states]
    return sum(1 for a, b in zip(states, states[1:]) if a == 0 and b == 1)


def finish_pulse():
    if ManualTimer.instances:
        ManualTimer.instances[-1].fire()


def red_tape_frame():
    frame = make_frame(color=(200, 200, 200))
    cv2.rectangle(frame, (50, 100), (150, 115), (20, 20, 215), -1)
    return frame


def setup_tape(app):
    app._handle_command("set_roi", make_frame(), x=0.2, y=0.3, w=0.6, h=0.5)
    app._handle_command("pick_color", red_tape_frame(), x=0.3, y=0.52, w=0.4, h=0.04)


def test_a_pulse_is_sent_once_when_red_appears_and_the_plc_output_is_unchanged(tmp_path):
    app, pin = make_voice_app(tmp_path)
    try:
        setup_tape(app)
        app._process_frame(make_frame(color=(200, 200, 200)))
        assert pulses(pin) == 0 and app.gpio.alarm_output.is_on is False
        app._process_frame(red_tape_frame())
        assert pulses(pin) == 1 and pin.state == 1
        assert app.gpio.alarm_output.is_on is True  # PLCへの出力（GPIO17）は従来どおり
        finish_pulse()
        assert pin.state == 0  # パルスが終わるとOFFに戻る
        app._process_frame(red_tape_frame())
        assert pulses(pin) == 1  # 30秒たつまでは繰り返さない
    finally:
        app.gpio.close()


def test_reset_button_silences_the_voice_while_red_stays_visible(tmp_path):
    app, pin = make_voice_app(tmp_path)
    try:
        setup_tape(app)
        app._process_frame(red_tape_frame())
        finish_pulse()
        assert pulses(pin) == 1
        button = app.gpio.reset_button._button.pin
        button.drive_low()   # 物理リセットボタンを押す（内部プルアップ→GND）
        app._process_frame(red_tape_frame())
        button.drive_high()  # 離す
        app.voice._next_play_at = None  # 30秒待つ代わりに、次の再生時刻を過ぎた扱いにする
        for _ in range(3):
            app._process_frame(red_tape_frame())
        assert pulses(pin) == 1
        assert app.voice.muted is True
        for _ in range(6):  # 赤が消える（スコアのならしの分だけ数フレームかかる）→ 解除
            app._process_frame(make_frame(color=(200, 200, 200)))
        assert app.voice.muted is False
    finally:
        app.gpio.close()


def test_voice_test_command_sends_a_pulse_and_status_reports_it(tmp_path):
    app, pin = make_voice_app(tmp_path)
    try:
        result = app._handle_command("voice_test", make_frame())
        assert "BSV" in result["message"]
        assert pulses(pin) == 1
        with pytest.raises(CalibrationError):  # パルス送信中の連打は受け付けない
            app._handle_command("voice_test", make_frame())
        app._publish(make_frame(), "test")
        status = app.frame_buffer.get_status()
        assert status["voice_enabled"] is True and status["voice_muted"] is False
    finally:
        app.gpio.close()


def test_shutdown_turns_the_voice_output_off(tmp_path):
    app, pin = make_voice_app(tmp_path)
    try:
        app._poweroff = lambda: None
        app.voice.play()
        assert pin.state == 1
        app._handle_command("shutdown", make_frame())
        assert pin.state == 0
    finally:
        app.gpio.close()


def test_voice_test_is_refused_when_voice_is_disabled(app):
    with pytest.raises(CalibrationError):
        app._handle_command("voice_test", make_frame())


# --- 配信映像は、見ている人がいるときだけ作る ---

def test_stream_frame_is_encoded_only_while_someone_is_viewing(app, monkeypatch):
    import capper_monitor.app as app_module

    encoded = []
    real = app_module.cv2.imencode
    monkeypatch.setattr(app_module.cv2, "imencode", lambda *a, **k: encoded.append(1) or real(*a, **k))

    app._publish(make_frame(), "t")
    assert encoded == []  # 誰も見ていない → JPEG化しない
    assert app.frame_buffer.get_frame() is None
    assert app.frame_buffer.get_status()["reason"] == "t"  # 状態は毎回更新される

    app.frame_buffer.touch_viewer()
    app._publish(make_frame(), "t2")
    assert encoded == [1] and app.frame_buffer.get_frame() is not None


def test_overlay_line_and_text_scale_with_the_stream_width(app):
    import numpy as np

    small = np.zeros((360, 640, 3), dtype=np.uint8)
    large = np.zeros((720, 1280, 3), dtype=np.uint8)
    app._draw_overlay(small)
    app._draw_overlay(large)
    # 同じ範囲を描いても、高解像度のほうが枠線が太い（同じ見た目になるように比例させる）
    assert np.count_nonzero(large) > 3 * np.count_nonzero(small)


# --- 鳴らす先と音量の切り替え（スマホ画面から） ---

def test_set_voice_switches_the_output_and_the_volume(tmp_path):
    app, pin = make_voice_app(tmp_path)
    try:
        started = []
        app.voice._speaker._popen = lambda argv, **kw: started.append(argv) or type(
            "P", (), {"poll": lambda s: 0, "returncode": 0, "terminate": lambda s: None}
        )()
        result = app._handle_command("set_voice", make_frame(), output="speaker", volume=35)
        assert "スピーカー" in result["message"] and "35" in result["message"]
        assert app.voice.output == "speaker" and app.voice.volume == 35
        app._handle_command("voice_test", make_frame())
        assert pulses(pin) == 0  # BSVへはパルスを送らない
        assert started and started[0][2] == "0.35"  # 音量が再生コマンドに渡る
        app._publish(make_frame(), "t")
        status = app.frame_buffer.get_status()
        assert (status["voice_output"], status["voice_volume"], status["voice_bsv_available"]) == ("speaker", 35, True)
    finally:
        app.gpio.close()


def test_set_voice_rejects_bad_values_and_a_missing_bsv_output(tmp_path):
    app, pin = make_voice_app(tmp_path)
    try:
        with pytest.raises(CalibrationError):
            app._handle_command("set_voice", make_frame(), output="radio", volume=50)
        with pytest.raises(CalibrationError):
            app._handle_command("set_voice", make_frame(), output="bsv", volume=150)
        assert app.voice.output == "bsv" and app.voice.volume == 80  # 失敗したら変わらない
    finally:
        app.gpio.close()


def test_voice_test_is_refused_when_the_output_is_off(tmp_path):
    app, pin = make_voice_app(tmp_path)
    try:
        app._handle_command("set_voice", make_frame(), output="off", volume=80)
        with pytest.raises(CalibrationError, match="なし"):
            app._handle_command("voice_test", make_frame())
    finally:
        app.gpio.close()


def test_voice_output_and_volume_are_saved_and_survive_a_restart(tmp_path):
    app, pin = make_voice_app(tmp_path)
    try:
        frame = red_tape_frame()
        setup_tape(app)
        app._handle_command("capture_alignment", frame)
        app._handle_command("set_voice", frame, output="both", volume=55)
        app._handle_command("save", frame)
    finally:
        app.gpio.close()
    saved = load_config(tmp_path / "config.yaml").voice
    assert (saved.output, saved.volume) == ("both", 55)


# --- 時間帯による制限を、アプリ全体で確認する（金曜の夕方〜月曜の朝） ---

def make_scheduled_voice_app(tmp_path, start):
    ManualTimer.instances = []
    yaml_text = COLOR_YAML.replace(
        "web:\n  enabled: true",
        "voice:\n  enabled: true\n  repeat_interval_s: 30\n  schedule:\n    enabled: true\n    japan_holidays: false\nweb:\n  enabled: true",
    ).replace("gpio:\n  pin_factory: mock", "gpio:\n  pin_factory: mock\n  voice_output:\n    pin: 24")
    app, path = make_app(tmp_path, yaml_text)
    clock = {"now": start}
    app.voice._clock = lambda: clock["now"]
    app.voice._bsv._timer_factory = ManualTimer
    return app, app.gpio.voice_output._device.pin, clock


def test_app_stops_after_three_plays_at_night_and_stays_silent_on_the_weekend(tmp_path):
    from datetime import datetime as _dt

    app, pin, clock = make_scheduled_voice_app(tmp_path, _dt(2026, 12, 31, 16, 0))  # 木曜 16:00
    try:
        setup_tape(app)
        t = [0.0]

        def frame_at(when, frame):
            clock["now"] = when
            t[0] += 31.0
            if app.voice._next_play_at is not None:
                app.voice._next_play_at = 0.0  # 30秒待つ代わりに、次の再生時刻を過ぎた扱いにする
            app._process_frame(frame)
            finish_pulse()

        # 木曜 16:00 に赤が出る → 日中なので鳴る
        frame_at(_dt(2026, 12, 31, 16, 0), red_tape_frame())
        assert pulses(pin) == 1
        # 17:00 を過ぎる → そこから3回で止まる
        for _ in range(8):
            frame_at(_dt(2026, 12, 31, 17, 30), red_tape_frame())
        assert pulses(pin) == 1 + 3
        app._publish(red_tape_frame(), "t")
        status = app.frame_buffer.get_status()
        assert (status["voice_schedule_mode"], status["voice_plays_left"]) == ("limited", 0)
        # 土曜 → 鳴らさない
        for _ in range(4):
            frame_at(_dt(2027, 1, 2, 12, 0), red_tape_frame())
        assert pulses(pin) == 4
        app._publish(red_tape_frame(), "t")
        assert app.frame_buffer.get_status()["voice_schedule_mode"] == "silent"
        # 月曜 8:00 → 赤が見えたままならすぐ鳴る
        frame_at(_dt(2027, 1, 4, 8, 40), red_tape_frame())
        assert pulses(pin) == 5
    finally:
        app.gpio.close()


# --- スマホの「鳴らす時間帯」ページ ---

def test_schedule_page_saves_to_config_and_applies_immediately(tmp_path):
    from datetime import datetime as _dt

    app, pin, clock = make_scheduled_voice_app(tmp_path, _dt(2026, 12, 30, 19, 0))  # 水曜 19:00
    try:
        path = tmp_path / "config.yaml"
        got = app._handle_command("get_schedule", make_frame())
        assert got["schedule"]["day_end"] == "17:00" and got["schedule"]["weekend_end"] == "08:40"
        assert app.voice._schedule.mode(clock["now"]) == "limited"

        app._handle_command(
            "set_schedule", make_frame(), enabled=True, day_start="08:00", day_end="21:00",
            after_hours_max_plays=5, weekend_silent=False, weekend_end="08:40",
        )
        # すぐ反映（19:00 は日中扱いに、土日も制限なし）
        assert app.voice._schedule.mode(clock["now"]) == "unlimited"
        assert app.voice._schedule.max_plays == 5
        # 設定ファイルに、時刻は引用符つきで書かれ、再読み込みしても同じ
        text = path.read_text(encoding="utf-8")
        assert 'day_end: "21:00"' in text
        reloaded = load_config(path).voice.schedule
        assert (reloaded.day_end, reloaded.after_hours_max_plays, reloaded.weekend_silent) == ("21:00", 5, False)

        # 無効にして保存 → 制限なし
        app._handle_command(
            "set_schedule", make_frame(), enabled=False, day_start="08:00", day_end="21:00",
            after_hours_max_plays=5, weekend_silent=False, weekend_end="08:40",
        )
        assert app.voice._schedule is None
        assert app.voice.schedule_mode is None or app.voice.schedule_mode == "unlimited"
    finally:
        app.close() if hasattr(app, "close") else None


def test_schedule_page_rejects_bad_values_and_keeps_the_old_setting(tmp_path):
    import pytest as _pytest
    from datetime import datetime as _dt
    from capper_monitor.calibration import CalibrationError

    app, pin, clock = make_scheduled_voice_app(tmp_path, _dt(2026, 12, 30, 19, 0))
    try:
        before = (tmp_path / "config.yaml").read_text(encoding="utf-8")
        for bad in (
            dict(day_start="18:00", day_end="17:00"),
            dict(day_start="abc", day_end="17:00"),
            dict(day_start="08:00", day_end="17:00", after_hours_max_plays=-1),
        ):
            args = dict(enabled=True, day_start="08:00", day_end="17:00", after_hours_max_plays=3,
                        weekend_silent=True, weekend_end="08:40")
            args.update(bad)
            with _pytest.raises(CalibrationError):
                app._handle_command("set_schedule", make_frame(), **args)
        assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == before
        assert app.voice._schedule.max_plays == 3
    finally:
        app.close() if hasattr(app, "close") else None


def test_schedule_web_routes(tmp_path):
    from capper_monitor.calibration import CommandQueue
    from capper_monitor.config import WebConfig
    from capper_monitor.web.frame_buffer import FrameBuffer
    from capper_monitor.web.server import create_app

    web = create_app(FrameBuffer(), WebConfig(calibration_enabled=True), commands=CommandQueue())
    client = web.test_client()
    page = client.get("/schedule")
    assert page.status_code == 200 and "鳴らす時間帯".encode() in page.data
    # 不正な型は、コマンドを出す前に400
    bad = client.post("/api/schedule", json={"enabled": "yes"})
    assert bad.status_code == 400
    # 調整機能が無効ならページは使えない表示
    off = create_app(FrameBuffer(), WebConfig(calibration_enabled=False), commands=CommandQueue()).test_client()
    assert "無効".encode() in off.get("/schedule").data
    assert off.get("/api/schedule").status_code == 403


def test_schedule_page_saves_holidays(tmp_path):
    import pytest as _pytest
    from datetime import datetime as _dt
    from capper_monitor.calibration import CalibrationError

    app, pin, clock = make_scheduled_voice_app(tmp_path, _dt(2026, 12, 30, 12, 0))
    try:
        args = dict(enabled=True, day_start="08:00", day_end="17:00", after_hours_max_plays=3,
                    weekend_silent=True, weekend_end="08:40", japan_holidays=False)
        app._handle_command("set_schedule", make_frame(), holidays=["2026-12-30", "2027-01-04"], **args)
        assert app.voice._schedule.mode(clock["now"]) == "silent"  # 水曜を休みにした
        reloaded = load_config(tmp_path / "config.yaml").voice.schedule
        assert reloaded.holidays == ("2026-12-30", "2027-01-04") and reloaded.japan_holidays is False
        assert app._handle_command("get_schedule", make_frame())["schedule"]["holidays"] == ["2026-12-30", "2027-01-04"]
        with _pytest.raises(CalibrationError):
            app._handle_command("set_schedule", make_frame(), holidays=["2027-02-30"], **args)
    finally:
        app.close() if hasattr(app, "close") else None


# --- カメラが外れたとき ---

class BrokenCamera:
    """開けない／途中で映らなくなるカメラ（外れた状態）。"""

    def __init__(self, fail_open=True, frames=()):
        self.fail_open = fail_open
        self.frames = list(frames)
        self.open_calls = 0
        self.close_calls = 0

    def open(self):
        self.open_calls += 1
        if self.fail_open:
            raise IndexError("list index out of range")  # カメラが見つからないときの実際のエラー

    def read(self):
        return self.frames.pop(0) if self.frames else None

    def close(self):
        self.close_calls += 1


def make_fault_voice_app(tmp_path):
    ManualTimer.instances = []
    yaml_text = COLOR_YAML.replace(
        "web:\n  enabled: true",
        "voice:\n  enabled: true\n  repeat_interval_s: 30\nweb:\n  enabled: true",
    ).replace(
        "gpio:\n  pin_factory: mock",
        "gpio:\n  pin_factory: mock\n  voice_output:\n    pin: 24\n  voice_fault_output:\n    pin: 25",
    ).replace(
        "app:\n",
        "app:\n  camera_retry:\n    initial_backoff_ms: 1\n    max_backoff_ms: 2\n    fault_after_failures: 3\n",
    )
    app, path = make_app(tmp_path, yaml_text)
    app.fault_voice._bsv._timer_factory = ManualTimer
    return app, app.gpio.voice_fault_output._device.pin, app.gpio.voice_output._device.pin


def test_camera_that_cannot_open_does_not_crash_and_announces_the_fault(tmp_path):
    app, fault_pin, cap_pin = make_fault_voice_app(tmp_path)
    try:
        app.camera = BrokenCamera(fail_open=True)
        app._running = True
        for _ in range(2):
            assert app._read_frame_with_retry() is None
        assert app._camera_fault is False and pulses(fault_pin) == 0  # 一時的な失敗では鳴らさない
        app._read_frame_with_retry()
        assert app._camera_fault is True
        assert pulses(fault_pin) == 1 and pulses(cap_pin) == 0  # CH2だけ鳴る（キャップ補充の音声は鳴らない）
        assert app.frame_buffer.get_status()["camera_fault"] is True
        finish_pulse()
    finally:
        app.gpio.close()


def test_camera_fault_sound_repeats_and_stops_when_it_recovers(tmp_path):
    app, fault_pin, _ = make_fault_voice_app(tmp_path)
    try:
        app.camera = BrokenCamera(fail_open=True)
        app._running = True
        for _ in range(3):
            app._read_frame_with_retry()
        assert pulses(fault_pin) == 1
        finish_pulse()
        app.fault_voice._next_play_at = 0.0  # 30秒たった扱い
        app._read_frame_with_retry()
        assert pulses(fault_pin) == 2  # 直るまで繰り返す
        finish_pulse()
        # つなぎ直し：開けるようになり、映像が戻ると、異常が解ける
        app.camera = BrokenCamera(fail_open=False, frames=[make_frame()])
        assert app._read_frame_with_retry() is not None
        assert app._camera_fault is False
        app._publish(make_frame(), "ok")
        assert app.frame_buffer.get_status()["camera_fault"] is False
    finally:
        app.gpio.close()


def test_camera_is_reopened_while_the_fault_continues(tmp_path):
    app, _, _ = make_fault_voice_app(tmp_path)
    try:
        cam = BrokenCamera(fail_open=False)  # 開けるが映らない（ケーブルが外れた状態）
        app.camera = cam
        app._running = True
        for _ in range(12):
            app._read_frame_with_retry()
        assert cam.open_calls >= 3 and cam.close_calls >= 2  # 異常が続くあいだ、開き直しを試し続ける
    finally:
        app.gpio.close()


def test_settings_still_work_and_camera_operations_are_refused_while_the_camera_is_missing(tmp_path):
    import threading as _threading
    from capper_monitor.calibration import CalibrationError, CommandQueue

    app, _, _ = make_fault_voice_app(tmp_path)
    try:
        queue = CommandQueue()
        app._commands = queue
        outcome = {}

        def call(name, **kwargs):
            try:
                outcome[name] = queue.submit(name, timeout=5, **kwargs)
            except CalibrationError as exc:
                outcome[name] = exc

        threads = [_threading.Thread(target=call, args=(n,)) for n in ("get_schedule", "set_roi")]
        threads[0].start()
        threads[1].start()
        import time as _time

        _time.sleep(0.3)
        app._drain_commands_without_frame()
        for t in threads:
            t.join(5)
        assert outcome["get_schedule"]["voice_enabled"] is True  # 映像なしでも設定は読める
        assert isinstance(outcome["set_roi"], CalibrationError) and "カメラが映っていない" in str(outcome["set_roi"])
    finally:
        app.gpio.close()
