import logging

from pathlib import Path

import aiohttp_jinja2
import jinja2
import pytest

from app.utility.base_world import BaseWorld

WRONG_BODIES = {
    'no JSON': b'not-valid-json',
    'nothing': b'',
    'half of a JSON text': b'{"guid": "p1"',
    'not UTF-8': b'\xff\xfe\x00',
    'line break in a text': b'{"guid": "a\nb"}',
    'list': b'[1]',
    'number': b'1',
    'text': b'"guid"',
    'null': b'null',
    'pid is no number': b'{"guid": "p1", "pid": "one\\r\\ntwo"}',
    'pid is a list': b'{"guid": "p1", "pid": [1]}',
    'guid is an object': b'{"guid": {"a": 1}}',
}


@pytest.fixture
async def plugin(new_emu, aiohttp_client):
    """The running plugin: a client, and the method and path of every route that the plugin has added."""
    app = await new_emu().start()
    aiohttp_jinja2.setup(app, loader=jinja2.FileSystemLoader(Path(__file__).resolve().parents[1] / 'templates'))
    routes = sorted({(route.method, route.resource.canonical) for route in app.router.routes()
                     if route.resource and route.resource.canonical.startswith('/plugin')})
    return await aiohttp_client(app), [route for route in routes if route[0] != 'HEAD']


async def answers(client, method, path):
    result, login = {}, dict(KEY=BaseWorld.strip_yml('conf/default.yml')[0]['api_key_red'])
    for name, body in WRONG_BODIES.items():
        response = await client.request(method, path, data=body, headers=login, allow_redirects=False)
        result[name] = (response.status, response.reason, await response.text())
    return result


class TestForwardedBeacon:
    PATH = '/plugins/emu/beacons'

    async def test_wrong_beacon_gets_400_with_a_fixed_text(self, plugin, caplog):
        client, _ = plugin
        caplog.set_level(logging.WARNING)
        found = await answers(client, 'POST', self.PATH)
        assert {name: answer[0] for name, answer in found.items()} == dict.fromkeys(WRONG_BODIES, 400)
        assert len(set(found.values())) == 1, 'The answer depends on what went wrong inside: %s' % found
        assert len([record for record in caplog.records if record.name == 'emu_svc']) >= len(WRONG_BODIES), 'The log does not name every cause'

    async def test_good_beacon_is_taken(self, plugin):
        client, _ = plugin
        response = await client.post(self.PATH, json=dict(guid='p1', platform='windows', hostName='h', user='u', pid=1, ppid=2))
        assert (response.status, await response.text()) == (200, 'Successfully processed forwarded beacon with session ID p1')


class TestEveryRoute:

    async def test_wrong_request_is_never_an_error_of_the_server(self, plugin):
        """Type: a request that is wrong is refused as such, and the answer does not repeat an error from inside."""
        client, routes = plugin
        assert len(routes) >= 2, 'Fewer routes than the plugin has: %s' % routes
        bad = {}
        for method, path in routes:
            found = await answers(client, method, path)
            assert not {answer[0] for answer in found.values()} & {302, 401, 403}, 'The login keeps this test out of ' + path
            failed = sorted(name for name, answer in found.items() if answer[0] >= 500)
            if failed or len(set(found.values())) > 1:
                bad['%s %s' % (method, path)] = failed or found
        assert not bad
