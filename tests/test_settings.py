"""The settings of the plugin on the server of Caldera."""
from pathlib import Path

import pytest
import yaml

from app.service.app_svc import AppService
from plugins.emu.app import emu_svc
from plugins.emu.tests.core import PLUGIN, Core, copy_plugin

pytestmark = pytest.mark.skipif(not hasattr(AppService, 'run_plugin_hook'), reason='needs a Caldera that has AppService.run_plugin_hook, by which core.py starts the plugin')


async def test_every_setting_is_the_one_in_the_file_of_the_plugin(aiohttp_client, monkeypatch, tmp_path):
    """Type: the plugin reads its settings from another file than its own. Each setting gets a value here that no other file has,
    and the plugin, the settings that the server keeps for it and the answer of the API have these values and nothing else."""
    file = copy_plugin(tmp_path) / 'conf' / 'default.yml'
    settings = {name: 'value of ' + name for name in yaml.safe_load(file.read_text(encoding='utf-8'))}
    assert len(settings) >= 2
    file.write_text(yaml.safe_dump(settings), encoding='utf-8')
    monkeypatch.setattr(emu_svc, 'check_call', lambda command, **_: Path(command[-1]).mkdir(exist_ok=True))  # the library that it fetches is empty

    core = await Core().start(aiohttp_client, monkeypatch, tmp_path)

    assert await core.ask('GET', f'/api/v2/config/{PLUGIN.name}') == (200, settings)
    assert {name: getattr(core.services['emu_svc'], name) for name in settings} == settings
