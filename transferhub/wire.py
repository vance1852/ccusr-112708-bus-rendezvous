"""设备协议编解码。

现场帧为 JSON 信封加按 ``wire_fields`` 顺序排列的字符串参数。
本模块负责把参数按字段名还原成带类型的事件字典，以及反向编码，
使领域引擎不依赖参数位置约定。
"""
from __future__ import annotations

from dataclasses import dataclass

# 各字段的还原类型；未列出的字段保持字符串。
_INT_FIELDS = {"人数", "下车人数", "截至秒", "最近离站秒", "arrival", "received", "captured"}


@dataclass(frozen=True)
class Frame:
    arrival: int
    received: int
    captured: int
    source: str
    type: str
    args: list[str]

    def decode(self, wire_fields: dict[str, str]) -> dict:
        names = wire_fields[self.type].split()
        if len(names) != len(self.args):
            raise ValueError(f"{self.type} 需要 {len(names)} 个字段，收到 {len(self.args)} 个")
        payload: dict = {}
        for name, raw in zip(names, self.args):
            payload[name] = int(raw) if name in _INT_FIELDS else raw
        return payload


def decode_frame(raw: dict, wire_fields: dict[str, str]) -> dict:
    return Frame(
        arrival=raw["arrival"],
        received=raw["received"],
        captured=raw["captured"],
        source=raw["source"],
        type=raw["type"],
        args=list(raw["args"]),
    ).decode(wire_fields)


def encode_frame(
    type_: str, values: dict, wire_fields: dict[str, str],
    *, arrival: int, received: int, captured: int, source: str,
) -> dict:
    """按现场字段顺序把字典重新编码成线路帧。"""
    names = wire_fields[type_].split()
    try:
        args = [str(values[name]) for name in names]
    except KeyError as exc:  # pragma: no cover - 编程错误直接暴露
        raise KeyError(f"{type_} 缺少字段 {exc.args[0]}") from None
    return {
        "arrival": arrival,
        "received": received,
        "captured": captured,
        "source": source,
        "type": type_,
        "args": args,
    }
