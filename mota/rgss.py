"""Data-only reader for Ruby Marshal 4.8 as used by RPG Maker XP."""
from pathlib import Path
from dataclasses import dataclass
import struct
import zlib


@dataclass
class Object:
    kind: str
    fields: dict

    def __getattr__(self, name):
        try:
            return self.fields[name]
        except KeyError:
            raise AttributeError(name) from None


@dataclass
class Table:
    size: tuple
    values: tuple

    def at(self, x, y=0, z=0):
        w, h, d = self.size
        if not (0 <= x < w and 0 <= y < h and 0 <= z < d):
            raise IndexError((x, y, z))
        return self.values[x + w * (y + h * z)]


def string(b):
    if isinstance(b, str):
        return b
    try:
        return b.decode("utf8")
    except UnicodeDecodeError:
        return b.decode("gbk")


class Reader:
    def __init__(self, data):
        self.data = memoryview(data)
        self.i = 0
        self.symbols = []
        self.objects = []

    def take(self, n):
        if n < 0 or self.i+n > len(self.data):
            raise ValueError("truncated Marshal field")
        b = self.data[self.i:self.i+n]
        self.i += n
        return bytes(b)

    def integer(self):
        k = int.from_bytes(self.take(1), "little", signed=True)
        if k == 0:
            return 0
        if abs(k) > 4:
            return k - 5 if k > 0 else k + 5
        return int.from_bytes(self.take(abs(k)), "little") - (1 << (-8*k) if k < 0 else 0)

    def blob(self):
        return self.take(self.integer())

    def remember(self, obj):
        self.objects.append(obj)
        return obj

    def fields(self):
        return {self.read().lstrip("@"): self.read() for _ in range(self.integer())}

    def read(self):
        tag = self.take(1)
        if tag in (b"0", b"T", b"F"):
            return {b"0": None, b"T": True, b"F": False}[tag]
        if tag == b"i":
            return self.integer()
        if tag == b":":
            sym = string(self.blob())
            self.symbols.append(sym)
            return sym
        if tag == b";":
            return self.symbols[self.integer()]
        if tag == b"@":
            return self.objects[self.integer()]
        if tag == b'"':
            return self.remember(self.blob())
        if tag == b"[":
            a = self.remember([])
            a.extend(self.read() for _ in range(self.integer()))
            return a
        if tag == b"{":
            h = self.remember({})
            for _ in range(self.integer()):
                key = self.read()
                h[key] = self.read()
            return h
        if tag == b"o":
            o = self.remember(Object(self.read(), {}))
            o.fields.update(self.fields())
            return o
        if tag == b"u":
            kind, raw = self.read(), self.blob()
            if kind == "Table":
                _, w, h, d, n = struct.unpack_from("<5I", raw)
                if n != w*h*d:
                    raise ValueError("invalid Table dimensions")
                return self.remember(Table((w,h,d), struct.unpack_from(f"<{n}h", raw, 20)))
            return self.remember(Object(kind, {"raw": raw}))
        if tag == b"f":
            return self.remember(float(self.blob().split(b"\0")[0]))
        raise ValueError(f"unknown Marshal tag {tag!r} at {self.i-1}")


def load(path):
    r = Reader(Path(path).read_bytes())
    if r.take(2) != b"\x04\x08":
        raise ValueError("expected Ruby Marshal 4.8")
    result = r.read()
    if r.i != len(r.data):
        raise ValueError("trailing data")
    return result


def script_source(row):
    # Some entries also carry a fourth field. The compressed source is field 2.
    return string(zlib.decompress(row[2]))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Read a cited RGSS script or common event range")
    parser.add_argument("data",type=Path)
    parser.add_argument("table",choices=["script","ce"])
    parser.add_argument("id",type=int)
    parser.add_argument("first",type=int)
    parser.add_argument("last",type=int)
    args = parser.parse_args()
    if args.table=="script":
        row = load(args.data / "Scripts.rxdata")[args.id]
        print(string(row[1]))
        rows = enumerate(script_source(row).splitlines(),1)
    else:
        ce = load(args.data / "CommonEvents.rxdata")[args.id]
        print(string(ce.name))
        def label(value):
            if isinstance(value, bytes):
                return string(value)
            if isinstance(value, list):
                return [label(v) for v in value]
            return value.kind if isinstance(value,Object) else value
        rows = ((i,f"{'  '*c.indent}{c.code} {label(c.parameters)}")
                for i,c in enumerate(ce.list))
    for i,line in rows:
        if args.first<=i<=args.last:
            print(i,line)
