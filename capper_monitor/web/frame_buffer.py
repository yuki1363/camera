from __future__ import annotations

import threading
import time
from typing import Callable, Optional

# この秒数以内に映像・状態を取りに来た人がいれば「見られている」とみなす
_VIEWER_TIMEOUT_S = 5.0


class FrameBuffer:
    """メインループ→Web配信スレッドへ最新フレーム(JPEG)と状態をロック付きで共有する。

    カメラハードウェアへは常にメインループのみがアクセスし、Web配信スレッドは
    このバッファを読むだけにすることで、カメラの二重オープン・リソース競合を避ける。
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._last_viewed_at: Optional[float] = None
        self._lock = threading.Lock()
        self._jpeg_bytes: Optional[bytes] = None
        self._status: dict = {"state": "normal", "reason": "startup", "timestamp": None}

    def update_frame(self, jpeg_bytes: bytes) -> None:
        with self._lock:
            self._jpeg_bytes = jpeg_bytes

    def get_frame(self) -> Optional[bytes]:
        with self._lock:
            return self._jpeg_bytes

    def touch_viewer(self) -> None:
        """Web側が映像や状態を取りに来たときに呼ぶ。見ている人がいるかの判定に使う。"""
        with self._lock:
            self._last_viewed_at = self._clock()

    def has_viewers(self) -> bool:
        """誰も見ていないときは、映像の縮小とJPEG化（CPUを使う）を省くために使う。"""
        with self._lock:
            return self._last_viewed_at is not None and self._clock() - self._last_viewed_at <= _VIEWER_TIMEOUT_S

    def update_status(self, **fields) -> None:
        with self._lock:
            self._status = dict(fields)

    def get_status(self) -> dict:
        with self._lock:
            return dict(self._status)
