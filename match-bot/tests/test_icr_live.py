"""Live checks against the public example registry (run with -m network)."""
import pytest

from match_bot import icr_fhir, icr_sdi

pytestmark = pytest.mark.network

SDI = 'https://sdi.healthcampaigns.org/catalog.json'
FHIR = 'https://hapi.healthcampaigns.org/fhir'


def test_sdi_catalog_and_scoped_read():
    cat = icr_sdi.read_catalog(SDI)
    nga = next(c for c in icr_sdi.countries(cat) if c['code'] == 'NGA')
    assert 'settlement' in nga['types'] and nga['admin_units'] > 0
    con = icr_sdi.duck()
    units = icr_sdi.admin_units(con, nga['admin_href'])
    takai = next(u for u in units if u['name'] == 'Takai' and u['admin_level'] == 2)
    rows = icr_sdi.read_sites(con, icr_sdi.site_hrefs(nga['types']['settlement']), 'active', [takai['id']])
    assert rows and all(r['admin2_name'] == 'Takai' for r in rows)
    # facilities without coordinates are published in a geom_type=null file and must be read
    fac = nga['types']['facility']
    assert 'null' in [p['geom_type'] for p in fac['parts']]
    assert icr_sdi.type_summary(con, icr_sdi.site_hrefs(fac))['missing'] > 0


def test_fhir_forms():
    cap = icr_fhir.capability(FHIR)
    assert cap['fhir_version'].startswith('4')
    forms = {f['id']: f for f in icr_fhir.questionnaires(FHIR)}
    assert forms['espen-mda-location-registration']['suggest'] == {
        'name': 'l_location', 'lat': 'l_gps_lat', 'lon': 'l_gps_lng'}


LOCAL = 'http://localhost:3447/fhir'    # icr/tools/hapi docker-compose; never the shared server


def test_push_and_revert_on_local_hapi():
    import urllib.error
    from match_bot import icr_write
    try:
        icr_write.write_capability(LOCAL)
    except (OSError, urllib.error.URLError, icr_sdi.IcrError) as e:
        pytest.skip(f'no local HAPI at {LOCAL}: {e}')
    lid = 'match-bot-live-test'
    status, _ = icr_sdi.http_send('PUT', f'{LOCAL}/Location/{lid}', {
        'resourceType': 'Location', 'id': lid, 'name': 'match-bot live test', 'status': 'active'})
    assert status in (200, 201)
    live = icr_write.fetch_live(LOCAL, {}, [lid])
    row = {'id': lid, 'name': lid, 'source': 'pin', 'reason': 'live test', 'evidence': [],
           'lat': '11.5', 'lon': '9.1', 'pulled_lat': '', 'pulled_lon': ''}
    bounds = type('Inside', (), {'check': lambda self, r, lat, lon: None})()
    [change] = icr_write.plan_changes([row], live, bounds)
    assert change['blocked'] == '' and change['kind'] == 'fill'
    out = icr_write.push_one(LOCAL, {}, change, live[lid])
    assert out['status'] == 'pushed'
    now = icr_write.location(LOCAL, {}, lid)
    assert icr_write.position(now) == (11.5, 9.1) and now['meta']['versionId'] == out['version']
    prov = icr_sdi.http_json(f'{LOCAL}/Provenance?target=Location/{lid}')
    assert prov.get('total', len(prov.get('entry', []))) >= 1
    back = icr_write.revert_one(LOCAL, {}, {'id': lid, 'version': out['version'], 'before': icr_write.snapshot(live[lid])})
    assert back['status'] == 'pushed' and 'position' not in icr_write.location(LOCAL, {}, lid)
