"""测试辅助：按现场字段顺序快速构造帧并喂给引擎。"""
from __future__ import annotations

from device_replay import load_profile, read_frames
from transferhub.engine import HubEngine
from transferhub.wire import encode_frame


def fresh_engine() -> HubEngine:
    return HubEngine(load_profile())


class FrameFactory:
    def __init__(self, profile=None):
        self.profile = profile or load_profile()
        self._arrival = 0

    def frame(self, source: str, type_: str, values: dict, *,
              received: int, captured: int | None = None) -> dict:
        self._arrival += 1
        return encode_frame(
            type_, values, self.profile["wire_fields"],
            arrival=self._arrival, received=received,
            captured=received if captured is None else captured,
            source=source,
        )


def replay_recorded(engine: HubEngine | None = None):
    engine = engine or fresh_engine()
    frames = list(read_frames())
    for frame in frames:
        engine.ingest(frame)
    return engine, frames
