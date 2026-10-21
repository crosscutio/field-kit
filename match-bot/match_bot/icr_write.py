"""Write geocoded coordinates back to ICR Locations on a FHIR R4 server.

The FHIR server is the registry's master copy; the SDI the sites were read
from is rebuilt from it, so a write shows up there after the next refresh.
Every write is one transaction per Location:

* ``PUT Location/<id>`` with ``If-Match`` on the version read at preview,
  so a record someone else changed in the meantime is refused, not overwritten;
* ``POST Provenance``: target = the new Location version, activity
  ``relocate``, the old version and the survey responses behind the linked
  place as entities.

The position's spatial-index cells (quadkey, geohash) are recomputed and a
quadkey at level 18 is added when missing, as kiln does at import. A
Location carrying an H3 cell is refused: H3 needs a library this tool does
not ship. ``partOf`` is never changed: a point outside its admin unit is
refused instead.
"""

import copy
import math
import uuid
from datetime import datetime, timezone

from match_bot.icr_fhir import _pages, _url
from match_bot.icr_sdi import IcrError, http_json, http_send

ICR = 'https://icr.healthcampaigns.org'
SPATIAL_EXT = ICR + '/StructureDefinition/spatial-index'
# proposed in the ICR change-over-time draft; not yet in the IG
CHANGE_SYSTEM = ICR + '/CodeSystem/location-change-type'
TAG = {'system': 'https://crosscut.io/CodeSystem/match-bot', 'code': 'community-geocoder',
       'display': 'Community Geocoder'}
AGENT = 'match-bot community geocoder'
QUADKEY_LEVEL = 18
SAME = 1e-7          # degrees: closer than this is the same point
ID_CHUNK = 100


# ---- server ---------------------------------------------------------------

def write_capability(base, headers=None):
    """Refuse early when the server cannot take this tool's writes."""
    cs = http_json(base.rstrip('/') + '/metadata', headers)
    if not isinstance(cs, dict) or cs.get('resourceType') != 'CapabilityStatement':
        raise IcrError(f'No CapabilityStatement came back from {base}/metadata')
    can, system = {}, set()
    for rest in cs.get('rest', []):
        system |= {i.get('code') for i in rest.get('interaction', [])}
        for r in rest.get('resource', []):
            can[r.get('type')] = {i.get('code') for i in r.get('interaction', [])}
    missing = []
    if 'update' not in can.get('Location', set()):
        missing.append('update Locations')
    if 'create' not in can.get('Provenance', set()):
        missing.append('create Provenance')
    if 'transaction' not in system:
        missing.append('run transactions')
    if missing:
        raise IcrError('This server cannot ' + ', '.join(missing))


def fetch_live(base, headers, ids):
    """{id: Location} as the server holds them now."""
    out, ids = {}, [i for i in dict.fromkeys(ids) if i]
    for k in range(0, len(ids), ID_CHUNK):
        chunk = ids[k:k + ID_CHUNK]
        url = _url(base, 'Location', _id=','.join(chunk), _count=ID_CHUNK)
        for e in _pages(url, headers):
            r = e.get('resource') or {}
            if r.get('resourceType') == 'Location' and r.get('id'):
                out[r['id']] = r
    return out


def location(base, headers, loc_id):
    r = http_json(_url(base, 'Location/' + loc_id), headers)
    if not isinstance(r, dict) or r.get('resourceType') != 'Location':
        raise IcrError(f'Location/{loc_id} is not on this server')
    return r


# ---- geometry -------------------------------------------------------------

def position(res):
    """(lat, lon) of a Location, or None."""
    p = (res or {}).get('position') or {}
    try:
        return float(p['latitude']), float(p['longitude'])
    except (KeyError, TypeError, ValueError):
        return None


def same_point(a, b):
    if a is None or b is None:
        return a is None and b is None
    return abs(a[0] - b[0]) < SAME and abs(a[1] - b[1]) < SAME


def distance_m(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371008.8 * math.asin(math.sqrt(h))


def quadkey(lat, lon, level=QUADKEY_LEVEL):
    """Bing-tile quadkey, as kiln and the ICR build scripts compute it."""
    lat = max(min(lat, 85.05112878), -85.05112878)
    n = 1 << level
    x = int((lon + 180) / 360 * n)
    s = math.sin(math.radians(lat))
    y = int((0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n)
    x, y = min(max(x, 0), n - 1), min(max(y, 0), n - 1)
    return ''.join(str(((x >> i) & 1) + 2 * ((y >> i) & 1)) for i in range(level - 1, -1, -1))


GEOHASH = '0123456789bcdefghjkmnpqrstuvwxyz'


def geohash(lat, lon, precision):
    lo, hi = [-90.0, -180.0], [90.0, 180.0]
    out, bit, ch, even = [], 0, 0, True
    while len(out) < precision:
        i = 1 if even else 0
        mid = (lo[i] + hi[i]) / 2
        v = lon if even else lat
        if v >= mid:
            ch = ch * 2 + 1
            lo[i] = mid
        else:
            ch *= 2
            hi[i] = mid
        even, bit = not even, bit + 1
        if bit == 5:
            out.append(GEOHASH[ch])
            bit = ch = 0
    return ''.join(out)


def _cell_parts(ext):
    parts = {e.get('url'): e for e in ext.get('extension', [])}
    system = (parts.get('system') or {}).get('valueCode')
    level = (parts.get('level') or {}).get('valueUnsignedInt')
    return system, level


def cells(res):
    return [e for e in (res or {}).get('extension', []) if e.get('url') == SPATIAL_EXT]


def has_h3(res):
    return any(_cell_parts(e)[0] == 'h3' for e in cells(res))


def _cell(system, level, value):
    return {'url': SPATIAL_EXT, 'extension': [{'url': 'system', 'valueCode': system},
                                              {'url': 'level', 'valueUnsignedInt': level},
                                              {'url': 'cell', 'valueString': value}]}


def apply_position(res, lat, lon):
    """A copy of the Location at (lat, lon): quadkey/geohash cells recomputed
    at their levels and a level-18 quadkey added when missing."""
    out = copy.deepcopy(res)
    out['position'] = {'longitude': lon, 'latitude': lat}
    keep, new = [], []
    for e in out.get('extension', []):
        if e.get('url') != SPATIAL_EXT:
            keep.append(e)
            continue
        system, level = _cell_parts(e)
        if system == 'quadkey' and level:
            new.append(_cell('quadkey', level, quadkey(lat, lon, level)))
        elif system == 'geohash' and level:
            new.append(_cell('geohash', level, geohash(lat, lon, level)))
        else:
            keep.append(e)
    if not any(_cell_parts(e) == ('quadkey', QUADKEY_LEVEL) for e in new):
        new.append(_cell('quadkey', QUADKEY_LEVEL, quadkey(lat, lon)))
    out['extension'] = keep + new
    return out


def restore_position(res, before):
    """A copy of the Location with the position and cells it had before a push."""
    out = copy.deepcopy(res)
    out.pop('position', None)
    if before.get('position'):
        out['position'] = before['position']
    ext = [e for e in out.get('extension', []) if e.get('url') != SPATIAL_EXT] + list(before.get('cells') or [])
    if ext:
        out['extension'] = ext
    else:
        out.pop('extension', None)
    return out


def snapshot(res):
    """What a revert needs to put back."""
    return {'position': (res or {}).get('position'), 'cells': cells(res)}


def tagged(res):
    out = copy.deepcopy(res)
    meta = out.setdefault('meta', {})
    tags = meta.setdefault('tag', [])
    if not any(t.get('system') == TAG['system'] and t.get('code') == TAG['code'] for t in tags):
        tags.append(dict(TAG))
    return out


# ---- boundary check -------------------------------------------------------

class Boundaries:
    """The registry's admin units by level, for an independent check that a
    point lies inside the unit its Location belongs to."""

    def __init__(self, by_level):
        from match_bot.gui.spatial import _shapely
        _, self._Point, shape = _shapely()
        self.levels = {}
        for level, gj in (by_level or {}).items():
            codes, names = {}, {}
            for f in (gj or {}).get('features', []):
                if not f.get('geometry'):
                    continue
                g, pr = shape(f['geometry']), f.get('properties') or {}
                for k in ('pcode', 'id'):
                    if pr.get(k):
                        codes[str(pr[k])] = (g, pr.get('name') or pr[k])
                if pr.get('name'):
                    names.setdefault(str(pr['name']).strip().lower(), []).append((g, pr['name']))
            self.levels[int(level)] = (codes, names)

    def _unit(self, level, code, name):
        codes, names = self.levels.get(level, ({}, {}))
        if code and str(code) in codes:
            return codes[str(code)]
        hits = names.get(str(name or '').strip().lower(), [])
        return hits[0] if len(hits) == 1 else None

    def check(self, row, lat, lon):
        """None when the point is inside the row's admin2 unit (admin1 when no
        admin2 unit is known), else the reason it is refused."""
        for level in (2, 1):
            unit = self._unit(level, row.get(f'admin{level}_code'), row.get(f'admin{level}_name'))
            if unit:
                g, name = unit
                return None if g.covers(self._Point(lon, lat)) else f'Outside {name}'
        return 'No admin boundary to check against'


# ---- plan -----------------------------------------------------------------

def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def plan_changes(rows, live, boundaries):
    """One entry per candidate row: what would change, and why a row is blocked.

    ``rows``: dicts with ``id`` (the Location id), ``lat``/``lon`` (the new
    point), ``pulled_lat``/``pulled_lon`` (the point when it was read from the
    registry), admin codes/names, and display fields passed through."""
    out = []
    for r in rows:
        res = live.get(r['id'])
        new = (_num(r.get('lat')), _num(r.get('lon')))
        pl, po = _num(r.get('pulled_lat')), _num(r.get('pulled_lon'))
        pulled = (pl, po) if pl is not None and po is not None else None
        cur = position(res)
        e = {k: r.get(k, '') for k in ('id', 'row_id', 'name', 'path', 'source', 'reason', 'evidence')}
        e.update(lat=new[0], lon=new[1], cur_lat=cur[0] if cur else None, cur_lon=cur[1] if cur else None,
                 version=((res or {}).get('meta') or {}).get('versionId', ''),
                 kind='overwrite' if cur else 'fill', moved_m=None, blocked='')
        if cur and None not in new:
            e['moved_m'] = round(distance_m(cur, new))
        if None in new or not (-90 <= new[0] <= 90 and -180 <= new[1] <= 180):
            e['blocked'] = 'Coordinates out of range'
        elif res is None:
            e['blocked'] = 'Not on this FHIR server'
        elif not e['version']:
            e['blocked'] = 'The server record has no version to check against'
        elif not same_point(cur, pulled):
            e['blocked'] = 'Changed in the ICR since it was pulled'
        elif cur and same_point(cur, new):
            e['blocked'] = 'Already at this point'
        elif has_h3(res):
            e['blocked'] = 'Has an H3 cell this tool cannot recompute'
        else:
            e['blocked'] = boundaries.check(r, new[0], new[1]) or ''
        out.append(e)
    return out


# ---- write ----------------------------------------------------------------

def _next_version(v):
    return str(int(v) + 1) if str(v).isdigit() else ''


def provenance(loc_id, old_version, reason, evidence=(), revert=False):
    nv = _next_version(old_version)
    entity = [{'role': 'revision', 'what': {'reference': f'Location/{loc_id}/_history/{old_version}'}}]
    entity += [{'role': 'source', 'what': {'reference': f'QuestionnaireResponse/{q}'}} for q in evidence if q]
    return {
        'resourceType': 'Provenance',
        'target': [{'reference': f'Location/{loc_id}/_history/{nv}' if nv else f'Location/{loc_id}'}],
        'recorded': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'activity': {'coding': [{'system': CHANGE_SYSTEM, 'code': 'relocate', 'display': 'Relocate'}],
                     'text': 'revert' if revert else 'relocate'},
        'reason': [{'text': reason}],
        'agent': [{'type': {'coding': [{'system': 'http://terminology.hl7.org/CodeSystem/provenance-participant-type',
                                        'code': 'assembler'}]},
                   'who': {'display': AGENT}}],
        'entity': entity,
    }


def _version_from(reply):
    for e in (reply or {}).get('entry', [])[:1]:
        resp = e.get('response') or {}
        etag = resp.get('etag') or ''
        if etag:
            return etag.replace('W/', '').strip('"')
        loc = resp.get('location') or ''
        if '/_history/' in loc:
            return loc.rsplit('/_history/', 1)[1].split('/')[0]
    return ''


def _message(reply):
    issues = (reply or {}).get('issue') or []
    return '; '.join(i.get('diagnostics') or i.get('code') or '' for i in issues) or 'no detail'


def _send(base, headers, loc, version, prov):
    bundle = {'resourceType': 'Bundle', 'type': 'transaction', 'entry': [
        {'fullUrl': f"{base.rstrip('/')}/Location/{loc['id']}", 'resource': loc,
         'request': {'method': 'PUT', 'url': f"Location/{loc['id']}", 'ifMatch': f'W/"{version}"'}},
        {'fullUrl': 'urn:uuid:' + str(uuid.uuid4()), 'resource': prov,
         'request': {'method': 'POST', 'url': 'Provenance'}},
    ]}
    status, reply = http_send('POST', base.rstrip('/'), bundle, headers)
    if status in (409, 412):
        return {'status': 'conflict', 'message': 'Changed in the ICR since the preview. Preview again.'}
    if status >= 300:
        return {'status': 'error', 'message': f'{status}: {_message(reply)}'}
    return {'status': 'pushed', 'version': _version_from(reply) or _next_version(version)}


def push_one(base, headers, change, res):
    """Write one planned change. ``res`` is the Location as read at preview."""
    loc = tagged(apply_position(res, change['lat'], change['lon']))
    prov = provenance(change['id'], change['version'], change.get('reason') or 'geocoded',
                      change.get('evidence') or [])
    return _send(base, headers, loc, change['version'], prov)


def revert_one(base, headers, entry):
    """Put back the position a push replaced, if nobody changed the Location since."""
    res = location(base, headers, entry['id'])
    current = (res.get('meta') or {}).get('versionId', '')
    if current != entry['version']:
        return {'status': 'conflict',
                'message': f"Changed in the ICR since the push (now version {current}). Not reverted."}
    loc = restore_position(res, entry['before'])
    prov = provenance(entry['id'], current, 'Revert of a Community Geocoder push', revert=True)
    return _send(base, headers, loc, current, prov)
