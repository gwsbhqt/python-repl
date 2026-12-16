"""Shared serialization for the public, synthetic REPL benchmarks."""

import hashlib
import json
import zipfile
from pathlib import Path


def json_bytes(value):
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        + "\n"
    ).encode("utf-8")


def put_bytes(archive, member, data):
    info = zipfile.ZipInfo(member, (2020, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, data)


def load_json(path):
    def unique_object(pairs):
        obj = {}
        for name, value in pairs:
            if name in obj:
                raise ValueError(f"duplicate JSON key: {name}")
            obj[name] = value
        return obj

    return json.loads(
        Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_object
    )


def same_json(a, b):
    return json_bytes(a) == json_bytes(b)


def digest(data):
    return hashlib.sha256(data).hexdigest()
