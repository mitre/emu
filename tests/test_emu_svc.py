import glob
import logging
import yaml
import shutil

import asyncio
import pytest

from pathlib import Path, PosixPath
from subprocess import CalledProcessError
from unittest.mock import patch, call

from app.objects.c_adversary import Adversary
from app.objects.c_planner import Planner, PlannerSchema
from app.utility.base_world import BaseWorld
from plugins.emu.app.emu_svc import EmuService


def async_mock_return(to_return):
    mock_future = asyncio.Future()
    mock_future.set_result(to_return)
    return mock_future


@pytest.fixture
def emu_svc():
    return EmuService()


@pytest.fixture
def planner_yaml():
    return [yaml.safe_load('''
---
id: testid
name: Test Planner
description: |
  Test planner
module: plugins.emu.app.test_planner_module
params:
  param_name:
    key1:
      - value1
    key2:
      - value2
ignore_enforcement_modules: []
allow_repeatable_abilities: False
''')]


GROUP_FILTERED_PLANNER = 'plugins.emu.app.group_filtered_planner'
LIBRARY_PLANNER = '''---
# A planner as the emulation library ships it: no supports_steps field.
id: steps-planner
name: Steps planner
description: Test planner
module: %s
params:
  filtered_groups_by_ability:
    a:
      - red
ignore_enforcement_modules: []
allow_repeatable_abilities: False
'''
ANOTHER_PLANNER = 'plugins.emu.app.another_planner'
BLOCK_PLANNER = '''---
# The steps of this plan.
id: %s
module: %s  # The planner.
params:
  filtered_groups_by_ability:
    a:  # 1.A.1 First step
      - red
allow_repeatable_abilities: False  # The last field.
'''
FLOW_PLANNER = '''--- # On one line.
{id: %s, "module": %s, params: {a: [red]}, allow_repeatable_abilities: False}
'''

needs_steps = pytest.mark.skipif('supports_steps' not in PlannerSchema().fields,
                                 reason='This core has no profile steps with their own values.')


@pytest.fixture
def ingest(emu_svc, tmp_path):
    """Ingest a library planner on a core that knows the mark; return the text of the plugin's copy, which may exist already."""
    async def _ingest(library_text, copy_text=None):
        emu_svc.data_dir = str(tmp_path)
        library_file, copy = tmp_path / 'library.yml', tmp_path / 'planners' / 'steps-planner.yml'
        library_file.write_text(library_text, encoding='utf-8')
        if copy_text:
            copy.parent.mkdir(exist_ok=True)
            copy.write_text(copy_text, encoding='utf-8')
        with patch.object(EmuService, '_core_knows_steps_mark', return_value=True):
            assert await emu_svc._ingest_planner(str(library_file)) == (1, 1, 0)
        return copy.read_text(encoding='utf-8')
    return _ingest


@pytest.fixture
def not_planner_yaml():
    return [yaml.safe_load('''
---
name: I am a yaml file
value: But I am not a planner
description: something
''')]


@pytest.fixture
def sample_emu_plan():
    return yaml.safe_load('''
- emulation_plan_details:
    id: planid123
    adversary_name: Adversary APTXY
    adversary_description: Adversary description
    attack_version: 8
    format_version: 1.0

# two payloads, 1 input arg
- id: 1-2-3
  name: Ability 1
  description: Desc 1
  tactic: tactic1
  technique:
    attack_id: technique1
    name: technique 1
  cti_source: source1
  procedure_group: procedure1
  procedure_step: step1
  platforms:
    linux:
      sh:
        command: test command
        payloads:
          - payload1A
          - payload1B

  input_arguments:
    arg1:
      description: argdesc1
      type: string
      default: default1

# 1 payload, 2 input arguments, 2 executors
- id: 2-3-4
  name: Ability 2
  description: Desc 2
  tactic: tactic2
  technique:
    attack_id: technique2
    name: technique 2
  cti_source: source2
  procedure_group: procedure2
  procedure_step: step2
  platforms:
    linux:
      sh:
        command: test command
        payloads:
          - payload2A
    windows:
      cmd:
        command: test command

  input_arguments:
    arg1:
      description: argdesc1
      type: string
      default: default1
    arg2:
      description: argdesc2
      type: string
      default: default2

# 0 payloads, 0 input arguments, 2 uploads, cleanup
- id: 3-4-5
  name: Ability 3
  description: Desc 3
  tactic: tactic3
  technique:
    attack_id: technique3
    name: technique 3
  cti_source: source3
  procedure_group: procedure3
  procedure_step: step3
  platforms:
    linux:
      sh:
        command: test command
        uploads:
          - upload1A
          - upload1B
        cleanup: cleanup command
''')


class TestEmuSvc:
    LIBRARY_GLOB_PATH = 'plugins/emu/data/adversary-emulation-plans/*'
    PLANNER_GLOB_PATH = 'plugins/emu/data/adversary-emulation-plans/*/Emulation_Plan/yaml/planners/*.yml'
    PLANNER_PATH = 'plugins/emu/data/adversary-emulation-plans/library1/Emulation_Plan/yaml/planners/test_planner.yml'
    DEST_PLANNER_PATH = 'plugins/emu/data/planners/testid.yml'

    def test_general_svc_creation(self, emu_svc):
        assert emu_svc.emu_dir == 'plugins/emu'
        assert emu_svc.repo_dir == 'plugins/emu/data/adversary-emulation-plans'
        assert emu_svc.data_dir == 'plugins/emu/data'
        assert emu_svc.payloads_dir == 'plugins/emu/payloads'

    async def test_ingest_planner(self, emu_svc, planner_yaml):

        with patch.object(BaseWorld, 'strip_yml', return_value=planner_yaml) as new_strip_yml:
            with patch.object(shutil, 'copyfile', return_value=None) as new_copyfile:
                await emu_svc._ingest_planner(TestEmuSvc.PLANNER_PATH)
        new_strip_yml.assert_any_call(TestEmuSvc.PLANNER_PATH)
        new_copyfile.assert_called_once_with(TestEmuSvc.PLANNER_PATH, TestEmuSvc.DEST_PLANNER_PATH)

    @needs_steps
    @pytest.mark.parametrize('already_copied', [False, True], ids=['new copy', 'copy from an earlier start'])
    async def test_group_filtered_planner_can_start_a_profile_with_steps(self, emu_svc, tmp_path, already_copied):
        source = tmp_path / 'library' / 'steps_planner.yml'
        source.parent.mkdir()
        source.write_text(LIBRARY_PLANNER % GROUP_FILTERED_PLANNER, encoding='utf-8')
        target = tmp_path / 'planners' / 'steps-planner.yml'
        if already_copied:
            target.parent.mkdir()
            shutil.copyfile(source, target)
        emu_svc.data_dir = str(tmp_path)

        assert await emu_svc._ingest_planner(str(source)) == (1, 1, 0)
        planner = Planner.load(BaseWorld.strip_yml(str(target))[0])
        adversary = Adversary(name='steps', atomic_ordering=['a', dict(ability_id='a', metadata=dict(step_id='s2'))])
        assert planner.supports_steps is True
        assert adversary.start_error(planner) is None
        assert planner.params == dict(filtered_groups_by_ability={'a': ['red']})

    @pytest.mark.parametrize('module, core_knows_mark', [
        (ANOTHER_PLANNER, True),
        (GROUP_FILTERED_PLANNER, False),
    ], ids=['another planner', 'core without the mark'])
    async def test_planner_is_copied_unchanged(self, emu_svc, tmp_path, module, core_knows_mark):
        source = tmp_path / 'library' / 'steps_planner.yml'
        source.parent.mkdir()
        source.write_text(LIBRARY_PLANNER % module, encoding='utf-8')
        emu_svc.data_dir = str(tmp_path)
        with patch.object(EmuService, '_core_knows_steps_mark', return_value=core_knows_mark, create=True):
            assert await emu_svc._ingest_planner(str(source)) == (1, 1, 0)
        assert (tmp_path / 'planners' / 'steps-planner.yml').read_bytes() == source.read_bytes()

    @pytest.mark.parametrize('library_module, copy_module, marked', [
        (GROUP_FILTERED_PLANNER, ANOTHER_PLANNER, False),
        (ANOTHER_PLANNER, GROUP_FILTERED_PLANNER, True),
    ], ids=['copy edited to another planner', 'copy edited to the group filtered planner'])
    async def test_copy_is_marked_by_its_own_module(self, ingest, library_module, copy_module, marked):
        copy_text = LIBRARY_PLANNER % copy_module
        result = await ingest(LIBRARY_PLANNER % library_module, copy_text)
        assert ('supports_steps' in yaml.safe_load(result)) is marked
        assert marked or result == copy_text

    @pytest.mark.parametrize('template', [BLOCK_PLANNER, FLOW_PLANNER, BLOCK_PLANNER.rstrip('\n') + '\n...\n'],
                             ids=['block', 'flow', 'end marker'])
    @pytest.mark.parametrize('modules', [
        (GROUP_FILTERED_PLANNER,),
        (GROUP_FILTERED_PLANNER, ANOTHER_PLANNER),
        (ANOTHER_PLANNER, GROUP_FILTERED_PLANNER),
        (GROUP_FILTERED_PLANNER, ANOTHER_PLANNER, GROUP_FILTERED_PLANNER),
    ], ids=['one planner', 'mark the first', 'mark the last', 'mark two of three'])
    async def test_mark_keeps_every_planner_and_comment(self, ingest, template, modules):
        ids = ['steps-planner', 'second', 'third']
        library_text = ''.join(template % planner for planner in zip(ids, modules))
        result = await ingest(library_text)
        wanted = list(yaml.safe_load_all(library_text))
        for planner in wanted:
            if planner['module'] == GROUP_FILTERED_PLANNER:
                planner['supports_steps'] = True
        assert list(yaml.safe_load_all(result)) == wanted
        assert result.replace('supports_steps: true\n', '').replace('supports_steps: true, ', '') == library_text
        assert await ingest(library_text, result) == result

    async def test_ingest_bad_planner(self, emu_svc, not_planner_yaml):
        with patch.object(BaseWorld, 'strip_yml', return_value=not_planner_yaml) as new_strip_yml:
            with patch.object(shutil, 'copyfile', return_value=None) as new_copyfile:
                await emu_svc._ingest_planner(TestEmuSvc.PLANNER_PATH)
        new_strip_yml.assert_called_once_with(TestEmuSvc.PLANNER_PATH)
        new_copyfile.assert_not_called()

    async def test_load_planners(self, emu_svc, planner_yaml):
        with patch.object(BaseWorld, 'strip_yml', return_value=planner_yaml) as new_strip_yml:
            with patch.object(shutil, 'copyfile', return_value=None) as new_copyfile:
                with patch.object(glob, 'iglob', return_value=[TestEmuSvc.PLANNER_PATH]) as new_iglob:
                    await emu_svc._load_planners(TestEmuSvc.LIBRARY_GLOB_PATH)
        new_iglob.assert_called_once_with(TestEmuSvc.PLANNER_GLOB_PATH)
        new_strip_yml.assert_any_call(TestEmuSvc.PLANNER_PATH)
        new_copyfile.assert_called_once_with(TestEmuSvc.PLANNER_PATH, TestEmuSvc.DEST_PLANNER_PATH)

    async def test_load_bad_planners(self, emu_svc, not_planner_yaml):
        with patch.object(BaseWorld, 'strip_yml', return_value=not_planner_yaml) as new_strip_yml:
            with patch.object(shutil, 'copyfile', return_value=None) as new_copyfile:
                with patch.object(glob, 'iglob', return_value=[TestEmuSvc.PLANNER_PATH]) as new_iglob:
                    await emu_svc._load_planners(TestEmuSvc.LIBRARY_GLOB_PATH)
        new_iglob.assert_called_once_with(TestEmuSvc.PLANNER_GLOB_PATH)
        new_strip_yml.assert_called_once_with(TestEmuSvc.PLANNER_PATH)
        new_copyfile.assert_not_called()

    async def test_ingest_abilities(self, emu_svc, sample_emu_plan):
        with patch.object(EmuService, '_write_ability', return_value=async_mock_return(None)) as write_ability:
            abilities, facts, at_total, at_ingested, errors = await emu_svc._ingest_abilities(sample_emu_plan)
        assert write_ability.call_count == 3
        assert abilities == ['1-2-3', '2-3-4', '3-4-5']
        assert facts == [
            dict(trait='arg1', value='default1'),
            dict(trait='arg1', value='default1'),
            dict(trait='arg2', value='default2'),
        ]
        assert at_total == 3
        assert at_ingested == 3
        assert errors == 0
        assert {'payload1A', 'payload1B', 'payload2A'} == emu_svc.required_payloads
        write_ability.assert_has_calls([
            call(dict(
                id='1-2-3', name='Ability 1', description='Desc 1', tactic='tactic1',
                technique=dict(name='technique 1', attack_id='technique1'), repeatable=False, requirements=[],
                platforms=dict(linux=dict(sh=dict(command='test command', payloads=['payload1A', 'payload1B']))),
            )),
            call(dict(
                id='2-3-4', name='Ability 2', description='Desc 2', tactic='tactic2',
                technique=dict(name='technique 2', attack_id='technique2'), repeatable=False, requirements=[],
                platforms=dict(
                    linux=dict(sh=dict(command='test command', payloads=['payload2A'])),
                    windows=dict(cmd=dict(command='test command')),
                ),
            )),
            call(dict(
                id='3-4-5', name='Ability 3', description='Desc 3', tactic='tactic3',
                technique=dict(name='technique 3', attack_id='technique3'), repeatable=False, requirements=[],
                platforms=dict(linux=dict(sh=dict(command='test command', uploads=['upload1A', 'upload1B'],
                                                  cleanup='cleanup command'))),
            )),
        ])

    def test_store_required_payloads(self, emu_svc):
        def _rglob(_, target):
            return [PosixPath('/path/to/' + target), PosixPath('/path2/to/' + target)]

        emu_svc.required_payloads = {'payload1', 'payload2', 'payload3'}
        with patch.object(Path, 'rglob', new=_rglob):
            with patch.object(shutil, 'copyfile', return_value=None) as new_copyfile:
                emu_svc._store_required_payloads()
        assert new_copyfile.call_count == 3
        new_copyfile.assert_has_calls([
            call(PosixPath('/path/to/payload1'), 'plugins/emu/payloads/payload1'),
            call(PosixPath('/path/to/payload2'), 'plugins/emu/payloads/payload2'),
            call(PosixPath('/path/to/payload3'), 'plugins/emu/payloads/payload3'),
        ], any_order=True)

    def test_register_required_payloads(self, emu_svc):
        payloads = ['payload1', 'payload2', 'payload3', 'sandcat.go-darwin', 'sandcat.go-linux', 'sandcat.go-windows']
        want = {'payload1', 'payload2', 'payload3'}
        emu_svc._register_required_payloads(payloads)
        assert emu_svc.required_payloads == want

    async def test_decrypt_payloads_finds_the_script_in_either_folder_case(self, emu_svc, tmp_path):
        # Wizard Spider keeps crypt_executables.py in Resources/Utilities, the other plans in
        # Resources/utilities. On a case-sensitive file system both must be found and run.
        script = (
            'import pathlib, sys\n'
            'resources = pathlib.Path(sys.argv[sys.argv.index("-i") + 1])\n'
            '(resources / "decrypted.txt").write_text("ran")\n'
        )
        for plan, folder in (('lower_plan', 'utilities'), ('wizard_spider', 'Utilities')):
            (tmp_path / plan / 'Resources' / folder).mkdir(parents=True)
            (tmp_path / plan / 'Resources' / folder / 'crypt_executables.py').write_text(script)
        emu_svc.repo_dir = str(tmp_path)

        await emu_svc.decrypt_payloads()

        assert (tmp_path / 'lower_plan' / 'Resources' / 'decrypted.txt').read_text() == 'ran'
        assert (tmp_path / 'wizard_spider' / 'Resources' / 'decrypted.txt').read_text() == 'ran'

    @pytest.mark.parametrize('ending', [
        'raise ValueError("the reason")',
        'sys.exit("the reason")',
        'print("the reason", file=sys.stderr); sys.exit(3)',
        'print("the reason"); sys.exit(3)',
        'sys.stderr.buffer.write(b"\\xff the reason"); sys.exit(3)',
    ])
    async def test_log_has_the_reason_when_a_decrypt_script_fails(self, emu_svc, tmp_path, caplog, ending):
        """Type: a script of the library ends with an error, and the log does not say why. The subjects are the ways in which a script can say it."""
        self._write_decrypt_script(tmp_path, ending)
        emu_svc.repo_dir = str(tmp_path)
        with pytest.raises(CalledProcessError) as error:
            await emu_svc.decrypt_payloads()
        errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
        assert len(errors) == 1 and 'the reason' in errors[0] and 'crypt_executables.py' in errors[0]
        assert 'the reason' in error.value.output

    async def test_script_that_works_can_write_anything(self, emu_svc, tmp_path, caplog):
        self._write_decrypt_script(tmp_path, 'sys.stdout.buffer.write(b"\\xff\\n"); sys.stderr.buffer.write(b"\\xfe a warning")')
        emu_svc.repo_dir = str(tmp_path)
        await emu_svc.decrypt_payloads()
        assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []

    @staticmethod
    def _write_decrypt_script(library, code):
        """Put a plan into the folder library whose decrypt script runs this code."""
        script = library / 'plan' / 'Resources' / 'utilities' / 'crypt_executables.py'
        script.parent.mkdir(parents=True)
        script.write_text('import sys\n' + code)
