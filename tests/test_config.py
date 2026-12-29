from pathlib import Path

import pytest

from capper_monitor.config import ConfigError, GpioConfig, load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "config.yaml"


def test_load_default_config_succeeds():
    config = load_config(DEFAULT_CONFIG_PATH)
    assert config.camera.backend == "opencv"
    assert config.detection.strategy == "color_mask"
    assert config.gpio.pin_factory == "lgpio"


def test_default_config_uses_red_hue_wraparound_preset():
    cm = load_config(DEFAULT_CONFIG_PATH).detection.color_mask
    assert cm.hsv_lower[0] > cm.hsv_upper[0]  # 赤は色相0/180をまたぐ
    assert cm.hsv_lower[1] >= 50  # 白（低彩度）を除外できる彩度下限


@pytest.mark.parametrize(
    "lower,upper",
    [
        ([181, 80, 60], [10, 255, 255]),   # 色相は0〜180
        ([170, 80, 60], [10, 256, 255]),   # 彩度は0〜255
        ([170, -1, 60], [10, 255, 255]),
        ([170, 200, 60], [10, 100, 255]),  # 彩度 lower > upper
    ],
)
def test_color_mask_out_of_range_hsv_raises(tmp_path, lower, upper):
    path = tmp_path / "config.yaml"
    path.write_text(
        f"detection:\n  color_mask:\n    hsv_lower: {lower}\n    hsv_upper: {upper}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "does_not_exist.yaml")


def test_invalid_backend_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("camera:\n  backend: not_a_backend\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_invalid_strategy_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("detection:\n  strategy: not_a_strategy\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_roi_out_of_range_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "detection:\n  roi:\n    x: 0.9\n    y: 0.1\n    w: 0.5\n    h: 0.1\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_even_blur_kernel_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "detection:\n  edge_density:\n    blur_kernel: 4\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_duplicate_gpio_pin_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "gpio:\n"
        "  alarm_output:\n"
        "    pin: 17\n"
        "  reset_button:\n"
        "    pin: 17\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_malformed_yaml_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("camera: [this is not: valid\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_baseline_diff_invalid_canny_range_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "detection:\n  baseline_diff:\n    canny_low: 150\n    canny_high: 50\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_invalid_autofocus_mode_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "camera:\n  backend: picamera2\n  picamera2:\n    autofocus_mode: not_a_mode\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_manual_autofocus_without_lens_position_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "camera:\n  backend: picamera2\n  picamera2:\n    autofocus_mode: manual\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_manual_autofocus_with_lens_position_succeeds(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "camera:\n"
        "  backend: picamera2\n"
        "  picamera2:\n"
        "    autofocus_mode: manual\n"
        "    lens_position: 4.5\n",
        encoding="utf-8",
    )
    config = load_config(path)
    assert config.camera.picamera2.autofocus_mode == "manual"
    assert config.camera.picamera2.lens_position == 4.5


def test_default_autofocus_mode_is_auto():
    config = load_config(DEFAULT_CONFIG_PATH)
    assert config.camera.picamera2.autofocus_mode == "auto"


def test_default_ae_awb_convergence_s_is_positive():
    config = load_config(DEFAULT_CONFIG_PATH)
    assert config.camera.picamera2.ae_awb_convergence_s > 0


def test_non_positive_ae_awb_convergence_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "camera:\n  backend: picamera2\n  picamera2:\n    ae_awb_convergence_s: 0\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_invalid_awb_mode_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "camera:\n  backend: picamera2\n  picamera2:\n    awb_mode: not_a_mode\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_daylight_awb_mode_succeeds(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "camera:\n  backend: picamera2\n  picamera2:\n    awb_mode: daylight\n",
        encoding="utf-8",
    )
    config = load_config(path)
    assert config.camera.picamera2.awb_mode == "daylight"


def test_default_awb_mode_is_auto():
    config = load_config(DEFAULT_CONFIG_PATH)
    assert config.camera.picamera2.awb_mode == "auto"


def test_negative_camera_dimensions_raise(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("camera:\n  opencv:\n    width: 0\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_negative_web_stream_dimensions_raise(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("web:\n  stream_width: -1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_reset_button_default_bounce_time_matches_yaml_default(tmp_path):
    # dataclassを直接構築した場合とYAML読み込み(値未指定)の場合とでデフォルト値が
    # 食い違わないことを確認する回帰テスト。
    path = tmp_path / "config.yaml"
    path.write_text("gpio:\n  reset_button:\n    pin: 27\n", encoding="utf-8")
    loaded = load_config(path)
    assert loaded.gpio.reset_button.bounce_time_ms == GpioConfig().reset_button.bounce_time_ms


def test_reference_path_resolved_relative_to_config_file_not_cwd(tmp_path, monkeypatch):
    subdir = tmp_path / "site_a"
    subdir.mkdir()
    path = subdir / "config.yaml"
    path.write_text(
        "detection:\n"
        "  baseline_diff:\n"
        "    reference_path: baseline_reference.npy\n",
        encoding="utf-8",
    )
    other_cwd = tmp_path / "somewhere_else"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    config = load_config(path)
    assert config.detection.baseline_diff.reference_path == str(subdir / "baseline_reference.npy")


def test_gpio_chip_defaults_to_auto():
    assert load_config(DEFAULT_CONFIG_PATH).gpio.chip == "auto"


def test_gpio_chip_accepts_explicit_number(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("gpio:\n  chip: 13\n", encoding="utf-8")
    assert load_config(path).gpio.chip == 13


@pytest.mark.parametrize("value", ["-1", "rp1", "true"])
def test_gpio_chip_invalid_value_raises(tmp_path, value):
    path = tmp_path / "config.yaml"
    path.write_text(f"gpio:\n  chip: {value}\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_refill_roi_defaults_to_none_meaning_whole_frame():
    assert load_config(DEFAULT_CONFIG_PATH).detection.refill_detection.roi is None


def test_refill_roi_is_loaded(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "detection:\n  refill_detection:\n    roi:\n      x: 0.1\n      y: 0.2\n      w: 0.3\n      h: 0.4\n",
        encoding="utf-8",
    )
    roi = load_config(path).detection.refill_detection.roi
    assert (roi.x, roi.y, roi.w, roi.h) == (0.1, 0.2, 0.3, 0.4)


def test_refill_roi_out_of_range_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "detection:\n  refill_detection:\n    roi:\n      x: 0.8\n      y: 0.2\n      w: 0.5\n      h: 0.4\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_shutdown_is_off_by_default_in_code_but_on_in_template(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("web:\n  enabled: true\n", encoding="utf-8")
    assert load_config(path).web.shutdown_enabled is False
    assert load_config(DEFAULT_CONFIG_PATH).web.shutdown_enabled is True


def test_motion_stabilizer_defaults():
    refill = load_config(DEFAULT_CONFIG_PATH).detection.refill_detection
    assert (refill.motion_enter_ms, refill.motion_hold_ms) == (500, 3000)


def test_negative_motion_stabilizer_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("detection:\n  refill_detection:\n    motion_hold_ms: -1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_stability_settings_defaults():
    d = load_config(DEFAULT_CONFIG_PATH).detection
    assert (d.color_mask.open_kernel, d.color_mask.min_blob_ratio) == (3, 0.002)
    assert (d.score_filter.window_frames, d.score_filter.release_ratio) == (5, 0.6)


@pytest.mark.parametrize(
    "yaml_text",
    [
        "detection:\n  score_filter:\n    window_frames: 0\n",
        "detection:\n  score_filter:\n    release_ratio: 1.5\n",
        "detection:\n  color_mask:\n    open_kernel: -1\n",
        "detection:\n  color_mask:\n    min_blob_ratio: 1.0\n",
    ],
)
def test_invalid_stability_settings_raise(tmp_path, yaml_text):
    path = tmp_path / "config.yaml"
    path.write_text(yaml_text, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_voice_is_enabled_in_template_with_bsv_and_speaker_settings():
    config = load_config(DEFAULT_CONFIG_PATH)
    voice = config.voice
    assert voice.enabled is True and voice.output == "bsv"
    assert (voice.repeat_interval_s, voice.pulse_ms, voice.volume) == (30, 300, 80)
    assert voice.command == ("pw-play", "--volume", "{volume}", "{file}")
    assert Path(voice.file).is_file() and Path(voice.file).name == "refill.wav"
    assert (config.gpio.voice_output.pin, config.gpio.voice_output.active_high) == (24, True)


def test_voice_is_disabled_by_default_in_code(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("web:\n  enabled: false\n", encoding="utf-8")
    config = load_config(path)
    assert config.voice.enabled is False and config.gpio.voice_output is None


def test_bsv_output_without_voice_output_pin_raises(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("voice:\n  enabled: true\n  output: bsv\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="voice_output"):
        load_config(path)


def test_speaker_only_does_not_need_the_bsv_pin(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("voice:\n  enabled: true\n  output: speaker\n", encoding="utf-8")
    assert load_config(path).voice.output == "speaker"


def test_voice_file_is_found_next_to_the_config_first(tmp_path):
    (tmp_path / "my.wav").write_bytes(b"RIFF")
    path = tmp_path / "config.yaml"
    path.write_text("voice:\n  enabled: true\n  output: speaker\n  file: my.wav\n", encoding="utf-8")
    assert load_config(path).voice.file == str(tmp_path / "my.wav")


def test_voice_file_falls_back_to_the_repository_assets(tmp_path):
    path = tmp_path / "config.yaml"   # /etc に設定、音声は /opt のリポジトリ内、の構成を模す
    path.write_text("voice:\n  enabled: true\n  output: speaker\n", encoding="utf-8")
    assert Path(load_config(path).voice.file) == REPO_ROOT / "assets" / "voice" / "refill.wav"


@pytest.mark.parametrize(
    "body",
    [
        "output: radio",
        "output: speaker\n  volume: 101",
        "output: speaker\n  volume: -1",
        "output: speaker\n  command: []",
        "output: speaker\n  command: pw-play",
        "output: speaker\n  file: missing.wav",
        "output: speaker\n  repeat_interval_s: 0",
        "output: speaker\n  pulse_ms: 99",
        "output: speaker\n  pulse_ms: 1001",
    ],
)
def test_invalid_voice_settings_raise(tmp_path, body):
    path = tmp_path / "config.yaml"
    path.write_text(f"gpio:\n  voice_output:\n    pin: 24\nvoice:\n  enabled: true\n  {body}\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_voice_output_pin_must_not_collide_with_other_pins(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("gpio:\n  voice_output:\n    pin: 17\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="重複"):
        load_config(path)




# --- 音声の時間帯による制限 ---

def test_voice_schedule_is_enabled_in_the_template():
    schedule = load_config(DEFAULT_CONFIG_PATH).voice.schedule
    assert schedule.enabled is True
    assert (schedule.day_start, schedule.day_end) == ("08:00", "17:00")
    assert schedule.after_hours_max_plays == 3 and schedule.weekend_silent is True
    built = schedule.build()
    assert (built.day_start.hour, built.day_end.hour, built.max_plays) == (8, 17, 3)


def test_voice_schedule_is_off_by_default_in_code(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("voice:\n  enabled: true\n  output: speaker\n", encoding="utf-8")
    assert load_config(path).voice.schedule.enabled is False


@pytest.mark.parametrize(
    "body",
    [
        'day_start: "8am"',
        'day_end: "25:00"',
        'day_start: "17:00"\n      day_end: "08:00"',
        'day_start: "08:00"\n      day_end: "08:00"',
        "after_hours_max_plays: -1",
    ],
)
def test_invalid_voice_schedule_raises(tmp_path, body):
    path = tmp_path / "config.yaml"
    path.write_text(
        f"voice:\n  enabled: true\n  output: speaker\n  schedule:\n    enabled: true\n      {body}\n".replace(
            "\n      ", "\n    "
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_voice_schedule_values_are_loaded(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "voice:\n  enabled: true\n  output: speaker\n  schedule:\n    enabled: true\n"
        '    day_start: "07:30"\n    day_end: "18:15"\n    after_hours_max_plays: 5\n    weekend_silent: false\n',
        encoding="utf-8",
    )
    schedule = load_config(path).voice.schedule
    built = schedule.build()
    assert (built.day_start.minute, built.day_end.hour, built.day_end.minute) == (30, 18, 15)
    assert built.max_plays == 5 and built.weekend_silent is False


def test_unquoted_schedule_times_are_read_as_minutes():
    """引用符なしの 17:00 は YAML では 1020 になるので、時刻として受け付ける。"""
    from capper_monitor.config import VoiceScheduleConfig

    cfg = VoiceScheduleConfig(enabled=True, day_start=480, day_end=1020)
    cfg.validate()
    schedule = cfg.build()
    from datetime import datetime

    assert schedule.mode(datetime(2026, 12, 30, 16, 59)) == "unlimited"
    assert schedule.mode(datetime(2026, 12, 30, 17, 0)) == "limited"


def test_holiday_dates_are_validated_and_normalized(tmp_path):
    import pytest as _pytest
    from capper_monitor.config import ConfigError, VoiceScheduleConfig

    VoiceScheduleConfig(enabled=False, holidays=("2027-01-04",)).validate()
    with _pytest.raises(ConfigError):
        VoiceScheduleConfig(enabled=False, holidays=("2027-13-40",)).validate()
    schedule = VoiceScheduleConfig(enabled=True, holidays=("2027-01-04",)).build()
    from datetime import date

    assert date(2027, 1, 4) in schedule.holidays and schedule.japan_holidays
