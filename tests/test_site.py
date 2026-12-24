"""The scripts inside the published pages parse."""
import pathlib
import re
import shutil
import subprocess

import pytest

PAGES = sorted((pathlib.Path(__file__).parent.parent / "site").glob("*.html"))


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_scripts_parse(page, tmp_path):
    for i, js in enumerate(re.findall(r"<script>(.*?)</script>", page.read_text(encoding="utf-8"), re.S)):
        f = tmp_path / f"{i}.js"
        f.write_text(js, encoding="utf-8")
        r = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
