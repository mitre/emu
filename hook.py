import os

from app.utility.base_world import BaseWorld
from plugins.emu.app.emu_svc import EmuService

name = 'Emu'
description = 'The collection of abilities from the CTID Adversary Emulation Plans'
address = None
access = BaseWorld.Access.RED
data_dir = os.path.join('plugins', name.lower(), 'data')


async def enable(services):
    """Read the settings of the plugin, get the emulation library, unpack its files and import its abilities.

    :param services: services of Caldera by name, not used here
    """
    BaseWorld.apply_config('emu', BaseWorld.strip_yml('plugins/emu/conf/default.yml')[0])
    plugin_svc = EmuService()
    await plugin_svc.clone_repo()
    await plugin_svc.decrypt_payloads()
    await plugin_svc.populate_data_directory()
