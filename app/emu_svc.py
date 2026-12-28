from codecs import BOM_UTF8
from collections import defaultdict
import glob
import json
import os
import re
import uuid
import yaml
from aiohttp import web
from pathlib import Path
import shutil
from subprocess import DEVNULL, PIPE, STDOUT, check_call, Popen, CalledProcessError
import sys

from app.objects.c_planner import PlannerSchema
from app.utility.base_service import BaseService
from app.utility.base_world import BaseWorld


class EmuService(BaseService):
    """Turns the plans of the Adversary Emulation Library into abilities, adversaries, fact sources, planners and payloads in the data folder of the plugin.

    hook.py uses it when the plugin is turned on. It also takes beacons that another server forwards.
    """

    _dynamicically_compiled_payloads = {'sandcat.go-linux', 'sandcat.go-darwin', 'sandcat.go-windows'}
    _emu_config_path = os.path.join('plugins', 'emu', 'conf', 'default.yml')
    _plan_files = os.path.join('Emulation_Plan', 'yaml', '*.yaml')
    _first_bytes = {'.dll': b'MZ', '.exe': b'MZ', '.scr': b'MZ', '.zip': b'PK'}
    _script_types = ('.bat', '.cmd', '.js', '.ps1', '.py', '.sh', '.vbs')
    _page_starts = (b'<!doctype html', b'<!--', b'<html', b'<head', b'<?xml', b'{"', b'404: not found', b'not found')
    # The decrypt scripts of the library import pyminizip. This folder has it for them, so the package is not needed.
    _library_modules = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'library_modules')
    _steps_planner_module = 'plugins.emu.app.group_filtered_planner'  # The emu planner that runs adversary steps.

    def __init__(self):
        """Register the service as emu_svc, read the settings of the plugin, and add the address /plugins/emu/beacons to the web server. Nothing is fetched yet."""
        self.log = self.add_service('emu_svc', self)
        self.emu_dir = os.path.join('plugins', 'emu')
        self.repo_dir = os.path.join(self.emu_dir, 'data/adversary-emulation-plans')
        self.data_dir = os.path.join(self.emu_dir, 'data')
        self.payloads_dir = os.path.join(self.emu_dir, 'payloads')
        self.required_payloads = set()
        self._plans_that_need = defaultdict(set)  # The folder names of the plans, by the name of the payload.
        BaseWorld.apply_config('emu', BaseWorld.strip_yml(self._emu_config_path)[0])
        self.evals_c2_host = self.get_config(name='emu', prop='evals_c2_host')
        self.evals_c2_port = self.get_config(name='emu', prop='evals_c2_port')
        self.app_svc = self.get_service('app_svc')
        self.contact_svc = self.get_service('contact_svc')
        if not self.app_svc:
            self.log.error('App svc not found.')
        else:
            self.app_svc.application.router.add_route('POST', '/plugins/emu/beacons', self.handle_forwarded_beacon)

    async def handle_forwarded_beacon(self, request):
        """Record a beacon that another server forwards, as that of an http agent in the group 'evals'.

        :param request: POST request with a json object: guid (the paw), and optionally platform, hostName, user, pid and ppid
        :return: text response with the paw
        :raises HTTPBadRequest: the body is no json object, or the beacon could not be recorded; the log says why
        """
        try:
            forwarded_profile = json.loads(await request.read())
            profile = dict()
            profile['paw'] = forwarded_profile.get('guid')
            profile['contact'] = 'http'
            profile['group'] = 'evals'
            if 'platform' in forwarded_profile:
                profile['platform'] = forwarded_profile.get('platform')
            else:
                profile['platform'] = 'evals'
            if 'hostName' in forwarded_profile:
                profile['host'] = forwarded_profile.get('hostName')
            if 'user' in forwarded_profile:
                profile['username'] = forwarded_profile.get('user')
            if 'pid' in forwarded_profile:
                profile['pid'] = forwarded_profile.get('pid')
            if 'ppid' in forwarded_profile:
                profile['ppid'] = forwarded_profile.get('ppid')
            await self.contact_svc.handle_heartbeat(**profile)
            response = 'Successfully processed forwarded beacon with session ID %s' % profile['paw']
            return web.Response(text=response)
        except Exception as e:
            error_msg = 'Server error when processing forwarded beacon: %s' % e
            self.log.error(error_msg)
            raise web.HTTPBadRequest(text='The forwarded beacon could not be processed.')

    async def clone_repo(self, repo_url=None):
        """
        Clone the Adversary Emulation Library repository, unless it is there already. You can use a specific http or
        https url via the `repo_url` parameter (e.g. if you want to use a fork). Any other address raises a ValueError.

        The folder of the library can hold files before the library is there: the download script puts some into it.
        These files stay as they are.

        If the library cannot be cloned, for example without internet or without git, a warning names the cause, and the plugin starts without it.
        """
        if not repo_url:
            repo_url = 'https://github.com/center-for-threat-informed-defense/adversary_emulation_library'
        if not re.match(r'^https?://', repo_url):
            raise ValueError('The address of the library must start with http:// or https://')

        fetching, fetched = self.repo_dir + '.fetching', self.repo_dir + '.fetched'
        if not os.path.isdir(fetched):  # It is there when an earlier start was interrupted while it moved the files.
            if self._has_library():
                return
            self.log.debug('cloning repo %s' % repo_url)
            shutil.rmtree(fetching, ignore_errors=True)
            try:
                check_call(['git', 'clone', '--depth', '1', '--', repo_url, fetching], stdout=DEVNULL, stderr=STDOUT)
                os.rename(fetching, fetched)
            except (CalledProcessError, OSError) as e:
                shutil.rmtree(fetching, ignore_errors=True)  # it can fill the disk
                self.log.warning('Could not clone the Adversary Emulation Library repo (offline, or no git, or no room or no right to write in %s?): %s. '
                                 'Emu abilities will be unavailable until a startup that can clone it.', self.repo_dir, e)
                return
        shutil.copytree(fetched, self.repo_dir, symlinks=True, copy_function=self._move_if_missing, dirs_exist_ok=True)
        shutil.rmtree(fetched)
        self.log.debug('clone complete')

    async def populate_data_directory(self, library_path=None):
        """
        Populate the 'data' directory with the Adversary Emulation Library abilities.
        """
        if not library_path:
            library_path = os.path.join(self.repo_dir, '*')
        await self._load_adversaries_and_abilities(library_path)
        await self._load_planners(library_path)

    async def decrypt_payloads(self):
        """Run the decrypt script of each plan in the library that has one, which unpacks the payloads in the Resources folder of the plan. Its output goes to the log.

        :raises CalledProcessError: a script failed, and the log and the error have all that it wrote; the scripts after it do not run
        """
        module_path = os.pathsep.join(filter(None, [self._library_modules, os.environ.get('PYTHONPATH')]))
        for crypt_script in glob.iglob(os.path.join(self.repo_dir, '*', '*', '*', 'crypt_executables.py')):
            utilities_path = os.path.dirname(crypt_script)
            plan_path = os.path.dirname(utilities_path)
            # The library does not write the names of these folders in the same way in every plan.
            if (os.path.basename(plan_path).lower(), os.path.basename(utilities_path).lower()) != ('resources', 'utilities'):
                continue
            self.log.debug('attempting to decrypt plan payloads from %s using %s with the password "malware"',
                           plan_path, crypt_script)
            process = Popen([sys.executable, crypt_script, '-i', plan_path, '-p', 'malware', '--decrypt'], stdout=PIPE, stderr=STDOUT,
                            env=dict(os.environ, PYTHONPATH=module_path))
            output = []
            with process.stdout:
                for line in iter(process.stdout.readline, b''):
                    output.append(line.decode('UTF-8', errors='replace').rstrip())
                    if b'[-]' in line:
                        self.log.error(output[-1])
                    else:
                        self.log.debug(output[-1])
            exit_code = process.wait()
            if exit_code != 0:
                self.log.error('%s ended with exit code %s:\n%s', crypt_script, exit_code, '\n'.join(output))
                raise CalledProcessError(
                    returncode=exit_code,
                    cmd=process.args,
                    output='\n'.join(output)
                )

    @staticmethod
    def get_adversary_from_filename(filename):
        base = os.path.basename(filename)
        return os.path.splitext(base)[0]

    """ PRIVATE """

    def _has_library(self):
        """Tell if the folder of the library has at least one emulation plan. Other files can be there before the library is."""
        return any(glob.iglob(os.path.join(self.repo_dir, '*', self._plan_files)))

    @staticmethod
    def _move_if_missing(source, target):
        """Move the file source to the path target, unless something is there already. shutil.copytree calls it in place of a copy."""
        if not os.path.lexists(target):
            os.rename(source, target)

    async def _load_adversaries_and_abilities(self, library_path):
        """Write the abilities, adversaries and fact sources of the plans to the data folder, then copy the payloads that they need.

        :param library_path: glob pattern for the folders of the plans
        """
        adv_emu_plan_path = os.path.join(library_path, self._plan_files)
        await self._load_object(adv_emu_plan_path, 'abilities', self._ingest_emulation_plan)
        self._store_required_payloads()

    async def _load_planners(self, library_path):
        """Copy the planners that come with the plans to the data folder. library_path is a glob pattern for the folders of the plans."""
        planner_path = os.path.join(library_path, os.path.dirname(self._plan_files), 'planners', '*.yml')
        await self._load_object(planner_path, 'planners', self._ingest_planner)

    async def _load_object(self, search_path, object_name, ingestion_func):
        total, ingested, errors = 0, 0, 0
        for filename in glob.iglob(search_path):
            total_obj, ingested_obj, num_errors = await ingestion_func(filename)
            total += total_obj
            ingested += ingested_obj
            errors += num_errors
        errors_output = f' and ran into {errors} errors' if errors else ''
        self.log.debug(f'Ingested {ingested} {object_name} (out of {total}) from emu plugin{errors_output}')

    async def _ingest_planner(self, filename):
        num_planners, num_ingested, num_errors = 0, 0, 0
        self.log.debug('Ingesting planner at %s', filename)
        try:
            planner_contents = self.strip_yml(filename)[0]
            if self._is_planner(planner_contents):
                num_planners += 1
                planner_id = planner_contents['id']
                target_filename = '%s.yml' % planner_id
                try:
                    self._copy_planner(filename, target_filename)
                    num_ingested += 1
                except IOError as e:
                    self.log.error('Error copying planner file to %s', target_filename, e)
                    num_errors += 1
            else:
                self.log.error('Yaml file %s located in planner directory but does not contain a planner.', filename)
                num_errors += 1
        except Exception as e:
            self.log.error('Error parsing yaml file %s: %s', filename, e)
            num_errors += 1
        return num_planners, num_ingested, num_errors

    def _copy_planner(self, source_path, target_filename):
        """Copy a planner file to the data folder, unless it is there, and mark the copy as able to run steps if core knows that mark.

        :param source_path: the file in the library
        :param target_filename: name of the copy, made from the id of the planner
        :raises OSError: the file cannot be copied
        :raises ValueError: the mark could not be added
        """
        planner_dir = os.path.join(self.data_dir, 'planners')
        if not os.path.exists(planner_dir):
            os.makedirs(planner_dir)
        target_path = os.path.join(planner_dir, target_filename)
        if os.path.exists(target_path):
            self.log.debug('Planner %s already exists. Skipping.', target_path)
        else:
            shutil.copyfile(source_path, target_path)
            self.log.debug('Copied planner to %s', target_path)
        if self._core_knows_steps_mark():
            self._mark_supports_steps(target_path)

    def _mark_supports_steps(self, planner_path):
        """Mark the copied planners that run adversary steps with their own values.

        The planner files come from the emulation library without the mark, and core refuses to start a profile with
        step objects on a planner that lacks it. Every document of the copy is judged by its own module, because a copy
        can differ from the library file. A planner that already has the field is left as it is. The mark is added as
        text, so that the comments stay, and the file is only written if it then loads as the same planners with the mark.
        """
        planners = self.strip_yml(planner_path)
        to_mark = [i for i, planner in enumerate(planners) if self._is_unmarked_steps_planner(planner)]
        if not to_mark:
            return
        with open(planner_path, encoding='utf-8') as f:
            text = f.read()
        documents = list(yaml.compose_all(text, Loader=yaml.FullLoader))
        for i in reversed(to_mark):  # From the last document to the first, so that the positions stay right.
            planners[i]['supports_steps'] = True
            last_field = documents[i].value[-1][0].start_mark
            separator = ', ' if documents[i].flow_style else '\n' + ' ' * last_field.column
            text = text[:last_field.index] + 'supports_steps: true' + separator + text[last_field.index:]
        if list(yaml.load_all(text, Loader=yaml.FullLoader)) != planners:
            raise ValueError('Could not add supports_steps to %s' % planner_path)
        with open(planner_path, 'w', encoding='utf-8') as f:
            f.write(text)
        self.log.debug('Marked planner %s as supporting adversary steps', planner_path)

    def _is_unmarked_steps_planner(self, planner):
        """Tell if planner, a document of a planner file, uses the planner module of this plugin that runs steps and has no `supports_steps` yet."""
        return isinstance(planner, dict) and planner.get('module') == self._steps_planner_module and \
            'supports_steps' not in planner

    @staticmethod
    def _core_knows_steps_mark():
        """An older core refuses a planner file with the field, and then skips the plugin's sources too."""
        return 'supports_steps' in PlannerSchema().fields

    @staticmethod
    def _is_planner(data):
        return {'id', 'module'}.issubset(set(data.keys()))

    async def _ingest_emulation_plan(self, filename):
        """Write the abilities, the adversary and the fact source of one emulation plan to the data folder.

        :param filename: path of the yaml file of the plan
        :return: number of abilities in the plan, how many had no error, and number of errors; 0, 0, 1 if its format version or its adversary name is not usable
        """
        self.log.debug('Ingesting emulation plan at %s', filename)
        emulation_plan = self.strip_yml(filename)[0]
        details = dict()
        for entry in emulation_plan:
            if 'emulation_plan_details' in entry:
                details = entry['emulation_plan_details']
                if not self._is_valid_format_version(entry['emulation_plan_details']):
                    self.log.error('Yaml file %s does not contain emulation plan details', filename)
                    return 0, 0, 1

        if 'adversary_name' not in details:
            self.log.error('Yaml file %s does not contain adversary info', filename)
            return 0, 0, 1

        abilities, adversary_facts, at_total, at_ingested, errors = await self._ingest_abilities(emulation_plan, *self._place_in_library(filename)[:1])
        await self._save_adversary(id=details.get('id', str(uuid.uuid4())),
                                   name=details.get('adversary_name', filename),
                                   description=details.get('adversary_description', filename),
                                   abilities=abilities)
        await self._save_source(details.get('adversary_name', filename), adversary_facts)
        return at_total, at_ingested, errors

    async def _ingest_abilities(self, emulation_plan, plan=None):
        """Ingests the abilities in the emulation plan and returns a tuple representing the following:
            - list of ingested ability IDs to add to the adversary profile
            - list of facts required for the adversary profile
            - total number of abilities from the emulation plan
            - total number of abilities that were successfully ingested
            - number of errors"""
        at_total, at_ingested, errors = 0, 0, 0
        abilities = []
        adversary_facts = []
        for entry in emulation_plan:
            if await self._is_ability(entry):
                at_total += 1
                try:
                    ability_id, ability_facts = await self._save_ability(entry, plan)
                    adversary_facts.extend(ability_facts)
                    abilities.append(ability_id)
                    at_ingested += 1
                except Exception as e:
                    self.log.error(e)
                    errors += 1
        return abilities, adversary_facts, at_total, at_ingested, errors

    @staticmethod
    def _is_valid_format_version(details):
        try:
            return float(details['format_version']) >= 1.0
        except Exception:
            return False

    async def _write_adversary(self, data):
        """Save an adversary as <id>.yml in the data folder, unless that file exists. data is the dictionary with its fields."""
        d = os.path.join(self.data_dir, 'adversaries')

        if not os.path.exists(d):
            os.makedirs(d)

        file_path = os.path.join(d, '%s.yml' % data['id'])
        if os.path.exists(file_path):
            self.log.debug('Adversary profile %s already exists. Skipping.', file_path)
        else:
            with open(file_path, 'w') as f:
                f.write(yaml.dump(data))

    async def _save_adversary(self, id, name, description, abilities):
        adversary = dict(
            id=id,
            name=name,
            description='%s (Emu)' % description,
            atomic_ordering=abilities
        )
        await self._write_adversary(adversary)

    @staticmethod
    async def _is_ability(data):
        if {'id', 'platforms'}.issubset(set(data.keys())):
            return True
        return False

    async def _write_ability(self, data):
        """Save an ability as <tactic>/<id>.yml in the data folder, unless that file exists. data is the dictionary with its fields."""
        d = os.path.join(self.data_dir, 'abilities', data['tactic'])
        if not os.path.exists(d):
            os.makedirs(d)
        file_path = os.path.join(d, '%s.yml' % data['id'])
        if os.path.exists(file_path):
            self.log.debug('Ability file %s already exists. Skipping.', file_path)
        else:
            with open(file_path, 'w') as f:
                f.write(yaml.dump([data]))

    @staticmethod
    def get_privilege(executors):
        try:
            for ex in executors:
                if 'elevation_required' in ex:
                    return 'Elevated'
                return False
        except Exception:
            return False

    async def _save_ability(self, ab, plan=None):
        """
        Return True iif an ability was saved.
        """

        ability = dict(
            id=ab.pop('id', str(uuid.uuid4())),
            name=ab.pop('name', ''),
            description=ab.pop('description', ''),
            tactic='-'.join(ab.pop('tactic', '').lower().split(' ')),
            technique=dict(name=ab.get('technique', dict()).get('name'),
                           attack_id=ab.pop('technique', dict()).get('attack_id')),
            repeatable=ab.pop('repeatable', False),
            requirements=ab.pop('requirements', []),
            platforms=ab.pop('platforms')
        )

        privilege = self.get_privilege(ab.get('executors'))
        if privilege:
            ability['privilege'] = privilege
        facts = []

        for platform in ability.get('platforms', dict()).values():
            for executor_details in platform.values():
                self._register_required_payloads(executor_details.get('payloads', []), plan)

        for fact, details in ab.get('input_arguments', dict()).items():
            if details.get('default'):
                facts.append(dict(trait=fact, value=details.get('default')))

        await self._write_ability(ability)
        return ability['id'], facts

    def _register_required_payloads(self, payloads, plan=None):
        """Remember the payloads, and the plan that needs them: the name of its folder in the library."""
        payloads = [payload for payload in payloads if payload not in self._dynamicically_compiled_payloads]
        self.required_payloads.update(payloads)
        for payload in payloads:
            self._plans_that_need[payload].add(plan)

    def _store_required_payloads(self):
        """Copy each payload that the plans need from the library to the payloads folder.

        One that is there and usable stays. Of several files with the name, the best one by _rank() is taken. A payload that is not found is logged.
        """
        self.log.debug('Searching for and storing required payloads.')
        for payload in sorted(self.required_payloads):
            copied = False
            found = False
            if os.path.exists(os.path.join(self.payloads_dir, payload)) and not self._remove_failed_download(payload):
                continue
            for path in sorted(Path(self.repo_dir).rglob(payload), key=lambda path: self._rank(payload, path)):
                fault = self._find_fault(path)
                if fault:
                    self.log.warning('Not using %s for payload %s: %s.', path, payload, fault)
                    continue
                found = True
                target_path = os.path.join(self.payloads_dir, path.name)
                try:
                    shutil.copyfile(path, target_path)
                    copied = True
                    break
                except Exception as e:
                    self.log.error('Failed to copy payload %s to %s: %s.', payload, target_path, e)
            if not found:
                self.log.warn('Could not find payload %s within %s. Put the right file into %s.', payload, self.repo_dir, self.payloads_dir)
            elif not copied:
                self.log.warn('Found payload %s, but could not copy it to the payloads directory.', payload)

    def _rank(self, payload, path):
        """All payloads share one folder, so one of several files with the same name is taken, in this order: with exactly
        this name (some disks also find Tool.exe as tool.exe), from the Resources of a plan and not from an old copy beside
        them, from a plan that needs the payload, and then by path, because a disk lists its files in any order."""
        plan, folder = (*self._place_in_library(path), None, None)[:2]
        return (not self._has_exact_name(payload, path), str(folder).lower() != 'resources',
                plan not in self._plans_that_need.get(payload, ()), path)

    @staticmethod
    def _has_exact_name(payload, path):
        """Tell if the folder of path lists the file name of payload in just this spelling. False if the folder cannot be read."""
        try:
            return os.path.basename(payload) in os.listdir(path.parent)
        except OSError:
            return False

    def _place_in_library(self, path):
        """Split the path of a file in the library into the name of the plan, the folder in the plan, and so on."""
        return Path(path).parts[len(Path(self.repo_dir).parts):]

    def _remove_failed_download(self, payload):
        """Remove the payload if the download script saved something else under its name. Return whether it is gone."""
        path = os.path.join(self.payloads_dir, payload)
        fault = self._find_fault(path)
        if not fault or os.path.basename(payload) != payload:
            return False
        try:
            os.remove(path)
        except OSError as e:
            self.log.error('Payload %s cannot be used: %s. It could not be removed: %s.', path, fault, e)
            return False
        self.log.warning('Removed payload %s: %s.', path, fault)
        return True

    @classmethod
    def _find_fault(cls, path):
        """Say why the content of a file cannot be what its name says. Return None if nothing is wrong or it cannot be read."""
        file_type = os.path.splitext(path)[1].lower()
        try:
            with open(path, 'rb') as f:
                start = f.read(1024)
        except OSError:
            return None
        if not start.startswith(cls._first_bytes.get(file_type, b'')):
            return 'it does not start like a %s file, maybe it is a web page or an error text' % file_type
        text = start.removeprefix(BOM_UTF8).lstrip().lower()
        if file_type in cls._script_types and (not text or text.startswith(cls._page_starts)):
            return 'it is empty, a web page or an error text'
        return None

    async def _save_source(self, name, facts):
        source = dict(
            id=str(uuid.uuid5(uuid.NAMESPACE_OID, name)),
            name='%s (Emu)' % name,
            facts=await self._unique_facts(facts)
        )
        await self._write_source(source)

    @staticmethod
    async def _unique_facts(facts):
        unique_facts = []
        for fact in facts:
            if fact not in unique_facts:
                unique_facts.append(fact)
        return unique_facts

    async def _write_source(self, data):
        """Save a fact source as <id>.yml in the data folder, unless that file exists. data is the dictionary with its fields."""
        d = os.path.join(self.data_dir, 'sources')

        if not os.path.exists(d):
            os.makedirs(d)

        file_path = os.path.join(d, '%s.yml' % data['id'])
        if os.path.exists(file_path):
            self.log.debug('Fact source file %s already exists. Skipping.', file_path)
        else:
            with open(file_path, 'w') as f:
                f.write(yaml.dump(data))
