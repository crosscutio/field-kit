"""Writing geocoded points back to ICR Locations: a fake FHIR server holds
versioned Locations and answers transactions the way HAPI does."""
import copy
import io
import json
import urllib.error
import urllib.parse

import pytest

from match_bot import icr_sdi, icr_write

shapely = pytest.importorskip('shapely')
from shapely.geometry import box, mapping  # noqa: E402

BASE = 'https://fhir.test/fhir'
CAPABILITY = {'resourceType': 'CapabilityStatement', 'rest': [{
    'interaction': [{'code': 'transaction'}],
    'resource': [{'type': 'Location', 'interaction': [{'code': 'read'}, {'code': 'update'}]},
                 {'type': 'Provenance', 'interaction': [{'code': 'create'}]}]}]}


def cell(system, level, value):
    return {'url': icr_write.SPATIAL_EXT, 'extension': [{'url': 'system', 'valueCode': system},
                                                       {'url': 'level', 'valueUnsignedInt': level},
                                                       {'url': 'cell', 'valueString': value}]}


def loc(i, lat=None, lon=None, version='3', ext=None):
    r = {'resourceType': 'Location', 'id': i, 'name': i, 'meta': {'versionId': version, 'tag': [{'code': 'x'}]},
         'partOf': {'reference': 'Location/tst-no-101'}}
    if lat is not None:
        r['position'] = {'latitude': lat, 'longitude': lon}
    if ext:
        r['extension'] = ext
    return r


class FakeFhir:
    def __init__(self, locations, capability=CAPABILITY):
        self.locs = {r['id']: copy.deepcopy(r) for r in locations}
        self.capability = capability
        self.tx = []
        self.provenance = []

    def _json(self, body, code=200):
        b = io.BytesIO(json.dumps(body).encode())
        b.status = code
        return b

    def __call__(self, req, timeout=None):
        u = urllib.parse.urlparse(req.full_url)
        path = u.path.rsplit('/fhir', 1)[-1].strip('/')
        q = urllib.parse.parse_qs(u.query)
        if req.get_method() == 'GET':
            if path == 'metadata':
                return self._json(self.capability)
            if path == 'Location':
                ids = q['_id'][0].split(',')
                return self._json({'resourceType': 'Bundle', 'type': 'searchset', 'link': [],
                                   'entry': [{'resource': self.locs[i]} for i in ids if i in self.locs]})
            if path.startswith('Location/'):
                return self._json(self.locs[path.split('/', 1)[1]])
            raise AssertionError('unexpected GET ' + req.full_url)
        assert req.get_method() == 'POST' and path == ''
        bundle = json.loads(req.data)
        self.tx.append(bundle)
        put, prov = bundle['entry']
        lid = put['resource']['id']
        want = put['request']['ifMatch'].replace('W/', '').strip('"')
        if self.locs[lid]['meta']['versionId'] != want:
            body = json.dumps({'resourceType': 'OperationOutcome',
                               'issue': [{'diagnostics': 'version conflict'}]}).encode()
            raise urllib.error.HTTPError(req.full_url, 412, 'Precondition Failed', {}, io.BytesIO(body))
        nv = str(int(want) + 1)
        stored = copy.deepcopy(put['resource'])
        stored['meta'] = dict(stored.get('meta') or {}, versionId=nv)
        self.locs[lid] = stored
        self.provenance.append(prov['resource'])
        return self._json({'resourceType': 'Bundle', 'type': 'transaction-response', 'entry': [
            {'response': {'status': '200 OK', 'etag': f'W/"{nv}"', 'location': f'Location/{lid}/_history/{nv}'}},
            {'response': {'status': '201 Created', 'location': 'Provenance/p1/_history/1'}}]})


@pytest.fixture
def fake(monkeypatch):
    def make(locations, **kw):
        f = FakeFhir(locations, **kw)
        monkeypatch.setattr(icr_sdi.urllib.request, 'urlopen', f)
        return f
    return make


def units():
    def fc(*features):
        return {'type': 'FeatureCollection', 'features': [
            {'type': 'Feature', 'properties': {'id': i, 'name': n, 'pcode': c}, 'geometry': mapping(g)}
            for i, n, c, g in features]}
    return icr_write.Boundaries({
        1: fc(('tst-no', 'Nord', 'NO', box(0, 0, 2, 2))),
        2: fc(('tst-no-101', 'Alpha', '101', box(0, 0, 1, 2)), ('tst-no-102', 'Beta', '102', box(1, 0, 2, 2)))})


def row(i, lat, lon, pulled=('', ''), a2='101', a1='NO', **kw):
    return {'id': i, 'name': i, 'source': 'manual', 'reason': 'Manual link', 'evidence': ['r1', 'r2'],
            'lat': lat, 'lon': lon, 'pulled_lat': pulled[0], 'pulled_lon': pulled[1],
            'admin1_code': a1, 'admin1_name': 'Nord', 'admin2_code': a2, 'admin2_name': '', **kw}


# ---- geometry ---------------------------------------------------------------

def test_quadkey_and_geohash():
    assert icr_write.quadkey(0.0, 0.0, 1) == '3'
    assert icr_write.quadkey(85.0, -180.0, 2) == '00'
    assert icr_write.quadkey(11.5, 9.1).startswith(icr_write.quadkey(11.5, 9.1, 10))
    assert len(icr_write.quadkey(11.5, 9.1)) == 18
    assert icr_write.geohash(57.64911, 10.40744, 11) == 'u4pruydqqvj'


def test_apply_position_refreshes_cells_and_adds_quadkey_18():
    old = loc('a', 1.0, 0.5, ext=[cell('quadkey', 12, '0' * 12), cell('geohash', 6, 'zzzzzz'),
                                  {'url': 'other', 'valueString': 'kept'}])
    new = icr_write.apply_position(old, 1.2, 0.7)
    assert new['position'] == {'latitude': 1.2, 'longitude': 0.7}
    got = {(e['extension'][0]['valueCode'], e['extension'][1]['valueUnsignedInt']): e['extension'][2]['valueString']
           for e in icr_write.cells(new)}
    assert got == {('quadkey', 12): icr_write.quadkey(1.2, 0.7, 12), ('geohash', 6): icr_write.geohash(1.2, 0.7, 6),
                   ('quadkey', 18): icr_write.quadkey(1.2, 0.7)}
    assert {'url': 'other', 'valueString': 'kept'} in new['extension']
    assert old['position'] == {'latitude': 1.0, 'longitude': 0.5}    # input untouched


def test_restore_position_puts_back_what_was_there():
    before = loc('a')    # no position, no cells
    after = icr_write.apply_position(before, 1.0, 0.5)
    back = icr_write.restore_position(after, icr_write.snapshot(before))
    assert 'position' not in back and 'extension' not in back


# ---- plan -------------------------------------------------------------------

def test_plan_fill_overwrite_and_every_block():
    live = {r['id']: r for r in [
        loc('fill'), loc('over', 1.0, 0.5), loc('moved', 1.1, 0.6), loc('same', 1.0, 0.5),
        loc('h3', ext=[cell('h3', 9, '89283082803ffff')]), loc('outside'), loc('nover', version='')]}
    rows = [row('fill', '1.0', '0.5'), row('over', '1.2', '0.6', pulled=('1.0', '0.5')),
            row('moved', '1.2', '0.6', pulled=('1.0', '0.5')), row('same', '1.0', '0.5', pulled=('1.0', '0.5')),
            row('h3', '1.0', '0.5'), row('outside', '1.0', '1.5'), row('nover', '1.0', '0.5'),
            row('gone', '1.0', '0.5'), row('bad', '191', '0.5'),
            row('fallback', '1.0', '1.5', a2='999'), row('nounit', '1.0', '0.5', a2='', a1='', admin1_name='')]
    live['fallback'], live['nounit'] = loc('fallback'), loc('nounit')
    plan = {c['id']: c for c in icr_write.plan_changes(rows, live, units())}
    assert plan['fill']['kind'] == 'fill' and plan['fill']['blocked'] == '' and plan['fill']['version'] == '3'
    assert plan['over']['kind'] == 'overwrite' and plan['over']['blocked'] == ''
    assert 24500 < plan['over']['moved_m'] < 25200    # 0.2° lat, 0.1° lon
    assert plan['moved']['blocked'] == 'Changed in the ICR since it was pulled'
    assert plan['same']['blocked'] == 'Already at this point'
    assert plan['h3']['blocked'].startswith('Has an H3 cell')
    assert plan['outside']['blocked'] == 'Outside Alpha'
    assert plan['nover']['blocked'].startswith('The server record has no version')
    assert plan['gone']['blocked'] == 'Not on this FHIR server'
    assert plan['bad']['blocked'] == 'Coordinates out of range'
    # an unknown admin2 code falls back to its admin1 unit, which does contain the point
    assert plan['fallback']['blocked'] == ''
    assert plan['nounit']['blocked'] == 'No admin boundary to check against'


# ---- write ------------------------------------------------------------------

def test_capability_refuses_a_read_only_server(fake):
    fake([], capability={'resourceType': 'CapabilityStatement', 'rest': [{'resource': [
        {'type': 'Location', 'interaction': [{'code': 'read'}]}]}]})
    with pytest.raises(icr_sdi.IcrError, match='update Locations, create Provenance, run transactions'):
        icr_write.write_capability(BASE)


def test_push_writes_location_and_provenance_in_one_transaction(fake):
    f = fake([loc('fill')])
    icr_write.write_capability(BASE, {'Authorization': 'Bearer t'})
    live = icr_write.fetch_live(BASE, {}, ['fill', 'missing'])
    assert set(live) == {'fill'}
    [change] = icr_write.plan_changes([row('fill', '1.0', '0.5')], live, units())
    out = icr_write.push_one(BASE, {}, change, live['fill'])
    assert out == {'status': 'pushed', 'version': '4'}
    [tx] = f.tx
    assert tx['type'] == 'transaction'
    assert tx['entry'][0]['request'] == {'method': 'PUT', 'url': 'Location/fill', 'ifMatch': 'W/"3"'}
    stored = f.locs['fill']
    assert stored['position'] == {'latitude': 1.0, 'longitude': 0.5}
    assert stored['partOf'] == {'reference': 'Location/tst-no-101'}            # never reparented
    assert {'code': 'x'} in stored['meta']['tag'] and any(t.get('code') == 'community-geocoder' for t in stored['meta']['tag'])
    assert icr_write.cells(stored)[0]['extension'][2]['valueString'] == icr_write.quadkey(1.0, 0.5)
    [prov] = f.provenance
    assert prov['target'] == [{'reference': 'Location/fill/_history/4'}]
    assert prov['activity']['coding'][0]['code'] == 'relocate'
    assert [e['what']['reference'] for e in prov['entity']] == [
        'Location/fill/_history/3', 'QuestionnaireResponse/r1', 'QuestionnaireResponse/r2']
    assert prov['agent'][0]['who']['display'] == icr_write.AGENT


def test_a_record_changed_after_preview_is_not_overwritten(fake):
    f = fake([loc('fill')])
    live = icr_write.fetch_live(BASE, {}, ['fill'])
    [change] = icr_write.plan_changes([row('fill', '1.0', '0.5')], live, units())
    f.locs['fill']['meta']['versionId'] = '7'      # someone edits it in the ICR
    out = icr_write.push_one(BASE, {}, change, live['fill'])
    assert out['status'] == 'conflict' and 'position' not in f.locs['fill']


def test_revert_puts_the_old_point_back_unless_changed_since(fake):
    f = fake([loc('over', 1.0, 0.5, ext=[cell('quadkey', 18, icr_write.quadkey(1.0, 0.5))])])
    live = icr_write.fetch_live(BASE, {}, ['over'])
    [change] = icr_write.plan_changes([row('over', '1.2', '0.6', pulled=('1.0', '0.5'))], live, units())
    out = icr_write.push_one(BASE, {}, change, live['over'])
    entry = {'id': 'over', 'version': out['version'], 'before': icr_write.snapshot(live['over'])}
    back = icr_write.revert_one(BASE, {}, entry)
    assert back == {'status': 'pushed', 'version': '5'}
    assert f.locs['over']['position'] == {'latitude': 1.0, 'longitude': 0.5}
    assert icr_write.cells(f.locs['over']) == icr_write.cells(live['over'])
    assert f.provenance[-1]['activity']['text'] == 'revert'
    # a second revert of the same push is refused: the Location has moved on
    again = icr_write.revert_one(BASE, {}, entry)
    assert again['status'] == 'conflict' and f.locs['over']['meta']['versionId'] == '5'


def test_sign_in_refusal_is_a_clear_error(monkeypatch):
    def deny(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 403, 'Forbidden', {}, io.BytesIO(b''))
    monkeypatch.setattr(icr_sdi.urllib.request, 'urlopen', deny)
    with pytest.raises(icr_sdi.IcrError, match='refused the write'):
        icr_sdi.http_send('POST', BASE, {}, {})


# ---- through the GUI API ------------------------------------------------------

def test_preview_push_and_revert_through_the_api(tmp_path, monkeypatch):
    import pandas as pd
    from match_bot.gui.app import create_app
    from tests.icr_fixtures import build_sdi
    catalog = build_sdi(tmp_path / 'sdi')
    cap = copy.deepcopy(CAPABILITY)
    cap['rest'][0]['resource'].append({'type': 'QuestionnaireResponse', 'searchParam': [
        {'name': n} for n in ('questionnaire', 'subject', 'based-on')]})
    f = FakeFhir([loc('settlement-1', 1.0, 0.5), loc('settlement-2'), loc('settlement-3', 1.2, 1.5)], capability=cap)
    real = icr_sdi.urllib.request.urlopen
    monkeypatch.setattr(icr_sdi.urllib.request, 'urlopen',
                        lambda req, timeout=None: f(req) if req.full_url.startswith(BASE) else real(req, timeout=timeout))
    app = create_app()
    app.config.update(TESTING=True, UPLOAD_BASE=tmp_path / 'uploads')
    c = app.test_client()

    def ok(r):
        d = r.get_json()
        assert r.status_code == 200 and d['ok'], d
        assert b's3cret' not in r.data
        return d

    ok(c.post('/api/icr/catalog', json={'url': catalog}))
    ok(c.post('/api/icr/import/boundaries', json={'country': 'TST'}))
    ok(c.post('/api/icr/import/sites', json={'country': 'TST', 'type': 'settlement', 'status': 'active', 'units': ['tst-no']}))
    ok(c.post('/api/icr/records', json={'keep': 'all'}))
    ref = pd.DataFrame([['p1', 'Kofar', 1.01, 0.52], ['p2', 'Gidan', 0.8, 0.4], ['p3', 'Rimi', 1.21, 1.49]],
                       columns=['pid', 'place', 'lat', 'lon'])
    ok(c.post('/api/upload', data={'role': 'ref', 'file': (io.BytesIO(ref.to_csv(index=False).encode()), 'places.csv')}))
    ok(c.post('/api/state', json={'ref_name_column': 'place', 'ref_lat_column': 'lat', 'ref_lon_column': 'lon'}))
    ok(c.post('/api/tag-places', json={}))
    ok(c.post('/api/lookups', json={}))
    ok(c.post('/api/run', json={'threshold': 85, 'restrict': True}))

    r = c.post('/api/icr/push/preview', json={})
    assert r.status_code == 400 and 'Connect to the ICR FHIR server' in r.get_json()['error']
    ok(c.post('/api/fhir/connect', json={'url': BASE, 'auth_mode': 'bearer', 'auth_secret': 's3cret'}))

    d = ok(c.post('/api/icr/push/preview', json={}))
    assert d['counts'] == {'fill': 1, 'overwrite': 2, 'blocked': 0, 'written': 0}
    gidan = next(x for x in d['rows'] if x['name'] == 'Gidan')
    assert gidan['kind'] == 'fill' and gidan['source'] == 'auto'
    d = ok(c.post('/api/icr/push', json={'ids': ['settlement-2']}))
    assert d['written'] == 1 and d['results']['settlement-2']['version'] == '4'
    assert d['counts'] == {'fill': 0, 'overwrite': 2, 'blocked': 0, 'written': 1}
    assert f.locs['settlement-2']['position'] == {'latitude': 0.8, 'longitude': 0.4}
    assert 'position' in f.locs['settlement-1'] and f.locs['settlement-1']['meta']['versionId'] == '3'   # unticked
    assert f.tx[0]['entry'][0]['request']['ifMatch'] == 'W/"3"'
    assert next(x for x in ok(c.get('/api/review'))['rows'] if x['name'] == 'Gidan')['pushed'] == 'v4'
    # a second push of the same row is refused until it is previewed again
    assert c.post('/api/icr/push', json={'ids': ['settlement-2']}).status_code == 400
    d = ok(c.post('/api/icr/push/preview', json={}))
    assert next(x for x in d['rows'] if x['name'] == 'Gidan')['blocked'] == 'Already at this point'

    ok(c.post('/api/icr/revert', json={'id': 'settlement-2'}))
    assert 'position' not in f.locs['settlement-2'] and f.locs['settlement-2']['meta']['versionId'] == '5'
    assert next(x for x in ok(c.get('/api/review'))['rows'] if x['name'] == 'Gidan')['pushed'] == 'reverted'
    assert c.post('/api/icr/revert', json={'id': 'settlement-2'}).status_code == 400
