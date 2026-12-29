import pytest


@pytest.fixture
def mock_pin_factory():
    from gpiozero.pins.mock import MockFactory

    factory = MockFactory()
    yield factory
    factory.reset()


@pytest.fixture(autouse=True)
def _isolate_voice_state_file(tmp_path, monkeypatch):
    """設定の既定のミュート保存先（/var/tmp）を、テストごとの一時ファイルに差し替える（テスト同士・実機の状態を汚さない）。"""
    from capper_monitor.notify import voice

    original = voice.VoiceNotifier.__init__
    default = "/var/tmp/capper-monitor-voice.json"

    def init(self, *args, state_path=None, **kwargs):
        if state_path == default:
            state_path = str(tmp_path / "voice_state.json")
        original(self, *args, state_path=state_path, **kwargs)

    monkeypatch.setattr(voice.VoiceNotifier, "__init__", init)
