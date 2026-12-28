import asyncio
import errno
import glob
import json
import logging
import os
import re
import shutil
import subprocess
import uuid
import zipfile

from contextlib import suppress
from itertools import combinations, product
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml
from aiohttp import web

from plugins.emu.app import emu_svc
from plugins.emu.app.emu_svc import EmuService

PLUGIN_DIR = Path(__file__).resolve().parents[1]
# The library has such a script in every plan with packed payloads: it unpacks them where they are, with this package.
UNPACK = '''import pathlib, sys
try:
    import pyminizip
except ImportError:
    sys.exit(-1)
for packed in pathlib.Path(sys.argv[sys.argv.index('-i') + 1]).rglob('*.zip'):
    pyminizip.uncompress(str(packed), sys.argv[sys.argv.index('-p') + 1], str(packed.parent), 0)
'''
# A file of the library as it is, packed with its password: test.dll.zip in the Resources of the plan oilrig.
PACKED = bytes.fromhex('504b030414000100080043585a5520303a36140000000600000008000000746573742e646c6c0f9c209652b31ecaf76979b59ed87ce519c023a5504b0102'
                       '000014000100080043585a5520303a361400000006000000080000000000000001000000000000000000746573742e646c6c504b050600000000010001'
                       '00360000003a0000000000')
PROGRAM = b'MZ\x90\x00 a program for Windows '
GITHUB_PAGE = b'\n\n\n\n<!DOCTYPE html>\n<html\n  lang="en"\n>\n<head><title>program.exe at master</title></head><body></body></html>\n'
MOVED_PAGE = b'''<!DOCTYPE HTML PUBLIC "-//IETF//DTD HTML 2.0//EN">
<html><head>
<title>302 Found</title>
</head><body>
<h1>Found</h1>
<p>The document has moved <a href="https://files.example/program.exe">here</a>.</p>
</body></html>
'''
ANSWERS = {
    'page of GitHub': GITHUB_PAGE,
    'page of a moved file': MOVED_PAGE,
    'page with a byte order mark': b'\xef\xbb\xbf' + MOVED_PAGE,
    'page that starts with a comment': b'<!-- a site -->\n' + MOVED_PAGE,
    'page that starts with an XML line': b'<?xml version="1.0" encoding="UTF-8"?>\n' + MOVED_PAGE,
    'page without its first line': b'<head><title>Not here</title></head>',
    'error as JSON': b'{"message": "Not Found", "status": "404"}',
    'error text with a number': b'404: Not Found',
    'error text': b'Not Found',
    'nothing': b'',
}


@pytest.fixture(autouse=True)
def exact_names(tmp_path):
    """Tell capital letters apart below tmp_path, as a disk of Linux does, also where the disk of the computer does not.
    A test can call undo() to see the names as the disk of the computer does."""
    listdir = os.listdir

    def exact(function):
        def _exact(path='.', *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and tmp_path in Path(path).parents:
                folder = tmp_path
                for name in Path(path).relative_to(tmp_path).parts:
                    if name not in listdir(folder):
                        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
                    folder = folder / name
            return function(path, *args, **kwargs)
        return _exact
    with pytest.MonkeyPatch.context() as patch:
        for name in ('stat', 'lstat', 'scandir', 'listdir'):
            patch.setattr(os, name, exact(getattr(os, name)))
        yield patch


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())


def write_plan(folder, packed=(), plain=(), needs=None, note='current', utilities='utilities'):
    """Write a plan as the library has it. All its texts, programs and other payloads contain the note."""
    def new_id(name):
        return str(uuid.uuid5(uuid.NAMESPACE_OID, '%s %s' % (folder, name)))

    payloads = [*packed, *plain] if needs is None else needs
    abilities = [dict(id=new_id(name), name='Use ' + name, description=note, tactic='execution', technique=dict(attack_id='T1059', name='t'),
                      platforms=dict(windows=dict(psh=dict(command='echo ' + note, payloads=[name])))) for name in payloads]
    details = dict(id=new_id('plan'), adversary_name=str(folder), adversary_description=note, format_version=1.0)
    write(folder / 'Emulation_Plan' / 'yaml' / 'plan.yaml', yaml.safe_dump([dict(emulation_plan_details=details), *abilities]))
    write(folder / 'Emulation_Plan' / 'yaml' / 'planners' / 'planner.yml',
          yaml.safe_dump(dict(id=new_id('planner'), name='Planner', description=note, module='app.planners.atomic', params={})))
    write(folder / 'Resources' / utilities / 'crypt_executables.py', UNPACK)
    for name in plain:
        write(folder / 'Resources' / 'files' / name, PROGRAM + note.encode())
    for name in packed:
        with zipfile.ZipFile(folder / 'Resources' / (name + '.zip'), 'w') as archive:
            archive.writestr(name, PROGRAM + note.encode())


def list_files(monkeypatch, backwards):
    """List the files of every folder from A to Z, or from Z to A. A real disk lists them in any order."""
    rglob, iglob = Path.rglob, glob.iglob
    monkeypatch.setattr(Path, 'rglob', lambda *args, **kwargs: iter(sorted(rglob(*args, **kwargs), reverse=backwards)))
    monkeypatch.setattr(glob, 'iglob', lambda *args, **kwargs: iter(sorted(iglob(*args, **kwargs), reverse=backwards)))


def run_download_script(folder, tools, answer):
    """Run the download script in the folder of the plugin. Every site gives this answer, and nothing can be unpacked."""
    write(tools / 'page', answer)
    write(tools / 'curl', '#!/bin/sh\nwhile [ "$1" != -o ]; do shift; done\ncat "%s" > "$2"\n' % (tools / 'page'))
    write(tools / 'unzip', '#!/bin/sh\nexit 9\n')
    for tool in ('curl', 'unzip'):
        (tools / tool).chmod(0o755)
    subprocess.run(['bash', str(PLUGIN_DIR / 'download_payloads.sh')], cwd=folder, check=True, capture_output=True,
                   env=dict(PATH='%s:/usr/bin:/bin' % tools))


def warnings_of(caplog):
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


class TestNamesOfFolders:
    # Exception: every plan of the library writes these folders in this one way, and test_emu_svc.py expects exactly this path.
    ONE_SPELLING = {'Emulation_Plan', 'yaml', 'planners'}

    @pytest.mark.parametrize('utilities', ['utilities', 'Utilities'])
    async def test_packed_payloads_of_a_plan_are_unpacked(self, new_emu, utilities):
        """The library writes the name of this folder in two ways."""
        emu = new_emu()
        write_plan(emu.library / 'plan', packed=['program.exe'], utilities=utilities)
        await emu.start()
        assert emu.made().get('payloads/program.exe') == PROGRAM + b'current'

    async def test_a_plan_is_used_in_full_however_its_folders_are_written(self, new_emu):
        """Type: what the library holds is used, also when the name of a folder has other capital letters."""
        def library(emu):
            write_plan(emu.library / 'plan', packed=['packed.exe'], plain=['plain.ps1'])
            for name in ('packed.exe', 'plain.ps1'):
                write(emu.library / 'plan' / 'Archive' / 'old' / name, PROGRAM + b'outdated')
            return [path for path in sorted((emu.library / 'plan').rglob('*'), reverse=True) if path.is_dir()]

        first = new_emu()
        names = {path.name for path in library(first)}
        assert len(names) >= 6, 'Fewer folders than a plan has: %s' % names
        await first.start()
        wanted = first.made()
        assert {name.split('/')[-2] for name in wanted} >= {'adversaries', 'execution', 'planners', 'sources', 'payloads'}, wanted.keys()

        lost = set()
        for name in sorted(names):
            for spelling in {name.lower(), name.upper(), name.capitalize()} - {name}:
                emu = new_emu()
                for folder in library(emu):
                    if folder.name == name:
                        folder.rename(folder.with_name(spelling))
                await emu.start()
                found = emu.made()
                if len(found) != len(wanted) or any(found.get(file) != wanted[file] for file in wanted if file.startswith('payloads')):
                    lost.add(name)
        assert lost == self.ONE_SPELLING, 'A plan is not used in full when these folders are written with other capital letters.'


class TestOldCopies:
    PLACES = ('Archive', 'zz old')  # One comes before Resources in the alphabet, the other one after it.

    @pytest.fixture(params=[False, True], ids=['A to Z', 'Z to A'], autouse=True)
    def order_on_disk(self, request, monkeypatch):
        list_files(monkeypatch, backwards=request.param)

    async def test_payload_is_the_one_from_resources(self, new_emu):
        emu = new_emu()
        write_plan(emu.library / 'plan', plain=['step.ps1'])
        for place in self.PLACES:
            write(emu.library / 'plan' / place / 'payloads' / 'step.ps1', 'old')
        await emu.start()
        assert emu.made()['payloads/step.ps1'] == PROGRAM + b'current'

    async def test_payload_that_is_only_outside_resources_is_still_used(self, new_emu):
        emu = new_emu()
        write_plan(emu.library / 'plan', needs=['picture.png'])
        write(emu.library / 'plan' / 'Archive' / 'payloads' / 'picture.png', 'the only copy')
        await emu.start()
        assert emu.made()['payloads/picture.png'] == b'the only copy'

    async def test_nothing_comes_from_an_old_copy_of_the_plan(self, new_emu):
        """Type: whatever the plugin makes ready is from the plan itself when an old copy of the whole plan lies beside it."""
        emu = new_emu()
        payloads = ['one.exe', 'two.ps1', 'three.dll']
        write_plan(emu.library / 'plan', packed=payloads[:1], plain=payloads[1:])
        for place in self.PLACES:
            write_plan(emu.library / 'plan' / place, plain=payloads, note='outdated')
        await emu.start()
        made = emu.made()
        assert len(made) >= 9, 'Fewer files than the plugin makes of such a plan: %s' % list(made)
        assert not [name for name, content in made.items() if b'outdated' in content]


class TestSameNameInTwoPlaces:
    """All payloads share one folder, so only one of several files with the same name can be used."""

    @pytest.mark.parametrize('backwards', [False, True], ids=['A to Z', 'Z to A'])
    async def test_two_plans_with_a_packed_file_of_the_same_name(self, new_emu, monkeypatch, backwards):
        list_files(monkeypatch, backwards)
        emu = new_emu()
        write_plan(emu.library / 'first', packed=['tool.exe'], note='first')
        write_plan(emu.library / 'second', packed=['tool.exe'], note='second', utilities='Utilities')
        await emu.start()
        assert emu.made()['payloads/tool.exe'] == PROGRAM + b'first'

    async def test_payloads_do_not_depend_on_the_order_on_the_disk(self, new_emu, monkeypatch):
        """Type: the same library gives the same payloads on every disk. The subjects are all pairs of places for a file."""
        places = [Path(plan, *folder) for plan in ('first', 'second')
                  for folder in (['Resources', 'files'], ['Resources', 'step'], ['Archive', 'files'], ['zz old'], [])]
        pairs = {'file-%d.ps1' % number: pair for number, pair in enumerate(combinations(places, 2))}
        assert len(pairs) >= 45

        results = []
        for backwards in (False, True):
            with monkeypatch.context() as patch:
                list_files(patch, backwards)
                emu = new_emu()
                write_plan(emu.library / 'plan', needs=list(pairs))
                for name, pair in pairs.items():
                    for place in pair:
                        write(emu.library / place / name, 'from %s' % place)
                await emu.start()
                results.append({name: emu.made().get('payloads/' + name) for name in pairs})
        assert all(results[0].values())
        assert {name: pairs[name] for name in pairs if results[0][name] != results[1][name]} == {}

    @pytest.mark.parametrize('backwards', [False, True], ids=['A to Z', 'Z to A'])
    async def test_file_is_from_the_plan_that_needs_it(self, new_emu, monkeypatch, backwards):
        list_files(monkeypatch, backwards)
        emu = new_emu()
        write_plan(emu.library / 'first', plain=['scraper.dll'], needs=[], note='first')
        write_plan(emu.library / 'second', packed=['scraper.dll'], note='second')
        await emu.start()
        assert emu.made()['payloads/scraper.dll'] == PROGRAM + b'second'

    async def test_plan_gets_the_file_of_its_own_resources(self, new_emu, monkeypatch):
        """Type: a plan that needs a file and has it in its Resources gets this file, unless another plan with the same
        need has one too. Then come the Resources of any plan, and then an old copy of a plan that needs the file.
        The subjects are all ways in which two plans can need a file and have it."""
        folders = {'nowhere': None, 'Resources': Path('Resources', 'files'), 'step': Path('Resources', 'a', 'step'), 'Archive': Path('Archive')}
        ways = list(product([True, False], folders))
        files = {'file-%d.ps1' % number: dict(zip(('first', 'second'), pair)) for number, pair in enumerate(product(ways, ways))}

        def right(plans):
            """The plans whose file may be used: those that are best by the rule."""
            have = {plan: ('Resources' in folders[place].parts, needs) for plan, (needs, place) in plans.items() if folders[place]}
            return {b'from ' + plan.encode() for plan in have if have[plan] == max(have.values())}

        own = {name: right(plans) for name, plans in files.items() if right(plans) and any(needs for needs, _ in plans.values())}
        assert len(own) >= 45

        results = []
        for backwards in (False, True):
            with monkeypatch.context() as patch:
                list_files(patch, backwards)
                emu = new_emu()
                for plan in ('first', 'second'):
                    write_plan(emu.library / plan, needs=[name for name in files if files[name][plan][0]])
                    for name, plans in files.items():
                        if folders[plans[plan][1]]:
                            write(emu.library / plan / folders[plans[plan][1]] / name, 'from ' + plan)
                await emu.start()
                results.append({name: emu.made().get('payloads/' + name) for name in files})
        assert {name: files[name] for name in own if results[0][name] not in own[name]} == {}
        assert results[0] == results[1]

    async def test_file_with_exactly_the_wanted_name_is_first(self, new_emu, exact_names):
        """A disk that does not tell capital letters apart gives the same file as one that does."""
        exact_names.undo()
        emu = new_emu()
        write_plan(emu.library / 'first', plain=['tool.exe'], needs=[], note='first')
        write_plan(emu.library / 'second', plain=['Tool.exe'], needs=[], note='second')
        write_plan(emu.library / 'third', needs=['Tool.exe'])
        await emu.start()
        assert emu.made()['payloads/Tool.exe'] == PROGRAM + b'second'

    async def test_two_names_that_differ_only_in_capitals(self, new_emu, exact_names):
        """A disk that does not tell capital letters apart has room for only one of them. It is the same one at every start."""
        exact_names.undo()
        results = []
        for order in (['TOOL.exe', 'tool.exe'], ['tool.exe', 'TOOL.exe']):
            emu = new_emu()
            for plan, name in (('first', 'tool.exe'), ('second', 'TOOL.exe')):
                write_plan(emu.library / plan, plain=[name], note=plan)
            service = emu._service()
            service.required_payloads = order
            service._store_required_payloads()
            results.append(emu.made())
        assert results[0] == results[1] != {}


class TestPackedPayloads:
    """The scripts of the library unpack the payloads at every start."""

    async def test_file_with_a_password_is_unpacked(self, new_emu):
        emu = new_emu()
        write_plan(emu.library / 'plan')
        write(emu.library / 'plan' / 'Resources' / 'test.dll.zip', PACKED)
        await emu.start()
        assert (emu.library / 'plan' / 'Resources' / 'test.dll').read_bytes() == b'hello\n'

    async def test_scripts_get_the_settings_of_the_server(self, new_emu, monkeypatch):
        """Type: a script of the library runs with every variable that the user has set for the server. The subjects are all variables
        of the environment. In PYTHONPATH the folder with pyminizip comes first, and the folders of the user stay."""
        emu = new_emu()
        write_plan(emu.library / 'plan')
        script = emu.library / 'plan' / 'Resources' / 'utilities' / 'crypt_executables.py'
        write(script, 'import json, os\njson.dump(dict(os.environ), open(__file__ + ".seen", "w"))\n')
        own = ['/folder/of the user', '/another/folder']
        monkeypatch.setenv('PYTHONPATH', os.pathsep.join(own))
        wanted = dict(os.environ, PYTHONPATH=os.pathsep.join([EmuService._library_modules, *own]))
        assert len(wanted) >= 3
        await emu.start()
        seen = json.loads(script.with_name(script.name + '.seen').read_text())
        assert [name for name in wanted if seen.get(name) != wanted[name]] == []

    async def test_packed_files_are_there_whatever_was_there_before(self, new_emu):
        """Type: after a start every packed file of the library is there with its whole content, and no other file of the library
        has changed. The next start writes none of them again. The subjects are all files in the archives of a library."""
        content = PROGRAM * 1000
        before = [None, b'', content[:len(content) // 2], content[:-1] + b'x', content + b'x', content]
        emu = new_emu()
        write_plan(emu.library / 'plan')
        resources = emu.library / 'plan' / 'Resources'
        for number, (method, folder, there) in enumerate(product([zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED], ['', 'files/', 'files/step/'], before)):
            names = ['%sprogram-%d-%d.exe' % (folder, number, file) for file in range(13)]
            with zipfile.ZipFile(resources / ('%d.zip' % number), 'w', method) as archive:
                for entry, data in [(folder, b'')] * bool(folder) + [(name, content) for name in names]:
                    archive.writestr(entry, data)
            if there is not None:
                write(resources / names[0], there)
        packed = {}
        for path in emu.library.rglob('*.zip'):
            with zipfile.ZipFile(path) as archive:
                packed.update({path.parent / entry.filename: archive.read(entry) for entry in archive.infolist() if not entry.is_dir()})
        assert len(packed) >= 468
        others = {path: path.read_bytes() for path in emu.library.rglob('*') if path.is_file() and path not in packed}

        await emu.start()
        assert {path: path.read_bytes() for path in emu.library.rglob('*') if path.is_file()} == {**others, **packed}
        for path in packed:
            os.utime(path, (0, 0))
        await emu.start()
        assert [path for path in packed if path.stat().st_mtime] == []


class TestFirstStart:
    """The plugin fetches the library when it is not there yet."""

    @pytest.fixture
    def emu(self, new_emu):
        emu = new_emu()
        write_plan(emu.online / 'plan', packed=['packed.exe'], plain=['plain.ps1'])
        write_plan(emu.online / 'turla', plain=['snake.dll'])
        write(emu.online / '.git' / 'HEAD', 'ref: refs/heads/master')
        return emu

    @staticmethod
    def files_of(folder):
        return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob('*') if path.is_file()}

    async def test_library_is_fetched_after_the_download_script(self, emu, tmp_path):
        run_download_script(emu.folder, tmp_path / 'tools', PROGRAM)
        saved = self.files_of(emu.library)
        assert saved, 'The script puts nothing into the library any more.'
        await emu.start()
        files = self.files_of(emu.library)
        assert files.items() >= saved.items() and files.keys() > self.files_of(emu.online).keys()
        assert emu.made()['payloads/packed.exe'] == emu.made()['payloads/plain.ps1'] == PROGRAM + b'current'

    async def test_library_is_complete_whatever_was_in_its_folder(self, emu):
        """Type: after the first start the whole library is there, with every file that was there before, and it is not
        fetched again. The subjects are the folder that is missing or empty, and one that holds only one thing of the library."""
        online = self.files_of(emu.online)
        plan_file = re.compile(r'[^/]+/Emulation_Plan/yaml/[^/]+\.yaml')
        before = [{}, *({name: b'# mine\n' + content} for name, content in online.items() if not plan_file.fullmatch(name)), {'.DS_Store': b'', 'plan/note.txt': b'my own file'}]
        assert len(before) >= 9 and len(before) < len(online) + 2
        faults = {}
        for there in [None, *before]:
            shutil.rmtree(emu.library)
            if there is not None:
                emu.library.mkdir()
            for name, content in (there or {}).items():
                write(emu.library / name, content)
            emu.fetched = 0
            await emu.start()
            await emu.start()
            if not self.files_of(emu.library).items() >= {**online, **(there or {})}.items() or emu.fetched != 1:
                faults[str(there)] = emu.fetched
            assert emu.library.stat().st_mode == emu.online.stat().st_mode
        assert faults == {}
        self.assert_nothing_is_left(emu)

    async def test_library_is_complete_after_an_interrupted_start(self, emu, monkeypatch):
        """Type: a start that is killed at any moment leaves nothing that a later start takes for the whole library.
        The subjects are all moments at which a file is fetched or moved."""
        online, own = self.files_of(emu.online), {'plan/note.txt': b'my own file'}
        moments = 0
        for function in ('copy2', 'rename'):
            module = dict(copy2=shutil, rename=os)[function]
            for number in range(len(online) + 1):
                shutil.rmtree(emu.library)
                write(emu.library / 'plan' / 'note.txt', own['plan/note.txt'])
                with monkeypatch.context() as patch:
                    self.stop_at(patch, module, function, number)
                    try:
                        await emu.start()
                    except KeyboardInterrupt:
                        moments += 1
                await emu.start()
                assert self.files_of(emu.library).items() >= {**online, **own}.items(), 'Stopped at %s number %d' % (function, number)
                self.assert_nothing_is_left(emu)
        assert moments >= 2 * len(online) + 1

    @staticmethod
    def stop_at(patch, module, name, number):
        """Stop the program at the call of the function with this number."""
        function, calls = getattr(module, name), iter(range(number))

        def _function(*args, **kwargs):
            if next(calls, None) is None:
                raise KeyboardInterrupt
            return function(*args, **kwargs)
        patch.setattr(module, name, _function)

    @staticmethod
    def assert_nothing_is_left(emu):
        assert [path.name for path in emu.data.iterdir() if path.name.startswith(emu.library.name)] == [emu.library.name]

    @pytest.mark.skipif(not shutil.which('git'), reason='The plugin fetches the library with git.')
    async def test_library_comes_only_from_a_web_address(self, new_emu, monkeypatch):
        """Type: whatever address the plugin is given, git gets it as an address, and only http and https are used. The subjects are
        all kinds of address that the git of this computer knows, and texts that are no address."""
        programs = subprocess.run(['git', '--exec-path'], check=True, capture_output=True, text=True).stdout.strip()
        kinds = {'file', 'git', 'ssh', *(path.stem.removeprefix('git-remote-') for path in Path(programs).glob('git-remote-*'))}
        assert kinds >= {'http', 'https'} and len(kinds) >= 5, 'Fewer kinds than git has: %s' % kinds
        addresses = ['%s%shost/library' % (kind, mark) for kind in kinds for mark in ('://', '::')]
        addresses += ['host:library', '/folder/library', '../library', '--quiet', '-q', ' ', 'ssh://host/http://library']
        used = []
        monkeypatch.setattr(emu_svc, 'check_call', lambda command, **_: used.append(command) or Path(command[-1]).mkdir())
        for address in addresses:
            with suppress(ValueError):
                await new_emu()._service().clone_repo(address)
        assert [command[-3:-1] for command in used] == [['--', address] for address in addresses if address in ('http://host/library', 'https://host/library')]

    async def test_library_that_is_there_is_not_fetched(self, emu):
        write_plan(emu.library / 'my plan', plain=['mine.exe'])
        await emu.start()
        assert emu.fetched == 0 and [path.name for path in emu.library.iterdir()] == ['my plan']

    @pytest.mark.parametrize('error', [subprocess.CalledProcessError(128, ['git', 'clone']), FileNotFoundError(errno.ENOENT, 'No such file', 'git'),
                                       OSError(errno.ENOSPC, 'No space left on device'), PermissionError(errno.EACCES, 'Permission denied')], ids=repr)
    async def test_plugin_starts_when_the_library_cannot_be_fetched(self, emu, monkeypatch, caplog, error):
        """Type: whatever keeps git from fetching the library, the plugin starts without it, one warning says so and names the cause,
        nothing is lost or left over, and the next start fetches the library."""
        def _fail(command, **_):
            write(Path(command[-1]) / 'plan' / 'half', PROGRAM)
            raise error

        write(emu.library / 'turla' / 'Resources' / 'payloads' / 'pscp.exe', PROGRAM)
        with monkeypatch.context() as patch:
            patch.setattr(emu, '_fetch', _fail)
            await emu.start()
        [warning] = [message for message in warnings_of(caplog) if 'Could not clone' in message]
        assert str(error) in warning and str(emu.library) in warning
        assert self.files_of(emu.folder) == {'data/adversary-emulation-plans/turla/Resources/payloads/pscp.exe': PROGRAM}
        self.assert_nothing_is_left(emu)

        await emu.start()
        assert emu.fetched == 1 and self.files_of(emu.library).items() >= self.files_of(emu.online).items()


class TestUpdate:
    async def test_payload_is_only_replaced_after_it_was_deleted(self, new_emu):
        """The README says how to get the newer files after an update."""
        emu = new_emu()
        write_plan(emu.library / 'plan', plain=['tool.exe'], note='newer')
        write(emu.payloads / 'tool.exe', PROGRAM + b'older')
        await emu.start()
        assert emu.made()['payloads/tool.exe'] == PROGRAM + b'older'
        (emu.payloads / 'tool.exe').unlink()
        await emu.start()
        assert emu.made()['payloads/tool.exe'] == PROGRAM + b'newer'


class TestDownloadedFiles:
    """The download script saves whatever a site answers. The plugin looks at it at the next start."""

    @pytest.mark.parametrize('content', ANSWERS.values(), ids=ANSWERS)
    async def test_file_that_is_not_the_program_is_named_and_not_kept(self, new_emu, caplog, content):
        without, emu = new_emu(), new_emu()
        for each in (without, emu):
            write_plan(each.library / 'plan', needs=['m64.exe'])
        await without.start()
        known = {message.replace(str(without.folder), '') for message in warnings_of(caplog)}
        caplog.clear()

        write(emu.payloads / 'm64.exe', content)
        await emu.start()
        assert 'payloads/m64.exe' not in emu.made()
        new = {message.replace(str(emu.folder), '') for message in warnings_of(caplog)} - known
        assert [message for message in new if 'm64.exe' in message], 'The log does not say what is wrong with the file: %s' % new

    async def test_program_and_wanted_web_page_are_kept(self, new_emu, caplog):
        emu = new_emu()
        wanted = {'m64.exe': PROGRAM, 'page.html': GITHUB_PAGE, 'PAGE-2.HTML': MOVED_PAGE, 'tools.zip': b'PK\x03\x04 an archive',
                  'step.ps1': b'\xef\xbb\xbf<# A comment. #>', 'step.bat': b'<nul set /p=text'}
        write_plan(emu.library / 'plan', needs=list(wanted))
        for name, content in wanted.items():
            write(emu.payloads / name, content)
        await emu.start()
        assert {name: emu.made().get('payloads/' + name) for name in wanted} == wanted
        assert not [message for message in warnings_of(caplog) if any(name in message for name in wanted)]

    async def test_web_page_does_not_hide_the_program_of_the_library(self, new_emu, caplog):
        emu = new_emu()
        write_plan(emu.library / 'plan', plain=['plink.exe'])
        write(emu.payloads / 'plink.exe', MOVED_PAGE)
        await emu.start()
        assert emu.made()['payloads/plink.exe'] == PROGRAM + b'current'
        assert not [message for message in warnings_of(caplog) if 'Put the right file' in message], 'There is nothing left to do.'

    @pytest.mark.parametrize('content', ANSWERS.values(), ids=ANSWERS)
    async def test_web_page_in_the_library_is_not_used(self, new_emu, caplog, content):
        """The page comes first by every rule of order: it is in the Resources of the plan that needs the program."""
        emu = new_emu()
        write_plan(emu.library / 'first', needs=['plink.exe'])
        page = emu.library / 'first' / 'Resources' / 'payloads' / 'plink.exe'
        write(page, content)
        write_plan(emu.library / 'second', plain=['plink.exe'], needs=[])
        await emu.start()
        assert emu.made().get('payloads/plink.exe') == PROGRAM + b'current'
        assert [message for message in warnings_of(caplog) if str(page) in message], 'The log does not name the page.'
        assert not [message for message in warnings_of(caplog) if 'Put the right file' in message], 'There is nothing left to do.'

    @pytest.mark.parametrize('content', ANSWERS.values(), ids=ANSWERS)
    async def test_web_page_that_is_the_only_copy_is_not_used(self, new_emu, caplog, content):
        emu = new_emu()
        write_plan(emu.library / 'plan', needs=['plink.exe'])
        page = emu.library / 'plan' / 'Resources' / 'payloads' / 'plink.exe'
        write(page, content)
        await emu.start()
        assert not [name for name in emu.made() if name.startswith('payloads/')]
        assert [message for message in warnings_of(caplog) if str(page) in message], 'The log does not name the page.'
        assert [message for message in warnings_of(caplog) if 'plink.exe' in message and 'Put the right file' in message]

    @pytest.mark.parametrize('content', ANSWERS.values(), ids=ANSWERS)
    async def test_every_kind_of_file_is_checked(self, new_emu, caplog, content):
        """Type: a payload is what its name says. The subjects are all endings that the plugin knows, in small and capital
        letters, each as a file in the payload folder and as a file in the library."""
        endings = [*EmuService._first_bytes, *EmuService._script_types]
        assert len(EmuService._first_bytes) >= 4 and len(EmuService._script_types) >= 7, 'The plugin knows fewer endings than before.'
        right = {ending: EmuService._first_bytes.get(ending, b'') + b' the right content' for ending in endings}
        kept, wrong = {}, []
        for number, (ending, spelling, place) in enumerate(product(endings, (str.lower, str.upper), ('payloads', 'library'))):
            kept['right-%d%s' % (number, spelling(ending))] = right[ending], place
            wrong.append(('wrong-%d%s' % (number, spelling(ending)), place))

        emu = new_emu()
        write_plan(emu.library / 'plan', needs=[*kept, *(name for name, _ in wrong)])
        folders = dict(payloads=emu.payloads, library=emu.library / 'plan' / 'files')
        for name, place, data in [*((name, place, data) for name, (data, place) in kept.items()), *((name, place, content) for name, place in wrong)]:
            write(folders[place] / name, data)
        await emu.start()
        assert {name: data for name, data in emu.made().items() if name.startswith('payloads/')} == {'payloads/' + name: data for name, (data, _) in kept.items()}
        log = '\n'.join(warnings_of(caplog))
        assert not [name for name, place in wrong if str(folders[place] / name) not in log], 'The log does not name these files.'

    async def test_only_files_of_the_payload_folder_are_removed(self, new_emu):
        emu = new_emu()
        write_plan(emu.library / 'plan', needs=[str(emu.folder / 'note.exe')])
        write(emu.folder / 'note.exe', 'a note')
        await emu.start()
        assert emu.made()['note.exe'] == b'a note'

    @pytest.mark.parametrize('answer', ANSWERS.values(), ids=ANSWERS)
    async def test_no_download_stays_when_every_site_answers_with_something_else(self, new_emu, caplog, tmp_path, answer):
        """Type: a payload is what its name says. The subjects are all files that the download script itself saves."""
        emu = new_emu()
        run_download_script(emu.folder, tmp_path / 'tools', answer)
        saved = sorted(path.name for path in emu.payloads.iterdir() if path.is_file() and path.read_bytes() == answer)
        assert len(saved) >= 15, 'Fewer files than the script saves today: %s' % saved

        write_plan(emu.library / 'plan', needs=saved)
        await emu.start()
        assert not [name for name, content in emu.made().items() if name.startswith('payloads/') and content == answer]
        assert not [name for name in saved if not any(name in message for message in warnings_of(caplog))]


def test_every_address_of_github_leads_to_a_file():
    """Type: the download script asks for files. GitHub shows a page about a file unless the address says raw or releases."""
    script = (PLUGIN_DIR / 'download_payloads.sh').read_text()
    addresses = [urlsplit(address) for address in re.findall(r'https?://[^\s"\']+', script)]
    assert len(addresses) >= len(re.findall('^curl ', script, re.MULTILINE)) >= 15
    github = [address for address in addresses if address.hostname == 'github.com']
    assert len(github) >= 3
    assert [address.geturl() for address in github if address.path.split('/')[3:4] not in (['raw'], ['releases'])] == []


@pytest.mark.skipif(not shutil.which('curl'), reason='The download script needs curl.')
class TestDownloadScript:
    """The script runs with the real curl, but every address leads to a site on this computer."""

    @pytest.fixture
    def download(self, aiohttp_server, tmp_path):
        """Run the script against a site with this answer. Return the names it wants to save, the files that are there and its text."""
        async def _download(answer):
            async def program(_):
                return web.Response(body=PROGRAM)

            async def old_address(_):
                return answer()

            site = web.Application()
            site.router.add_get('/new', program)
            site.router.add_get('/old', old_address)
            server = await aiohttp_server(site)
            tools, folder = tmp_path / 'tools', tmp_path / 'plugin'
            write(tools / 'curl', '#!/bin/bash\necho "${@: -2:1}" >> "%s"\nexec "%s" -s "${@:1:$#-1}" "%s"\n' % (
                tools / 'wanted', shutil.which('curl'), server.make_url('/old')))
            write(tools / 'unzip', '#!/bin/sh\nexit 9\n')
            for tool in ('curl', 'unzip'):
                (tools / tool).chmod(0o755)
            (folder / 'payloads').mkdir(parents=True)
            script = await asyncio.create_subprocess_exec('bash', str(PLUGIN_DIR / 'download_payloads.sh'), cwd=folder, env=dict(PATH='%s:/usr/bin:/bin' % tools),
                                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            text = (await script.communicate())[0].decode()
            wanted = (tools / 'wanted').read_text().split('\n')[:-1]
            assert len(wanted) >= 15 and all(name.startswith('payloads/') for name in wanted), 'Not the files that the script saves today: %s' % wanted
            return wanted, {str(path.relative_to(folder)): path.read_bytes() for path in (folder / 'payloads').rglob('*') if path.is_file()}, text
        return _download

    async def test_every_file_is_fetched_from_where_it_has_moved(self, download):
        """Type: every download of the script follows a site that has moved the file."""
        wanted, saved, text = await download(lambda: web.HTTPFound('/new'))
        assert {name: saved.get(name) for name in wanted} == dict.fromkeys(wanted, PROGRAM)
        assert text.count(' copied to ') >= 3, 'The script does not say what it has copied: %s' % text

    async def test_error_page_is_never_saved(self, download):
        """Type: no download of the script saves the error page of a site as the file."""
        _, saved, _ = await download(lambda: web.HTTPNotFound(text='404: Not Found'))
        assert not saved

    @pytest.mark.parametrize('answer', [lambda: web.HTTPNotFound(), lambda: web.Response(body=MOVED_PAGE)], ids=['error', 'web page'])
    async def test_script_does_not_say_that_it_copied_what_it_did_not_get(self, download, answer):
        """Type: every line of the script about a copied program is true."""
        _, _, text = await download(answer)
        assert 'm64.exe' in text and ' copied to ' not in text
