"""Verify the actual E2B build instructions without submitting a paid build."""

import subprocess
from pathlib import Path

import pytest
from e2b.template.utils import get_all_files_in_path, read_dockerignore

from sandstorm.sandbox import INSTALL_SDK


@pytest.fixture
def template(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    monkeypatch.chdir(tmp_path)
    import build_template

    return build_template.make_template()._template


def test_e2b_copy_includes_bundled_skills_despite_application_dockerignore(template):
    [copy] = [step for step in template._instructions if step["type"] == "COPY"]
    src, dest, user, _ = copy["args"]
    assert (src, dest, user) == ("skills", "/home/user/.claude/skills", "user")
    root = template._file_context_path
    ignore = [*read_dockerignore(root), *template._file_ignore_patterns]
    paths = {
        Path(path).relative_to(Path(root) / src).as_posix()
        for path in get_all_files_in_path(src, root, ignore, include_directories=False)
    }
    assert len(paths) >= 140  # Includes OOXML validation schemas, not only the manifests.
    assert {name for name in paths if name.endswith("/SKILL.md")} == {
        "docx/SKILL.md",
        "pdf/SKILL.md",
        "pptx/SKILL.md",
    }
    assert {
        "docx/scripts/document.py",
        "pdf/scripts/convert_pdf_to_images.py",
        "pptx/scripts/html2pptx.js",
        "pptx/scripts/rearrange.py",
    } <= paths


def test_build_installs_skill_dependencies_and_checks_the_final_image(template):
    steps = template._instructions
    commands = [step["args"][0] for step in steps if step["type"] == "RUN"]
    for command in commands:
        subprocess.run(["/bin/sh", "-n"], input=command, text=True, check=True)
    assert INSTALL_SDK in commands
    install = next(command for command in commands if "uv pip install" in command)
    for package in ("six", "pdf2image", "python-pptx", "openpyxl", "pandas"):
        assert f"{package}==" in install
    for package in ("docx", "pptxgenjs", "playwright", "sharp"):
        assert f"{package}@" in install
    assert steps[-2]["type"] == "COPY"
    assert "html2pptx.js" in commands[-1]
    assert "read_excel" in commands[-1]
    assert "chromium.launch()" in commands[-1]
