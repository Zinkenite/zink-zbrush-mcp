"""Binary STL from a private ZBrush OBJ export, in OBJ coordinates."""

import math
import os
import struct
import tempfile
from array import array
from pathlib import Path


def _triangle(a, b, c):
    ux, uy, uz = (b[i] - a[i] for i in range(3))
    vx, vy, vz = (c[i] - a[i] for i in range(3))
    normal = (uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx)
    length = math.hypot(*normal)
    if not length:
        return None
    return struct.pack("<12fH", *(v / length for v in normal), *a, *b, *c, 0)


def convert_obj(source: Path, destination: Path, overwrite: bool) -> dict:
    """Write only complete files. Reject unsupported polygons and invalid indices."""
    if destination.suffix.lower() != ".stl":
        raise ValueError("STL output needs a .stl extension")
    if destination.exists() and not overwrite:
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    vertices = array("d")
    count = skipped = 0
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / "mesh.stl"
        with source.open("rb") as obj, staged.open("wb") as out:
            out.write(b"ZBrush MCP - OBJ coordinates".ljust(84, b"\0"))
            for line in obj:
                parts = line.partition(b"#")[0].split()
                if not parts:
                    continue
                if parts[0] == b"v":
                    xyz = tuple(map(float, parts[1:4]))
                    if len(xyz) != 3 or not all(math.isfinite(x) and abs(x) <= 3.4e38 for x in xyz):
                        raise ValueError("Invalid OBJ vertex")
                    vertices.extend(xyz)
                elif parts[0] == b"f":
                    if len(parts) not in (4, 5):
                        raise ValueError("Expected triangle or quad faces from ZBrush")
                    face = []
                    for item in parts[1:]:
                        idx = int(item.split(b"/", 1)[0])
                        start = 3 * (idx - 1) if idx > 0 else len(vertices) + 3 * idx
                        if not 0 <= start < len(vertices):
                            raise ValueError("Invalid OBJ vertex reference")
                        face.append(vertices[start:start + 3])
                    for i in range(1, len(face) - 1):
                        record = _triangle(face[0], face[i], face[i + 1])
                        if record is None:
                            skipped += 1
                            continue
                        out.write(record)
                        count += 1
            if not count:
                raise ValueError("No nondegenerate triangles in OBJ export")
            out.seek(80)
            out.write(struct.pack("<I", count))
        if overwrite:
            os.replace(staged, destination)
        else:
            # Windows rename fails if another writer created the output first.
            if os.name == "nt":
                staged.rename(destination)
            else:
                os.link(staged, destination)
    return {"exported": str(destination), "file_size": destination.stat().st_size,
            "triangles": count, "degenerate_skipped": skipped, "exists": True,
            "coordinates": "ZBrush OBJ export units"}
