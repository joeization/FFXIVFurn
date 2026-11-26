"""Reading / exporting ReMakePlace layouts for the refinement loop."""
from __future__ import annotations
import json
from copy import deepcopy
from pathlib import Path
from ..layout import rotate_quaternion_z


def read_layout(p):
    b = Path(p).read_bytes(); u16 = b[:2] in (b'\xff\xfe', b'\xfe\xff'); return json.loads(b.decode('utf-16' if u16 else 'utf-8-sig')), u16


def export_layout(src_layout, objs, scale):
    """Copy of the source layout with every non-removed object at its current pose (objs are in the same order as src_layout['interiorFurniture'])."""
    out = deepcopy(src_layout)
    items = []
    for obj, item in zip(objs, out['interiorFurniture'], strict=True):
        if obj.removed:
            continue
        transform = item['transform']
        transform['location'] = [obj.pivot[0] * scale, obj.pivot[1] * scale, obj.z * scale]
        delta = (obj.yaw - obj.p['yaw_degrees']) % 360
        if delta:
            transform['rotation'] = rotate_quaternion_z(transform['rotation'], delta)
        items.append(item)
    out['interiorFurniture'] = items
    return out


def write_layout(path, layout, u16):
    Path(path).write_bytes((json.dumps(layout, ensure_ascii=False, indent='\t') + '\n').encode('utf-16' if u16 else 'utf-8'))
