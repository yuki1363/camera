from capper_monitor.notify.voice import VoiceNotifier


class FakeProc:
    def __init__(self, returncode=None, stderr=b""):
        self.returncode = returncode
        self.stderr = type("S", (), {"read": lambda s: stderr})()

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15


class FakePopen:
    """aplay の代わり。呼ばれた回数と引数を記録し、実際には鳴らさない。"""

    def __init__(self, finish=True, fail_with=None):
        self.calls = []
        self.finish = finish
        self.fail_with = fail_with
        self.procs = []

    def __call__(self, argv, **kwargs):
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append(argv)
        proc = FakeProc(returncode=0 if self.finish else None)
        self.procs.append(proc)
        return proc


def make(popen=None, interval=30.0):
    popen = popen or FakePopen()
    return VoiceNotifier("/x/refill.wav", ["aplay", "-q"], interval, popen=popen), popen


def run(notifier, steps):
    """steps: (時刻, 状態, リセット) の並びを順に流す。"""
    for now, state, reset in steps:
        notifier.update(state, reset, now)


def test_nothing_plays_while_normal():
    n, p = make()
    run(n, [(t, "normal", False) for t in range(0, 100, 5)])
    assert p.calls == []


def test_plays_immediately_then_repeats_every_interval():
    n, p = make()
    run(n, [(t, "steady", False) for t in range(0, 95, 5)])
    assert len(p.calls) == 4  # 0, 30, 60, 90秒
    assert p.calls[0] == ["aplay", "-q", "/x/refill.wav"]


def test_blink_state_also_counts_as_decrease():
    n, p = make()
    n.update("blink", False, 0.0)
    assert len(p.calls) == 1


def test_stops_when_back_to_normal_and_restarts_on_next_decrease():
    n, p = make()
    run(n, [(0, "steady", False), (10, "normal", False), (40, "normal", False)])
    assert len(p.calls) == 1
    n.update("steady", False, 50.0)
    assert len(p.calls) == 2  # 前回から30秒たっていなくても、新しい減少はすぐ鳴る


def test_reset_silences_until_the_decrease_ends_even_if_red_is_still_visible():
    n, p = make()
    n.update("steady", False, 0.0)
    n.update("normal", True, 5.0)      # リセットを押した（状態はNORMALへ強制される）
    run(n, [(t, "steady", False) for t in range(10, 200, 5)])  # 赤はまだ見えている
    assert len(p.calls) == 1
    assert n.muted is True


def test_after_reset_a_new_decrease_sounds_again():
    n, p = make()
    n.update("steady", False, 0.0)
    n.update("normal", True, 5.0)
    n.update("steady", False, 10.0)    # ミュート中
    n.update("normal", False, 20.0)    # 赤が消えた → ミュート解除
    assert n.muted is False
    n.update("steady", False, 25.0)
    assert len(p.calls) == 2


def test_reset_while_normal_does_not_silence_the_next_decrease():
    n, p = make()
    run(n, [(0, "normal", False), (1, "normal", True), (2, "normal", False)])
    n.update("steady", False, 3.0)
    assert len(p.calls) == 1


def test_reset_button_held_down_keeps_it_quiet_until_released_and_cleared():
    n, p = make()
    n.update("steady", False, 0.0)
    for t in (5.0, 6.0, 7.0):
        n.update("normal", True, t)
    n.update("normal", False, 8.0)     # 離した。赤が消えていれば解除される
    n.update("steady", False, 9.0)
    assert len(p.calls) == 2


def test_does_not_overlap_with_a_sound_that_is_still_playing():
    n, p = make(popen=FakePopen(finish=False), interval=1.0)
    run(n, [(0, "steady", False), (2, "steady", False), (4, "steady", False)])
    assert len(p.calls) == 1


def test_missing_player_does_not_raise_and_reports_the_error():
    n, p = make(popen=FakePopen(fail_with=FileNotFoundError("aplay")))
    n.update("steady", False, 0.0)
    assert "aplay" in n.last_error
    n.update("steady", False, 31.0)  # 何度失敗しても例外は出ない


def test_failed_playback_is_reported_on_the_next_attempt():
    class FailingPopen(FakePopen):
        def __call__(self, argv, **kwargs):
            self.calls.append(argv)
            return FakeProc(returncode=1, stderr="no soundcards found".encode())

    n, p = make(popen=FailingPopen())
    n.update("steady", False, 0.0)
    n.update("steady", False, 31.0)
    assert "no soundcards" in n.last_error


def test_test_play_works_even_while_muted():
    n, p = make()
    n.update("steady", False, 0.0)
    n.update("normal", True, 1.0)
    assert n.play(2.0) is True
    assert len(p.calls) == 2


def test_close_terminates_a_running_sound():
    n, p = make(popen=FakePopen(finish=False))
    n.update("steady", False, 0.0)
    n.close()
    assert p.procs[0].returncode == -15


def test_error_clears_after_a_playback_finishes_normally():
    popen = FakePopen(fail_with=FileNotFoundError("aplay"))
    n = VoiceNotifier("/x/refill.wav", ["aplay"], 30.0, popen=popen)
    n.update("steady", False, 0.0)
    assert n.last_error
    popen.fail_with = None          # スピーカーをつないだ
    n.update("steady", False, 31.0)  # 再生が始まる
    n.update("steady", False, 62.0)  # 前回が正常終了と確認できる
    assert n.last_error is None
