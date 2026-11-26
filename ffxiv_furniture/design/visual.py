"""Review renders, apply model edits with shell checks, and render the result.

For external review, write round-N-request.txt and pause until the next invocation
with a round-N-reply.json in the same exchange directory.
"""
from __future__ import annotations
import json
import re
from pathlib import Path
from .plan import MODEL, call_agy, parse_json_reply
from . import refine as R
from .layout_io import export_layout, read_layout, write_layout

DEFAULT_ROUNDS = 3
ZONE_VIEWS = 4


class WaitingForReply(Exception):
    pass


def zone_cameras(objs, limit=6):
    """Close-up cameras: one per zone (largest zones first), elevated, looking at the zone's furniture from the south-west (walls are hidden in cutaway views)."""
    zones = {}
    for o in objs:
        if o.removed or o.layer == 'rug': continue
        c = o.poly.centroid; zones.setdefault(o.p['zone'], []).append((c.x, c.y))
    cams = []
    for name, pts in sorted(zones.items(), key=lambda kv: -len(kv[1]))[:limit]:
        cx = sum(p[0] for p in pts) / len(pts); cy = sum(p[1] for p in pts) / len(pts)
        cams.append({'name': f'zone: {name}'[:40], 'position': [cx - 4.2, cy - 4.2, 4.6], 'target': [cx, cy, 0.7], 'fov': 60, 'cutaway': True})
    return cams


def _render_job(args):
    """Runs in its own process so the three view groups render in parallel."""
    layout_path, out, kw = args
    from ..rendering.pipeline import run_pipeline
    run_pipeline(layout_path, out, artifacts=True, overwrite=True, **kw)
    return str(out)


def render_round(layout_path, out, objs, *, root, state=None):
    """Renders unmirrored views for the model, the three groups in parallel processes. Returns [(caption, path)].
    Each view costs minutes on a full room, so only what the reviewer uses is rendered: the top view, overview + entry, and close-ups of the biggest zones.
    `state` carries the overview/entry cameras chosen in round 1 so later rounds skip the corner search."""
    from concurrent.futures import ProcessPoolExecutor
    out = Path(out); state = state if state is not None else {}
    common = dict(db_path=root / 'data/furniture.sqlite3', room_context=True, rough_room_finish=True, approximate_tint=False, mirror_view=False, labels=True)
    jobs = []
    if not _has_images(out / 'three'): jobs.append((layout_path, out / 'three', dict(three_view=True, view_names=['top'], size=(960, 640), **common)))
    if not _has_images(out / 'main'):
        if state.get('main_cameras'): jobs.append((layout_path, out / 'main', dict(cameras=state['main_cameras'], size=(960, 640), **common)))
        else: jobs.append((layout_path, out / 'main', dict(view_names=['overview', 'entry'], size=(960, 640), **common)))
    cams = zone_cameras(objs, limit=ZONE_VIEWS)
    if cams and not _has_images(out / 'zones'): jobs.append((layout_path, out / 'zones', dict(cameras=cams, size=(800, 540), **common)))
    if len(jobs) > 1:
        with ProcessPoolExecutor(len(jobs)) as ex: list(ex.map(_render_job, jobs))
    elif jobs: _render_job(jobs[0])
    state.setdefault('main_cameras', [v['camera'] for v in _manifest_views(out / 'main')])
    return _cached_files(out)


def furniture_rows(objs):
    rows = []
    for o in objs:
        if o.removed: continue
        poly = o.poly
        b = poly.bounds
        rows.append({'id': o.i, 'image_label': len(rows) + 1, 'zone': o.p['zone'], 'name': o.item['name'], 'role': o.role, 'layer': o.layer,
                     'x': round(poly.centroid.x, 2), 'y': round(poly.centroid.y, 2), 'z': round(o.z, 2), 'placement_note': o.p.get('note', ''),
                     'yaw_deg': round(o.yaw, 1), 'faces_deg': round(o.facing, 1), 'size_m': [round(b[2] - b[0], 2), round(b[3] - b[1], 2), round(o.item['height'], 2)]})
    return rows


def _manifest_views(directory):
    path = directory / 'manifest.json'
    return json.loads(path.read_text(encoding='utf-8'))['views'] if path.is_file() else []


def _has_images(directory):
    views = _manifest_views(directory)
    return bool(views) and all(Path(view['image']).is_file() for view in views)


def _cached_files(out_dir):
    captions = {'three': 'TOP view (+x right, +y up; walls hidden)',
                'main': '{name} view', 'zones': '{name} (close-up)'}
    files = []
    for group, caption in captions.items():
        for i, view in enumerate(_manifest_views(Path(out_dir) / group), 1):
            image = Path(view['image'])
            if image.is_file():
                files.append((caption.format(name=view['camera'].get('name', i)), str(image.resolve())))
    return files


def _image_rows(files):
    return [{'caption': caption, 'file': file} for caption, file in files]


def build_prompt(n, rounds, request, plan, objs, files, house_size, facts, history, prev_files, *, allow_remove):
    concept = (plan or {}).get('concept') or {}
    intent_keys = ('style_keywords', 'palette', 'mood', 'density_intent', 'focal_points',
                   'circulation_plan', 'negative_space', 'rhythm', 'lighting_plan')
    intent = {key: concept[key] for key in intent_keys if key in concept}
    comparison = ''
    if history:
        previous = history[-1]
        result = {key: previous[key] for key in ('verdict', 'impression', 'problems', 'ops')}
        comparison = f"""
YOUR PREVIOUS ROUND ({previous['round']})
Your verdict and edit results, including the parameters and reasons for refusals: {json.dumps(result, ensure_ascii=False)}
Open these pictures from BEFORE the previous edits and compare with the current pictures:
{json.dumps(_image_rows(prev_files), ensure_ascii=False)}
Describe what changed and whether it helped.
"""
    removal = 'You may also propose {"instance":id,"op":"remove"}.' if allow_remove else 'Removal is disabled for this run.'
    return f"""You are the interior designer reviewing an FFXIV {house_size} ground floor (round {n} of at most {rounds}).
Original request: {request}
Design intent: title {(plan or {}).get('title')!r}, theme {(plan or {}).get('theme')!r}; {json.dumps(intent, ensure_ascii=False)}.
Zone composition self-check from planning (intended focal points, walking routes, and open space; verify each against the renders):
{json.dumps(concept.get('zone_composition', {}), ensure_ascii=False)}

Open every CURRENT render with your image-reading tool:
{json.dumps(_image_rows(files), ensure_ascii=False)}
In the unmirrored TOP view, world +x is image RIGHT and +y is image UP. The preview has approximate textures and lighting.
Furniture (footprint-centre x/y in world metres, vertical pivot z, yaw counter-clockwise, facing 0 = +x and 90 = +y):
{json.dumps(furniture_rows(objs), ensure_ascii=False)}
Use the stable "id" for edits. "image_label" is the number drawn on the current renders and can change after removals.
Measured layout facts and hard shell violations: {json.dumps(facts, ensure_ascii=False)}
{comparison}
Judge from the pictures and the brief. Look for clear focal points, varied rhythm, deliberate open space, usable circulation, and a readable purpose for each zone.
FFXIV allows overlap and layering. Judge how they look in context. Read placement notes and consider groups and lines of architecture as a whole.
Use a qualitative verdict only. Propose up to one edit per id per round, with a short reason for each edit:
{{"instance":id,"op":"rotate","yaw":deg}} or {{"instance":id,"op":"rotate","yaw_delta":deg}},
{{"instance":id,"op":"move","dx":m,"dy":m}}, or {{"instance":id,"op":"place","x":m,"y":m,"yaw":deg(optional)}}.
Place sets the footprint centre and keeps the current height. {removal}
Edits are checked against modeled floor boundaries, stair bodies, and wall mounts.
Reply with ONLY JSON: {{"verdict":"good"|"needs_work","impression":"2-4 sentences on the current renders","problems":["..."],"ops":[{{"instance":id,"op":"...",...,"reason":"..."}}]}}
Say "good" only if you would be happy to show this room; then ops should be empty."""


def parse_reply(text):
    try:
        reply = parse_json_reply(text)
    except (ValueError, AttributeError):
        reply = json.loads(re.sub(r'^```(?:json)?\s*|\s*```$', '', text.strip()))
    if not isinstance(reply, dict) or reply.get('verdict') not in ('good', 'needs_work'):
        raise ValueError('reply needs a good or needs_work verdict')
    if not isinstance(reply.get('ops'), list) or not isinstance(reply.get('problems'), list):
        raise ValueError('reply needs ops and problems arrays')
    if not isinstance(reply.get('impression'), str) or not all(isinstance(p, str) for p in reply['problems']):
        raise ValueError('reply needs text for impression and each problem')
    return reply


def _render_layout(directory, src_layout, objs, scale, u16, *, root, state):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'layout.json'
    layout = export_layout(src_layout, objs, scale)
    if path.exists():
        if read_layout(path)[0] != layout:
            raise ValueError(f'Layout changed for {directory}. Start a new refinement run.')
    else:
        write_layout(path, layout, u16)
    files = render_round(path, directory, objs, root=root, state=state)
    if not files:
        raise ValueError(f'No review images were produced in {directory}')
    return files


def _external_reply(directory, n, prompt):
    directory.mkdir(parents=True, exist_ok=True)
    request = directory / f'round-{n}-request.txt'
    response = directory / f'round-{n}-reply.json'
    if request.exists():
        if request.read_text(encoding='utf-8') != prompt:
            raise ValueError(f'Existing request differs at {request}. Use a fresh exchange directory for a new run.')
    elif response.exists():
        raise ValueError(f'Found {response} without its matching request at {request}')
    else:
        request.write_text(prompt, encoding='utf-8')
    if not response.exists():
        raise WaitingForReply(f'open the images listed in {request}, write {response}, then rerun the same command')
    return response.read_text(encoding='utf-8-sig'), response


def _apply_edits(scene, objs, ops, allow_remove):
    results = []
    seen = set()
    for proposed in ops:
        op = {key: proposed[key] for key in ('op', 'instance', 'yaw', 'yaw_delta', 'dx', 'dy', 'x', 'y')
              if key in proposed} if isinstance(proposed, dict) else {}
        instance = op.get('instance')
        if not isinstance(op.get('op'), str) or type(instance) is not int:
            result = {'op': {}, 'accepted': False, 'reason': 'malformed op'}
        elif instance in seen:
            result = {'op': op, 'accepted': False, 'reason': 'second edit for the same id in one round'}
        elif op['op'] == 'remove' and not allow_remove:
            result = {'op': op, 'accepted': False, 'reason': 'removal disabled (--no-remove)'}
        else:
            result = R.try_op(scene, objs, op)
        if type(instance) is int:
            seen.add(instance)
        if isinstance(proposed, dict) and isinstance(proposed.get('reason'), str):
            result['model_reason'] = proposed['reason']
        results.append(result)
    return results


def critique_loop(scene, objs, design_dir, out_dir, src_layout, scale, u16, report, *,
                  root, request='', model=MODEL, rounds=DEFAULT_ROUNDS, allow_remove=True, external_dir=None):
    if rounds < 1:
        raise ValueError('rounds must be at least 1')
    out_dir = Path(out_dir)
    plan_path = Path(design_dir) / 'plan.json'
    plan = json.loads(plan_path.read_text(encoding='utf-8')) if plan_path.is_file() else {}
    request = request or report.get('request') or plan.get('title', '')
    history = []
    prev_files = []
    render_state = {}
    for n in range(1, rounds + 1):
        rd = out_dir / f'round-{n}'
        files = _render_layout(rd, src_layout, objs, scale, u16, root=root, state=render_state)
        prompt = build_prompt(n, rounds, request, plan, objs, files, report['house_size'],
                              R.measure(scene, objs), history, prev_files, allow_remove=allow_remove)
        (rd / 'review-request.txt').write_text(prompt, encoding='utf-8')
        if external_dir is not None:
            response, response_path = _external_reply(Path(external_dir), n, prompt)
            raw = response
        else:
            read_dirs = (rd, out_dir / f'round-{n - 1}') if prev_files else (rd,)
            response, stderr = call_agy(prompt, model=model, workdir=rd, name='review-prompt', timeout=600,
                                        read_dirs=read_dirs)
            raw = response + '\n---STDERR---\n' + stderr
        (rd / 'review-response.json').write_text(raw, encoding='utf-8')

        images = [file for _, file in files]
        try:
            reply = parse_reply(response)
        except ValueError as exc:
            if external_dir is not None:
                raise WaitingForReply(f'correct {response_path} ({exc}), then rerun the same command') from exc
            history.append({'round': n, 'verdict': 'unparseable', 'impression': str(exc),
                            'problems': [], 'ops': [], 'images': images})
            return history, 'unparseable model reply'

        results = _apply_edits(scene, objs, reply['ops'], allow_remove) if reply['verdict'] == 'needs_work' else []
        history.append({'round': n, 'verdict': reply['verdict'], 'impression': reply['impression'],
                        'problems': reply['problems'], 'ops': results, 'images': images})
        if reply['verdict'] == 'good':
            return history, 'the model judged the room good'
        if not any(result['accepted'] for result in results):
            return history, 'the model proposed nothing that could be applied'
        prev_files = files

    _render_layout(out_dir / 'final-review', src_layout, objs, scale, u16, root=root, state=render_state)
    return history, f'round limit ({rounds}) reached'
