"""Preserve every native offset curve and verify the requested planar side."""
from __future__ import annotations

import math
from dataclasses import asdict, is_dataclass

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from backends.ocs import to_wcs_2d, wcs_bulge


def arc_points(center, radius, start, sweep, tolerance):
    step = 2 * math.acos(max(-1.0, 1 - min(tolerance / radius, 1.0)))
    count = max(2, math.ceil(abs(sweep) / max(step, 1e-9)))
    if count > 32768:
        raise ValueError('圆弧验证所需精度超过采样上限；请缩小任务范围')
    return [(center[0] + radius * math.cos(start + sweep*i/count),
             center[1] + radius * math.sin(start + sweep*i/count)) for i in range(count+1)]


def geometry(entity, tolerance):
    name = str(entity.ObjectName)
    if name == 'AcDbLine':
        a, b = tuple(entity.StartPoint), tuple(entity.EndPoint)
        if abs(a[2]-b[2]) > tolerance:
            raise ValueError('侧向判断仅支持平行WCS XY平面的线')
        return LineString([a[:2], b[:2]])
    normal = tuple(entity.Normal)
    if len(normal) != 3 or abs(abs(normal[2])-1) > 1e-8:
        raise ValueError('方向判断仅支持平行WCS XY平面的曲线')
    if name in ('AcDbCircle', 'AcDbArc'):
        center, radius = tuple(entity.Center), float(entity.Radius)
        if name == 'AcDbCircle':
            return Polygon(arc_points(center, radius, 0, math.tau, tolerance))
        a, b = tuple(entity.StartPoint), tuple(entity.EndPoint)
        start = math.atan2(a[1]-center[1], a[0]-center[0])
        end = math.atan2(b[1]-center[1], b[0]-center[0])
        sweep = (end-start) % math.tau if normal[2] > 0 else -((start-end) % math.tau)
        return LineString(arc_points(center, radius, start, sweep, tolerance))
    if name not in ('AcDbPolyline', 'AcDbLWPolyline', 'AcDb2dPolyline'):
        raise ValueError('侧向判断支持直线、圆弧、圆及二维多段线')
    coords = tuple(entity.Coordinates)
    stride = 3 if name == 'AcDb2dPolyline' else 2
    vertices = [to_wcs_2d(normal, coords[i], coords[i+1], float(entity.Elevation))
                for i in range(0, len(coords), stride)]
    closed = bool(entity.Closed)
    points = []
    from ezdxf.math import bulge_to_arc
    for i in range(len(vertices) if closed else len(vertices)-1):
        a, b = vertices[i], vertices[(i+1) % len(vertices)]
        bulge = wcs_bulge(normal, float(entity.GetBulge(i)))
        if abs(bulge) < 1e-12:
            points.append(a)
        else:
            center, _, _, radius = bulge_to_arc(a, b, bulge)
            start = math.atan2(a[1]-center.y, a[0]-center.x)
            points.extend(arc_points(center, radius, start, 4*math.atan(bulge), tolerance)[:-1])
        if len(points) > 200000:
            raise ValueError('轮廓验证点数超过上限')
    if not closed:
        points.append(vertices[-1])
    shape = Polygon(points) if closed else LineString(points)
    if shape.is_empty or not shape.is_valid or not shape.is_simple:
        raise ValueError('轮廓为空、自交或几何无效')
    return shape


def matches_direction(source, candidates, direction, tolerance):
    if not candidates or any(not isinstance(p, Polygon) or not p.is_valid for p in candidates):
        return False
    merged = unary_union(candidates)
    if sum(p.area for p in candidates)-merged.area > tolerance * max(1.0, merged.length):
        return False  # Do not silently deliver overlapping branches.
    if direction == 'outward':
        return merged.area > source.area and merged.buffer(tolerance*4).covers(source)
    return merged.area < source.area and source.buffer(tolerance*4).covers(merged)


def result_payload(entities, entity_info, direction, verified, tolerance=None):
    rows = [entity_info(e) for e in entities]
    rows = [asdict(r) if is_dataclass(r) else r for r in rows]
    result = dict(rows[0]) if len(rows) == 1 else {'handle': None}
    result.update(ok=True, entities=rows, handles=[r['handle'] for r in rows],
                  count=len(rows), split=len(rows)>1, direction=direction,
                  direction_verified=verified, source_preserved=True,
                  status='collapsed' if not rows else 'created')
    if tolerance is not None:
        result['verification_tolerance'] = tolerance
    return result


def offset(doc, handle, distance, side_x, side_y, direction, entity_info):
    d = float(distance)
    if not math.isfinite(d) or d == 0:
        raise ValueError('distance须为非零有限数，单位为图纸单位')
    if direction not in ('signed', 'outward', 'inward'):
        raise ValueError('direction须为signed/outward/inward')
    side = side_x is not None or side_y is not None
    if side and (side_x is None or side_y is None or not all(math.isfinite(v) for v in [side_x,side_y])):
        raise ValueError('side_x和side_y须同时为有限数')
    if direction != 'signed' and side:
        raise ValueError('显式外扩/内缩与侧向点不能同时指定')
    if (direction != 'signed' or side) and d < 0:
        raise ValueError('指定方向或侧向点时distance须为正数')
    ent = doc.HandleToObject(handle)
    created = []

    def create(amount):
        raw = ent.Offset(amount)
        try:
            rows = list(raw)
        except TypeError:
            rows = [raw]
        created.extend(rows)
        if not rows:
            raise ValueError('CAD未返回偏移曲线；请检查距离及源几何')
        return rows

    def discard(rows):
        failed = []
        for e in rows:
            try:
                e.Delete()
                created.remove(e)
            except Exception:
                failed.append(str(e.Handle))
        if failed:
            raise RuntimeError('偏移临时对象清理失败，请检查句柄: ' + ','.join(failed))

    try:
        if direction == 'signed' and not side:
            return result_payload(create(d), entity_info, direction, False)
        tolerance = max(abs(d)*1e-5, 1e-9)
        source = geometry(ent, tolerance)
        if direction != 'signed' and not isinstance(source, Polygon):
            raise ValueError('外扩/内缩需要闭合二维多段线或圆')
        if side:
            point = Point(float(side_x), float(side_y))
            edge = source.boundary if isinstance(source, Polygon) else source
            if edge.distance(point) <= tolerance*4:
                raise ValueError('侧向点位于源曲线上，无法确定方向')
            if isinstance(source, Polygon):
                direction = 'inward' if source.contains(point) else 'outward'
        if str(ent.ObjectName) == 'AcDbCircle' and direction == 'inward' and float(ent.Radius) <= d:
            return result_payload([], entity_info, direction, True, tolerance)
        if direction in ('outward', 'inward'):
            problems = []
            for amount in (d, -d):
                rows = []
                try:
                    rows = create(amount)
                    shapes = [geometry(e, tolerance) for e in rows]
                    if matches_direction(source, shapes, direction, tolerance):
                        return result_payload(rows, entity_info, direction, True, tolerance)
                    problems.append('候选不满足包含关系/闭合/无重叠要求')
                except Exception as exc:
                    problems.append(str(exc))
                discard(rows)
            raise ValueError('未取得可验证的'+direction+'结果（距离过大可能使区域消失）: '+'; '.join(problems))
        # Open curves: distance to the actual curve, not its box centre.
        pos, neg = create(d), create(-d)
        distances = [min(geometry(e,tolerance).distance(point) for e in rows) for rows in (pos,neg)]
        if abs(distances[0]-distances[1]) <= tolerance*4:
            raise ValueError('侧向点到两侧偏移曲线等距；请换一个更明确的侧向点')
        keep, drop = (pos,neg) if distances[0] < distances[1] else (neg,pos)
        discard(drop)
        return result_payload(keep, entity_info, 'side_point', True, tolerance)
    except Exception:
        discard(list(created))
        raise
