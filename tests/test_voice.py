import threading

import pytest

from capper_monitor.notify.voice import BsvPulsePlayer, SpeakerPlayer, VoiceNotifier


class FakeOutput:
    """報知器へつなぐ出力の代わり。ON/OFFの履歴を記録する。"""

    def __init__(self, fail=False):
        self.history = []
        self.fail = fail

    def set(self, on):
        if self.fail:
            raise OSError("gpio error")
        self.history.append(bool(on))

    @property
    def pulses(self):
        return self.history.count(True)


class ManualTimer:
    """threading.Timer の代わり。実時間を待たず、テストが好きなときに終了させる。"""

    instances = []

    def __init__(self, interval, function):
        self.interval = interval
        self.function = function
        self.cancelled = False
        self.fired = False
        self.daemon = False
        ManualTimer.instances.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled and not self.fired:
            self.fired = True
            self.function()


class FakeProc:
    def __init__(self, returncode=None, stderr=b""):
        self.returncode = returncode
        self.stderr = type("S", (), {"read": lambda s: stderr})()

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15


class FakePopen:
    """pw-play 等の代わり。呼ばれた回数と引数を記録し、実際には鳴らさない。"""

    def __init__(self, finish=True, fail_with=None, returncode=0, stderr=b""):
        self.calls = []
        self.finish = finish
        self.fail_with = fail_with
        self.returncode = returncode
        self.stderr = stderr
        self.procs = []

    def __call__(self, argv, **kwargs):
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append(argv)
        proc = FakeProc(returncode=self.returncode if self.finish else None, stderr=self.stderr)
        self.procs.append(proc)
        return proc


def make(output="bsv", interval=30.0, pulse=0.3, popen=None, command=("pw-play", "--volume", "{volume}", "{file}"),
         volume=80, bsv=True, speaker=True):
    ManualTimer.instances = []
    out = FakeOutput()
    popen = popen or FakePopen()
    notifier = VoiceNotifier(
        BsvPulsePlayer(out, pulse, timer_factory=ManualTimer) if bsv else None,
        SpeakerPlayer(command, "/x/refill.wav", popen=popen) if speaker else None,
        interval,
        output=output,
        volume=volume,
    )
    return notifier, out, popen


def end_pulse():
    if ManualTimer.instances:
        ManualTimer.instances[-1].fire()


def run(notifier, steps, finish_pulses=True):
    for now, state, reset in steps:
        notifier.update(state, reset, now)
        if finish_pulses:
            end_pulse()


# --- 報知器（BSV）へのパルス：鳴らす判定（減少・繰り返し・リセットのミュート） ---

def test_nothing_is_sent_while_normal():
    n, out, _ = make()
    run(n, [(t, "normal", False) for t in range(0, 100, 5)])
    assert out.history == []


def test_sends_a_pulse_immediately_then_every_interval():
    n, out, _ = make()
    run(n, [(t, "steady", False) for t in range(0, 95, 5)])
    assert out.pulses == 4  # 0, 30, 60, 90秒
    assert out.history == [True, False] * 4  # 1回ずつONしてOFFに戻る


def test_pulse_width_is_pulse_s_and_the_timer_is_a_daemon():
    n, out, _ = make(pulse=0.3)
    n.update("steady", False, 0.0)
    timer = ManualTimer.instances[-1]
    assert timer.interval == 0.3 and timer.daemon is True
    assert out.history == [True]  # タイマーが切れるまではONのまま
    end_pulse()
    assert out.history == [True, False]


def test_blink_state_also_counts_as_decrease():
    n, out, _ = make()
    n.update("blink", False, 0.0)
    assert out.pulses == 1


def test_stops_when_back_to_normal_and_restarts_on_next_decrease():
    n, out, _ = make()
    run(n, [(0, "steady", False), (10, "normal", False), (40, "normal", False)])
    assert out.pulses == 1
    n.update("steady", False, 50.0)
    assert out.pulses == 2  # 前回から30秒たっていなくても、新しい減少はすぐ鳴る


def test_reset_silences_until_the_decrease_ends_even_if_red_is_still_visible():
    n, out, _ = make()
    run(n, [(0, "steady", False), (5, "normal", True)])  # リセットを押した（状態はNORMALへ強制される）
    run(n, [(t, "steady", False) for t in range(10, 200, 5)])  # 赤はまだ見えている
    assert out.pulses == 1
    assert n.muted is True


def test_after_reset_a_new_decrease_sounds_again():
    n, out, _ = make()
    run(n, [(0, "steady", False), (5, "normal", True), (10, "steady", False)])
    assert out.pulses == 1
    run(n, [(20, "normal", False)])  # 赤が消えた → ミュート解除
    assert n.muted is False
    run(n, [(25, "steady", False)])
    assert out.pulses == 2


def test_reset_while_normal_does_not_silence_the_next_decrease():
    n, out, _ = make()
    run(n, [(0, "normal", False), (1, "normal", True), (2, "normal", False), (3, "steady", False)])
    assert out.pulses == 1


def test_reset_button_held_down_keeps_it_quiet_until_released_and_cleared():
    n, out, _ = make()
    run(n, [(0, "steady", False)])
    for t in (5.0, 6.0, 7.0):
        n.update("normal", True, t)
    run(n, [(8, "normal", False), (9, "steady", False)])  # 離した。赤が消えていれば解除される
    assert out.pulses == 2


def test_does_not_overlap_pulses():
    n, out, _ = make(interval=1.0)
    run(n, [(0, "steady", False), (2, "steady", False), (4, "steady", False)], finish_pulses=False)
    assert out.pulses == 1  # 前のパルスが終わっていないので送らない
    end_pulse()
    n.update("steady", False, 6.0)
    assert out.pulses == 2


def test_bsv_output_error_does_not_raise_and_does_not_stick():
    ManualTimer.instances = []
    out = FakeOutput(fail=True)
    n = VoiceNotifier(BsvPulsePlayer(out, 0.3, timer_factory=ManualTimer), None, 30.0, output="bsv")
    n.update("steady", False, 0.0)  # 例外を出さない
    assert out.history == []
    out.fail = False
    n.update("steady", False, 31.0)
    assert out.pulses == 1


def test_close_cancels_the_pulse_and_forces_the_output_off():
    n, out, _ = make()
    n.update("steady", False, 0.0)
    n.close()
    assert ManualTimer.instances[-1].cancelled is True
    assert out.history[-1] is False
    assert n.play(1.0) is True  # 閉じたあとの状態をリセットしており、次の再生は可能


def test_real_timer_ends_the_pulse_on_its_own():
    out = FakeOutput()
    player = BsvPulsePlayer(out, 0.05)  # 本物の threading.Timer
    assert player.play() is True
    done = threading.Event()
    for _ in range(100):
        if out.history == [True, False]:
            done.set()
            break
        threading.Event().wait(0.02)
    assert done.is_set(), out.history


# --- 鳴らす先の選択 ---

def test_bsv_output_does_not_start_the_speaker():
    n, out, popen = make(output="bsv")
    n.update("steady", False, 0.0)
    assert out.pulses == 1 and popen.calls == []


def test_speaker_output_runs_the_command_and_not_the_pulse():
    n, out, popen = make(output="speaker")
    n.update("steady", False, 0.0)
    assert out.history == [] and len(popen.calls) == 1
    assert popen.calls[0] == ["pw-play", "--volume", "0.80", "/x/refill.wav"]


def test_both_outputs_play_together():
    n, out, popen = make(output="both")
    n.update("steady", False, 0.0)
    assert out.pulses == 1 and len(popen.calls) == 1


def test_off_plays_nothing_but_still_tracks_the_reset_mute():
    n, out, popen = make(output="off")
    run(n, [(0, "steady", False), (5, "normal", True), (10, "steady", False)])
    assert out.history == [] and popen.calls == []
    assert n.muted is True  # off でも、リセットの判定は続けている
    n.set_output("speaker")
    n.update("steady", False, 40.0)
    assert popen.calls == []  # まだミュート中（この減少が終わるまで鳴らさない）
    run(n, [(50, "normal", False), (60, "steady", False)])
    assert len(popen.calls) == 1


def test_output_can_be_switched_while_running():
    n, out, popen = make(output="bsv", interval=1.0)
    run(n, [(0, "steady", False)])
    n.set_output("speaker")
    run(n, [(2, "steady", False)])
    assert out.pulses == 1 and len(popen.calls) == 1


def test_unknown_output_and_unavailable_player_are_rejected():
    n, _, _ = make(output="speaker", bsv=False)
    with pytest.raises(ValueError):
        n.set_output("both")  # BSVが未設定
    with pytest.raises(ValueError):
        n.set_output("bsv")
    with pytest.raises(ValueError):
        n.set_output("radio")
    assert n.bsv_available is False


def test_volume_range_is_checked_and_applied_on_the_next_play():
    n, _, popen = make(output="speaker", interval=1.0)
    n.set_volume(25)
    n.update("steady", False, 0.0)
    assert popen.calls[0][2] == "0.25"
    with pytest.raises(ValueError):
        n.set_volume(101)
    with pytest.raises(ValueError):
        n.set_volume(-1)


# --- スピーカー（再生コマンド） ---

def test_command_placeholders_are_replaced():
    player = SpeakerPlayer(["paplay", "--volume={volume_pa}", "{file}"], "/x/v.wav")
    assert player.build_argv(50) == ["paplay", "--volume=32768", "/x/v.wav"]
    assert player.build_argv(0) == ["paplay", "--volume=0", "/x/v.wav"]
    assert player.build_argv(100) == ["paplay", "--volume=65536", "/x/v.wav"]


def test_file_is_appended_when_the_command_has_no_placeholder():
    assert SpeakerPlayer(["aplay", "-q"], "/x/v.wav").build_argv(80) == ["aplay", "-q", "/x/v.wav"]


def test_speaker_does_not_overlap_with_a_sound_still_playing():
    n, _, popen = make(output="speaker", interval=1.0, popen=FakePopen(finish=False))
    run(n, [(0, "steady", False), (2, "steady", False), (4, "steady", False)])
    assert len(popen.calls) == 1


def test_missing_player_does_not_raise_and_reports_the_error():
    n, _, _ = make(output="speaker", popen=FakePopen(fail_with=FileNotFoundError("pw-play")))
    n.update("steady", False, 0.0)
    assert "pw-play" in n.last_error
    n.update("steady", False, 31.0)  # 何度失敗しても例外は出ない


def test_failed_playback_is_reported_on_the_next_attempt_and_clears_after_success():
    popen = FakePopen(returncode=1, stderr="no sink".encode())
    n, _, _ = make(output="speaker", popen=popen)
    n.update("steady", False, 0.0)
    n.update("steady", False, 31.0)
    assert "no sink" in n.last_error
    popen.returncode = 0  # スピーカーをつなぎ直した
    n.update("steady", False, 62.0)  # 再生が始まる（前回の失敗はまだ残る）
    n.update("steady", False, 93.0)  # 前回が正常終了と確認できる
    assert n.last_error is None


def test_test_play_works_even_while_muted():
    n, out, _ = make()
    run(n, [(0, "steady", False), (1, "normal", True)])
    assert n.play(2.0) is True
    assert out.pulses == 2


def test_close_terminates_a_running_sound():
    n, _, popen = make(output="speaker", popen=FakePopen(finish=False))
    n.update("steady", False, 0.0)
    n.close()
    assert popen.procs[0].returncode == -15
