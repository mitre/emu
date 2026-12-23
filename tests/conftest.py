import shutil

from itertools import count
from pathlib import Path
from subprocess import CalledProcessError

import pytest
from aiohttp import web

from app.service.app_svc import AppService
from app.service.auth_svc import AuthService
from app.service.contact_svc import ContactService
from app.service.data_svc import DataService
from app.utility.base_service import BaseService
from app.utility.base_world import BaseWorld
from plugins.emu import hook
from plugins.emu.app import emu_svc


class Events:
    async def fire_event(self, **_):
        """Nobody listens."""


class Emu:
    """The plugin with folders of its own. A start that fetches the library gets a copy of the folder `online`, which is empty
    unless a test fills it. With `online = None` the library cannot be fetched."""

    def __init__(self, folder, monkeypatch):
        self.folder = Path(folder)
        self.data, self.payloads = self.folder / 'data', self.folder / 'payloads'
        self.library = self.data / 'adversary-emulation-plans'
        self.library.mkdir(parents=True)
        self.payloads.mkdir()
        self.online, self.fetched = self.folder.with_name(self.folder.name + '-online'), 0
        self.online.mkdir()
        self._monkeypatch = monkeypatch

    async def start(self):
        """Do what core does with the plugin when the server starts. Return the web application."""
        self._monkeypatch.setattr(BaseService, '_services', dict(event_svc=Events()))
        app_svc = AppService(web.Application())
        for service in (DataService, ContactService):
            service()
        auth_svc = AuthService()
        await auth_svc.apply(app_svc.application, BaseWorld.get_config('users'))
        await auth_svc.set_login_handlers(app_svc.get_services())
        with self._monkeypatch.context() as patch:
            patch.setattr(hook, 'EmuService', self._service)
            patch.setattr(emu_svc, 'check_call', self._fetch)
            await hook.enable(app_svc.get_services())
        return app_svc.application

    def _fetch(self, command, **_):
        """Do what git does, without the network: fill the folder at the end of the command, which must be new or empty."""
        assert command[:2] == ['git', 'clone'], 'The plugin starts another program: %s' % command
        folder = Path(command[-1])
        if not self.online or folder.exists() and any(folder.iterdir()):
            raise CalledProcessError(128, command)
        self.fetched += 1
        shutil.copytree(self.online, folder, copy_function=lambda *files: shutil.copy2(*files), dirs_exist_ok=True)

    def _service(self, plugin_service=hook.EmuService):
        service = plugin_service()
        service.data_dir, service.repo_dir, service.payloads_dir = str(self.data), str(self.library), str(self.payloads)
        return service

    def made(self):
        """Every file that the plugin has made ready for core, with its content."""
        return {str(path.relative_to(self.folder)): path.read_bytes() for path in sorted(self.folder.rglob('*'))
                if path.is_file() and self.library not in path.parents}


@pytest.fixture
def new_emu(tmp_path, monkeypatch):
    """Return a function that makes another plugin with empty folders."""
    monkeypatch.setattr(BaseWorld, '_app_configuration', dict(BaseWorld._app_configuration))
    BaseWorld.apply_config('main', BaseWorld.strip_yml('conf/default.yml')[0], apply_hash=True)
    BaseWorld.apply_config('agents', BaseWorld.strip_yml('conf/agents.yml')[0])
    number = count()
    return lambda: Emu(tmp_path / ('emu-%d' % next(number)), monkeypatch)
