"""Exercise the release shell steps with local fixtures."""
import os
import re
import shutil
import subprocess
import textwrap
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not shutil.which("bash"), reason="requires bash")


@pytest.mark.parametrize("exists", [True, False])
def test_release_workflow_keeps_existing_notes(tmp_path, exists):
    workflow = Path(".github/workflows/release.yml").read_text(encoding="utf-8")
    script = textwrap.dedent(workflow.rsplit("run: |", 1)[1])
    stub = """
        gh() {
            echo "$*" >> calls
            if [[ "$2" == view ]]; then return "$VIEW_RESULT"; fi
        }
    """
    subprocess.run([shutil.which("bash"), "-c", stub + script], cwd=tmp_path,
                   env={"GITHUB_REF_NAME": "v1.2.3", "VIEW_RESULT": "0" if exists else "1",
                        "PATH": os.fspath(tmp_path)}, check=True)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[0] == "release view v1.2.3"
    if exists:
        assert len(calls) == 1
    else:
        assert len(calls) == 2 and calls[1].startswith("release create v1.2.3 ")
        assert "--generate-notes" in calls[1] and "--verify-tag" in calls[1]
        assert "--notes-file notes.md" in calls[1]
        assert "paperconan==1.2.3" in (tmp_path / "notes.md").read_text()


@pytest.mark.skipif(not (shutil.which("zip") and shutil.which("unzip")), reason="requires zip")
def test_skill_archive_contains_referenced_docs_and_excludes_drafts(tmp_path):
    script = Path("build_skill_zip.sh")
    shutil.copy(script, tmp_path)
    skill = Path("skills/paperconan")
    refs = set(re.findall(r"references/[\w-]+\.md", (skill / "SKILL.md").read_text(encoding="utf-8")))
    assert refs
    (tmp_path / skill / "references").mkdir(parents=True)
    for name in {"SKILL.md", *refs}:
        shutil.copy(skill / name, tmp_path / skill / name)
    (tmp_path / skill / "references/draft.md").touch()
    for name in re.findall(r"\bexamples/[\w./-]+\.[a-z]+", script.read_text(encoding="utf-8")):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()
    subprocess.run(["bash", script.name], cwd=tmp_path, check=True)
    with zipfile.ZipFile(tmp_path / "paperconan-skill.zip") as bundle:
        assert {p for p in bundle.namelist() if p.startswith("paperconan/references/") and
                not p.endswith("/")} == {"paperconan/" + ref for ref in refs}
        for ref in refs:
            assert bundle.read("paperconan/" + ref) == (skill / ref).read_bytes()
