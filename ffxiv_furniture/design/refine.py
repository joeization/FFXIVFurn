"""Measure physical layout facts and validate edits proposed by a reviewer."""
from __future__ import annotations

from sys import float_info

from shapely.ops import unary_union

from . import place as P

FLOOR_LAYERS = ('solid', 'seat')


class Obj:
    def __init__(self, idx, placement, item):
        self.i = idx
        self.p = placement
        self.item = item
        self.pivot = tuple(placement['location_m'][:2])
        self.z = placement['location_m'][2]
        self.yaw = placement['yaw_degrees']
        self.layer = placement['layer']
        self.role = placement['role']
        self.removed = False

    @property
    def poly(self):
        return P.poly_at(self.item, self.yaw, self.pivot)

    @property
    def facing(self):
        return (self.item['front_deg'] + self.yaw) % 360

    def label(self):
        return f"#{self.i} {self.item['name']}"


def load_objects(placements, db):
    from .resolve import _geometry

    objs = []
    for i, pl in enumerate(placements):
        geo = _geometry(db, pl['item_id'])
        item = P.make_item({'item_id': pl['item_id'], 'role': pl['role'], 'zone': pl['zone']}, geo, i)
        objs.append(Obj(i, pl, item))
    return objs


def check(scene, objs):
    """Report modeled shell violations. Overlap and elevated furniture are legal."""
    bad = []
    for obj in objs:
        if obj.removed:
            continue
        poly = obj.poly
        if not scene.wall_cover.covers(poly):
            bad.append(f'{obj.label()} outside the floor')
        if obj.layer in (*FLOOR_LAYERS, 'top', 'rug') and scene.blocked(poly):
            bad.append(f'{obj.label()} inside a stair body')
        if obj.layer == 'wall' and poly.distance(scene.boundary) >= 0.06:
            bad.append(f'{obj.label()} not on a wall')
    return bad


def measure(scene, objs):
    """Return geometric observations in metres and square metres, plus shell violations."""
    live = [obj for obj in objs if not obj.removed]
    footprints = [obj.poly.intersection(scene.free) for obj in live if obj.layer in FLOOR_LAYERS]
    occupied = unary_union(footprints).area
    return {
        'facts': {
            'furniture_count': len(live),
            'floor_area_excluding_stairs_m2': round(scene.free.area, 3),
            'floor_area_covered_by_solid_and_seat_footprints_m2': round(occupied, 3),
            'floor_area_outside_solid_and_seat_footprints_m2': round(scene.free.area - occupied, 3),
        },
        'hard_violations': check(scene, live),
    }


def _number(value):
    return type(value) in (int, float) and -float_info.max <= value <= float_info.max


def try_op(scene, objs, op):
    """Apply a single edit, rolling back if it introduces a new shell violation."""
    obj = next((obj for obj in objs if obj.i == op.get('instance') and not obj.removed), None)
    if obj is None:
        return {'op': op, 'accepted': False, 'reason': 'unknown or removed instance'}

    kind = op.get('op')
    pivot, yaw, removed = obj.pivot, obj.yaw, obj.removed
    if kind in ('rotate', 'place'):
        angle = op.get('yaw', obj.yaw)
        if kind == 'rotate' and 'yaw' not in op:
            delta = op.get('yaw_delta')
            angle = obj.yaw + delta if _number(delta) else None
        if not _number(angle):
            return {'op': op, 'accepted': False, 'reason': 'bad yaw'}
        center = (op.get('x'), op.get('y')) if kind == 'place' else obj.poly.centroid.coords[0]
        if not all(_number(value) for value in center):
            return {'op': op, 'accepted': False, 'reason': 'place needs numeric x and y (footprint centre, world metres)'}
        yaw = angle % 360
        pivot = P.pivot_for_center(obj.item, yaw, center)
    elif kind == 'move':
        dx, dy = op.get('dx', 0), op.get('dy', 0)
        if not all(_number(value) for value in (dx, dy)):
            return {'op': op, 'accepted': False, 'reason': 'move needs numeric offsets (world metres)'}
        pivot = (obj.pivot[0] + dx, obj.pivot[1] + dy)
    elif kind == 'remove':
        removed = True
    else:
        return {'op': op, 'accepted': False, 'reason': 'unknown op'}

    if not all(_number(value) for value in pivot):
        return {'op': op, 'accepted': False, 'reason': 'invalid resulting position'}
    saved = (obj.pivot, obj.yaw, obj.removed)
    if (pivot, yaw, removed) == saved:
        return {'op': op, 'accepted': False, 'reason': 'no change'}

    before = set(check(scene, [obj]))
    obj.pivot, obj.yaw, obj.removed = pivot, yaw, removed
    new = [violation for violation in check(scene, [obj]) if violation not in before]
    if new:
        obj.pivot, obj.yaw, obj.removed = saved
        return {'op': op, 'accepted': False, 'reason': 'violates hard constraint: ' + new[0]}
    return {'op': op, 'accepted': True, 'reason': 'ok'}
