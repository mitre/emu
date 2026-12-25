import asyncio
import base64

import pytest

from importlib import import_module
from pathlib import Path

from app.objects.c_ability import Ability
from app.objects.c_adversary import Adversary
from app.objects.c_agent import Agent
from app.objects.c_obfuscator import Obfuscator
from app.objects.c_operation import Operation
from app.objects.c_planner import Planner, PlannerSchema
from app.objects.c_source import Source
from app.objects.secondclass.c_executor import Executor
from app.service.data_svc import DataService
from app.service.knowledge_svc import KnowledgeService
from app.service.planning_svc import PlanningService
from app.utility.base_service import BaseService
from app.utility.base_world import BaseWorld
from plugins.emu.app.emu_svc import EmuService

PLUGIN_DIR = Path(__file__).resolve().parents[1]
LIBRARY_PLANNER = '''---
id: planner-under-test
name: Planner under test
description: The emulation library ships its planners without a supports_steps field.
module: %s
params: {}
ignore_enforcement_modules: []
allow_repeatable_abilities: False
'''
COMMANDS = ['ls /one', 'whoami', 'ls /two']  # What the profile below has to run on every agent, in this order.

needs_steps = pytest.mark.skipif('supports_steps' not in PlannerSchema().fields,
                                 reason='This core has no profile steps with their own values.')


def planner_modules():
    """Every module under app/ that has a LogicalPlanner class, the name that core loads a planner by."""
    names = ['.'.join(('plugins', 'emu') + path.relative_to(PLUGIN_DIR).with_suffix('').parts)
             for path in sorted((PLUGIN_DIR / 'app').rglob('*.py')) if 'LogicalPlanner' in path.read_text(encoding='utf-8')]
    return [name for name in names if hasattr(import_module(name), 'LogicalPlanner')]


def step(ability_id, value, **metadata):
    facts = dict(linux=[dict(trait='dir.path', value=value)])
    return dict(ability_id=ability_id, metadata=dict(executor_facts=facts, **metadata))


class Events:
    async def fire_event(self, **_):
        await asyncio.sleep(0)  # Gives the time limit a chance to end a planner that never stops.


class QuickOperation(Operation):
    """An operation in which every command succeeds as soon as it is given to an agent."""

    async def apply(self, link):
        link_id = await super().apply(link)
        link.finish, link.status = self.get_current_timestamp(), link.states['SUCCESS']
        return link_id


@pytest.fixture
def services(monkeypatch):
    """The core services that a planner uses, apart from the ones that other tests see."""
    monkeypatch.setattr(BaseService, '_services', dict(event_svc=Events()))
    monkeypatch.setattr(BaseWorld, '_app_configuration', dict(BaseWorld._app_configuration))
    BaseWorld.apply_config('main', BaseWorld.strip_yml('conf/default.yml')[0])
    BaseWorld.apply_config('agents', BaseWorld.strip_yml('conf/agents.yml')[0])
    return dict(data_svc=DataService(), knowledge_svc=KnowledgeService(), planning_svc=PlanningService())


@pytest.fixture
def profile():
    """A profile that uses one ability twice, each time with another value."""
    return Adversary.load(dict(id='profile', name='Profile', description='',
                               atomic_ordering=[step('list', '/one', step_id='first'), 'who', step('list', '/two')]))


@pytest.fixture
def ingest(services, tmp_path):
    """Return the planner as core loads it after the plugin has copied its library file."""
    async def _ingest(module):
        library_file = tmp_path / 'library.yml'
        library_file.write_text(LIBRARY_PLANNER % module, encoding='utf-8')
        emu_svc = EmuService()
        emu_svc.data_dir = str(tmp_path)
        assert await emu_svc._ingest_planner(str(library_file)) == (1, 1, 0)
        return Planner.load(BaseWorld.strip_yml(str(tmp_path / 'planners' / 'planner-under-test.yml'))[0])
    return _ingest


@pytest.fixture
def run(services, profile):
    """Run the profile with a planner on two agents. Return the commands per agent, or the error that ended the run."""
    async def _run(planner):
        data_svc, planning_svc = services['data_svc'], services['planning_svc']
        await data_svc.store(Obfuscator(name='plain-text', description='', module='app.obfuscators.plain_text'))
        for ability_id, command in (('list', 'ls #{dir.path}'), ('who', 'whoami')):
            await data_svc.store(Ability(ability_id=ability_id, name=ability_id, tactic='discovery', buckets=['discovery'],
                                         executors=[Executor(name='sh', platform='linux', command=command)]))
        # Core gives no command to an agent that it does not know
        agents = [await data_svc.store(Agent(paw=paw, platform='linux', executors=['sh'])) for paw in ('paw1', 'paw2')]
        source = await data_svc.store(Source(name='No facts'))
        operation = QuickOperation(name='Operation', adversary=profile, agents=agents, source=source, planner=planner)
        try:
            logical_planner = import_module(planner.module).LogicalPlanner(
                operation, planning_svc, stopping_conditions=planner.stopping_conditions, **planner.params)
            await asyncio.wait_for(logical_planner.execute(), timeout=60)
        except Exception as e:
            return repr(e)
        return {agent.paw: [base64.b64decode(link.command).decode() for link in operation.chain if link.paw == agent.paw]
                for agent in agents}
    return _run


class TestPlannerSteps:

    def test_the_plugin_has_planners(self):
        assert planner_modules()

    @needs_steps
    @pytest.mark.parametrize('module', planner_modules())
    async def test_planner_is_marked_exactly_when_it_runs_every_step_once_and_in_order(self, ingest, run, profile, module):
        planner = await ingest(module)
        refusal, ran = profile.start_error(planner), await run(planner)
        every_step_ran = ran == dict(paw1=COMMANDS, paw2=COMMANDS)
        assert refusal or every_step_ran, 'Core starts %s, but this is what it ran: %s' % (module, ran)
        assert not (refusal and every_step_ran), '%s runs every step, but it is not marked: %s' % (module, refusal)
