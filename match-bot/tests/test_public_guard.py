"""A hosted match-bot (MATCH_BOT_PUBLIC=1) must not fetch from the server's own
network, and admin-level names must never steer where files are written."""
import io
import socket

import pytest

from match_bot import icr_sdi
from match_bot.core.config import check_label
from match_bot.gui.app import create_app

ADDRESSES = {'localhost': '127.0.0.1', 'hapi': '172.18.0.3', 'metadata.google.internal': '169.254.169.254',
             'registry.example.org': '93.184.216.34', 'sneaky.example.org': '10.0.0.7'}


@pytest.fixture
def public(monkeypatch):
    monkeypatch.setenv(icr_sdi.PUBLIC_ENV, '1')

    def resolve(host, port, *a, **kw):
        ip = ADDRESSES.get(host, host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, port))]
    monkeypatch.setattr(icr_sdi.socket, 'getaddrinfo', resolve)


@pytest.mark.parametrize('url', [
    'file:///etc/passwd', 'ftp://registry.example.org/x', 'http://127.0.0.1:5000/',
    'http://localhost/', 'http://169.254.169.254/computeMetadata/v1/', 'http://metadata.google.internal/',
    'http://hapi:3447/fhir', 'http://10.0.0.5/', 'http://192.168.1.1/', 'http://[::1]/',
    'http://[::ffff:127.0.0.1]/', 'https://sneaky.example.org/catalog.json'])
def test_internal_addresses_are_refused(public, url):
    with pytest.raises(icr_sdi.IcrError):
        icr_sdi.check_url(url)


def test_public_addresses_pass(public):
    icr_sdi.check_url('https://registry.example.org/catalog.json')
    icr_sdi.check_url('http://8.8.8.8/')


def test_nothing_is_checked_on_a_desktop(monkeypatch):
    monkeypatch.delenv(icr_sdi.PUBLIC_ENV, raising=False)
    icr_sdi.check_url('file:///tmp/catalog.json')
    icr_sdi.check_url('http://localhost:3447/fhir')


def test_a_redirect_into_the_network_is_refused(public):
    handler = icr_sdi._GuardedRedirects()
    req = icr_sdi.urllib.request.Request('https://registry.example.org/catalog.json')
    with pytest.raises(icr_sdi.IcrError):
        handler.redirect_request(req, None, 302, 'Found', {}, 'http://169.254.169.254/')


def test_reads_writes_and_parquet_paths_are_checked_before_any_request(public, monkeypatch):
    def no_network(*a, **kw):
        raise AssertionError('a refused address must not be requested')
    monkeypatch.setattr(icr_sdi.urllib.request, 'urlopen', no_network)
    monkeypatch.setattr(icr_sdi.urllib.request, 'build_opener', no_network)
    with pytest.raises(icr_sdi.IcrError):
        icr_sdi.http_json('http://hapi:3447/fhir/metadata')
    with pytest.raises(icr_sdi.IcrError):
        icr_sdi.http_send('POST', 'http://hapi:3447/fhir', {})
    with pytest.raises(icr_sdi.IcrError):          # what DuckDB would read
        icr_sdi._src(['https://registry.example.org/a.parquet', 'file:///srv/data/b.parquet'])


def test_metadata_headers_cannot_be_set_for_sign_in():
    for h in ('Metadata-Flavor: Google', 'metadata: true', 'Host: hapi'):
        with pytest.raises(icr_sdi.IcrError):
            icr_sdi.auth_headers('header', h)
    assert icr_sdi.auth_headers('header', 'X-Api-Key: k') == {'X-Api-Key': 'k'}


@pytest.mark.parametrize('label', ['../x', '/tmp/x', 'a/b', '..', 'x\\y', 'a.b', ' lead', 'x' * 41])
def test_unsafe_labels_are_refused(label):
    with pytest.raises(ValueError):
        check_label(label)


@pytest.mark.parametrize('label', ['region', 'Local Government Area', 'Département', 'admin_2', 'LGA-ward'])
def test_ordinary_labels_are_accepted(label):
    assert check_label(label) == label


@pytest.fixture
def client(tmp_path):
    app = create_app()
    app.config.update(TESTING=True, UPLOAD_BASE=tmp_path / 'uploads')
    return app.test_client()


def test_the_api_refuses_unsafe_labels_and_unknown_boundary_levels(client, tmp_path):
    r = client.post('/api/state', json={'target_hierarchy': [{'column': 'a', 'label': '../../../tmp/x'}]})
    assert r.status_code == 400 and 'not allowed' in r.get_json()['error']
    r = client.post('/api/state', json={'target_hierarchy': [{'column': 'a', 'label': 'region'}]})
    assert r.status_code == 200
    gj = b'{"type": "FeatureCollection", "features": []}'
    r = client.post('/api/upload', data={'role': 'boundaries', 'label': '../evil',
                                         'file': (io.BytesIO(gj), 'b.geojson')})
    assert r.status_code == 400
    assert not list(tmp_path.rglob('*evil*'))
    r = client.post('/api/upload', data={'role': 'boundaries', 'label': 'region',
                                         'file': (io.BytesIO(gj), 'b.geojson')})
    assert r.status_code == 200


def test_the_api_refuses_an_internal_catalog_address(client, public):
    r = client.post('/api/icr/catalog', json={'url': 'http://169.254.169.254/computeMetadata/v1/'})
    assert r.status_code == 400 and 'internal' in r.get_json()['error']
