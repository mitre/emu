import re

from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
ROUTER = PLUGIN_DIR.parent / 'magma' / 'src' / 'router.js'  # the pages of Caldera's web interface
PAGES = sorted(path for folder in ('gui', 'templates') for path in (PLUGIN_DIR / folder).rglob('*') if path.is_file())


@pytest.mark.skipif(not ROUTER.is_file(), reason='The web interface is not there.')
def test_every_address_on_a_page_is_a_page_of_the_web_interface():
    """Type: a button of the plugin leads to a page that Caldera no longer has."""
    known = set(re.findall(r'path: "(/[^"]*)"', ROUTER.read_text(encoding='utf-8')))
    asked = {(page.name, address) for page in PAGES for address in re.findall(r'''["'](/\w[^"'?#]*)''', page.read_text(encoding='utf-8'))}
    assert {name for name, _ in asked} == {page.name for page in PAGES}, 'No address was found on a page'
    assert {(name, address) for name, address in asked if address not in known} == set()
