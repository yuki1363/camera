from capper_monitor.config import WebConfig
from capper_monitor.web.frame_buffer import FrameBuffer
from capper_monitor.web.server import create_app


def test_status_endpoint_returns_current_state():
    buffer = FrameBuffer()
    buffer.update_status(state="steady", reason="line_detected", timestamp=123.0)
    app = create_app(buffer, WebConfig())
    client = app.test_client()

    response = client.get("/status")
    assert response.status_code == 200
    data = response.get_json()
    assert data["state"] == "steady"
    assert data["reason"] == "line_detected"
    assert data["timestamp"] == 123.0


def test_index_page_renders():
    buffer = FrameBuffer()
    app = create_app(buffer, WebConfig())
    client = app.test_client()

    response = client.get("/")
    assert response.status_code == 200
    assert b"stream.mjpg" in response.data


def test_stream_endpoint_returns_multipart_content_type():
    buffer = FrameBuffer()
    buffer.update_frame(b"fake-jpeg-bytes")
    app = create_app(buffer, WebConfig())
    client = app.test_client()

    response = client.get("/stream.mjpg")
    assert response.status_code == 200
    assert "multipart/x-mixed-replace" in response.content_type


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def test_nobody_is_viewing_until_someone_touches_the_buffer():
    clock = FakeClock()
    buffer = FrameBuffer(clock=clock)
    assert buffer.has_viewers() is False
    buffer.touch_viewer()
    assert buffer.has_viewers() is True
    clock.now += 4.9
    assert buffer.has_viewers() is True
    clock.now += 0.2  # 最後に見られてから5秒をこえた
    assert buffer.has_viewers() is False


def test_status_and_stream_requests_mark_the_buffer_as_viewed():
    buffer = FrameBuffer()
    buffer.update_frame(b"jpeg")
    client = create_app(buffer, WebConfig()).test_client()
    client.get("/status")
    assert buffer.has_viewers() is True

    other = FrameBuffer()
    other.update_frame(b"jpeg")
    response = create_app(other, WebConfig()).test_client().get("/stream.mjpg", buffered=False)
    next(response.response)  # 最初の1枚を取り出す
    assert other.has_viewers() is True
    response.close()


def test_default_stream_settings_match_the_camera_capture_size():
    web = WebConfig()
    assert (web.stream_width, web.stream_height, web.jpeg_quality) == (1280, 720, 85)
