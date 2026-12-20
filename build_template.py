"""Build the E2B template with the pinned Agent SDK and document tools.

Run ``uv run python build_template.py`` from the repository root.
Requires E2B_API_KEY. Building the template costs E2B credits.
"""

import os
from pathlib import Path

from dotenv import load_dotenv
from e2b import Template

from sandstorm.sandbox import INSTALL_SDK, PREPARE_RUNNER_DIR

TEMPLATE_NAME = "sandstorm"
_SKILL_CONTEXT = Path(__file__).resolve().parent / ".claude"

# Install Python and Node packages away from generated files and the Agent SDK.
# A parent node_modules symlink works with CommonJS and ESM both in the working
# directory and inside the bundled skills, without runtime NODE_PATH overrides.
_INSTALL_DOCUMENT_TOOLS = """\
set -eu
cd /opt/doc-tools
uv venv --python /usr/bin/python3 /opt/doc-tools
uv pip install --python bin/python \\
    pypdf==7.4.2 pdfplumber==0.11.11 reportlab==5.1.3 pdf2image==1.17.1 \\
    pillow==13.0.0 pytesseract==0.3.13 defusedxml==0.7.1 lxml==6.2.1 \\
    python-pptx==1.0.2 python-docx==1.2.0 six==1.17.0 \\
    pandas==3.1.2 openpyxl==3.1.5 'markitdown[docx,pdf,pptx,xls,xlsx]==0.1.10'
uv pip check --python bin/python
echo '{"private":true}' > package.json
corepack pnpm@10.34.10 add --ignore-scripts --save-exact \\
    docx@9.18.0 pptxgenjs@4.0.1 playwright@1.66.1 sharp@0.35.6 \\
    react-icons@5.7.0 react@19.3.1 react-dom@19.3.1 pdf-lib@1.17.1 pdfjs-dist@6.5.438
"""

_CHECK_DOCUMENT_TOOLS = """\
set -eu
cd /home/user
export PATH=/opt/doc-tools/bin:$PATH
for tool in pandoc soffice pdftoppm tesseract qpdf; do command -v "$tool"; done
python - <<'PY'
from io import BytesIO
import defusedxml.minidom, docx, lxml.etree, markitdown, pdfplumber, pptx
import pandas, PIL.Image, pytesseract, reportlab, six, xlrd
from pdf2image import convert_from_path
from pypdf.annotations import FreeText

book = BytesIO()
pandas.DataFrame({"n": [42]}).to_excel(book, index=False)
assert pandas.read_excel(book).iloc[0, 0] == 42
PY
node --input-type=module <<'JS'
import { createRequire } from "node:module";
const require = createRequire(import.meta.url);
for (const name of ["docx", "pptxgenjs", "react-icons/fa", "react-dom/server", "pdf-lib"]) {
  require(name);
}
await import("pdfjs-dist/legacy/build/pdf.mjs");
require("./.claude/skills/pptx/scripts/html2pptx.js");
const browser = await require("playwright").chromium.launch();
await browser.close();
JS
"""


def make_template():
    """Describe the template without making a network request."""
    return (
        # E2B applies the context's .dockerignore. The application Docker
        # context intentionally excludes skills, so use a separate root.
        Template(
            file_context_path=_SKILL_CONTEXT,
            file_ignore_patterns=["**/__pycache__", "**/*.pyc", "**/.DS_Store", "**/node_modules"],
        )
        .from_node_image("24-bookworm")
        .apt_install(
            [
                "curl",
                "git",
                "ripgrep",
                "python3",
                "poppler-utils",
                "qpdf",
                "pandoc",
                "tesseract-ocr",
                "tesseract-ocr-eng",
                "fonts-liberation2",
                "libreoffice-impress-nogui",
                "libreoffice-writer-nogui",
                "libreoffice-calc-nogui",
            ],
            no_install_recommends=True,
        )
        .run_cmd(
            [
                "curl -fsSL https://astral.sh/uv/0.14.0/install.sh -o /tmp/install-uv.sh",
                "UV_UNMANAGED_INSTALL=/usr/local/bin sh /tmp/install-uv.sh",
                "install -d -m 755 -o user -g user /opt/doc-tools",
                "ln -s /opt/doc-tools/node_modules /home/node_modules",
                PREPARE_RUNNER_DIR,
            ],
            user="root",
        )
        .set_user("user")
        .run_cmd(_INSTALL_DOCUMENT_TOOLS)
        # html2pptx.js uses Chromium's default headless mode. Install only
        # that browser, in the same user's cache as the runtime.
        .run_cmd("/opt/doc-tools/node_modules/.bin/playwright install-deps chromium", user="root")
        .run_cmd("/opt/doc-tools/node_modules/.bin/playwright install --only-shell chromium")
        .run_cmd(INSTALL_SDK)
        .copy("skills", "/home/user/.claude/skills", user="user")
        .run_cmd(_CHECK_DOCUMENT_TOOLS)
    )


def main() -> None:
    load_dotenv()
    api_key = os.environ.get("E2B_API_KEY")
    if not api_key:
        raise SystemExit("Set E2B_API_KEY in .env or in the environment first.")

    print(f"Building E2B template {TEMPLATE_NAME!r}...")
    Template.build(
        make_template(),
        name=TEMPLATE_NAME,
        cpu_count=2,
        memory_mb=2048,
        on_build_logs=lambda log: print(f"[{log.level}] {log.message}"),
        api_key=api_key,
    )
    print(f"To use this template, set SANDSTORM_TEMPLATE={TEMPLATE_NAME} before startup.")


if __name__ == "__main__":
    main()
