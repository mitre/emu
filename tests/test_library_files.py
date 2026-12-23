import errno
import logging
import os
import subprocess
import uuid
import zipfile

from pathlib import Path

import pytest
import yaml

PLUGIN_DIR = Path(__file__).resolve().parents[1]
# The library has such a script in every plan with packed payloads: it unpacks them where they are.
UNPACK = '''import pathlib, sys, zipfile
for packed in pathlib.Path(sys.argv[sys.argv.index('-i') + 1]).rglob('*.zip'):
    zipfile.ZipFile(packed).extractall(packed.parent)
'''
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


@pytest.fixture(autouse=True)
def exact_names(tmp_path, monkeypatch):
    """Tell capital letters apart below tmp_path, as a disk of Linux does, also where the disk of the computer does not."""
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
    for name in ('stat', 'lstat', 'scandir', 'listdir'):
        monkeypatch.setattr(os, name, exact(getattr(os, name)))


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
        """A disk gives the files of a folder in any order."""
        rglob = Path.rglob
        monkeypatch.setattr(Path, 'rglob', lambda *args, **kwargs: iter(sorted(rglob(*args, **kwargs), reverse=request.param)))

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


class TestDownloadedFiles:
    """The download script saves whatever a site answers. The plugin looks at it at the next start."""

    @pytest.mark.parametrize('content', [GITHUB_PAGE, MOVED_PAGE, b'404: Not Found', b''],
                             ids=['page of GitHub', 'page of a moved file', 'error text', 'nothing'])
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
        wanted = {'m64.exe': PROGRAM, 'page.html': GITHUB_PAGE, 'PAGE-2.HTML': MOVED_PAGE}
        write_plan(emu.library / 'plan', needs=list(wanted))
        for name, content in wanted.items():
            write(emu.payloads / name, content)
        await emu.start()
        assert {name: emu.made().get('payloads/' + name) for name in wanted} == wanted
        assert not [message for message in warnings_of(caplog) if any(name in message for name in wanted)]

    async def test_web_page_does_not_hide_the_program_of_the_library(self, new_emu):
        emu = new_emu()
        write_plan(emu.library / 'plan', plain=['plink.exe'])
        write(emu.payloads / 'plink.exe', MOVED_PAGE)
        await emu.start()
        assert emu.made()['payloads/plink.exe'] == PROGRAM + b'current'

    async def test_no_download_stays_when_every_site_answers_with_a_web_page(self, new_emu, caplog, tmp_path):
        """Type: a payload is what its name says. The subjects are all files that the download script itself saves."""
        tools = tmp_path / 'tools'
        write(tools / 'page', MOVED_PAGE)
        write(tools / 'curl', '#!/bin/sh\nwhile [ "$1" != -o ]; do shift; done\ncat "%s" > "$2"\n' % (tools / 'page'))
        write(tools / 'unzip', '#!/bin/sh\nexit 9\n')
        for tool in ('curl', 'unzip'):
            (tools / tool).chmod(0o755)
        emu = new_emu()
        subprocess.run(['bash', str(PLUGIN_DIR / 'download_payloads.sh')], cwd=emu.folder, check=True, capture_output=True,
                       env=dict(PATH='%s:/usr/bin:/bin' % tools))
        saved = sorted(path.name for path in emu.payloads.iterdir() if path.read_bytes() == MOVED_PAGE)
        assert len(saved) >= 15, 'Fewer files than the script saves today: %s' % saved

        write_plan(emu.library / 'plan', needs=saved)
        await emu.start()
        assert not [name for name, content in emu.made().items() if content == MOVED_PAGE]
        assert not [name for name in saved if not any(name in message for message in warnings_of(caplog))]
