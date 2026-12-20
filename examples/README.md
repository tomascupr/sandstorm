# What will your team ask Sandstorm to do?

Try [comparing two supplier quotes](price-check/README.md). You get two
sample CSV files and a reference answer to check. For a live assistant, you
can also [connect your apps](../docs/personal-apps.md) or
[schedule a research brief](../docs/routines.md).

For an offline preview, run the fictional [locker pilot](company-agent/README.md)
from the repository root with [uv](https://docs.astral.sh/uv/).

```bash
uv run --locked ds demo
```

## Choose a starting point

Use `ds init` to create a project from a starter. Each example in this directory
is also a complete project with its own tools and instructions. Open the linked
files to see which choices you want to keep.

| Job | Starter for `ds init` | What to borrow |
| --- | --- | --- |
| Work on files and follow up in Slack | `general-assistant` | [A price comparison](price-check/README.md) and [a reusable rollout skill](company-agent/README.md) |
| Choose a vendor | `research-brief` | [Structured competitor profiles](competitive-analysis/README.md) and a [research brief](content-brief/README.md) |
| Extract risks from a report | `document-analyst` | [Questions for a transcript, report or deck](../src/sandstorm/starters/document-analyst/README.md) |
| Decide which tickets need a reply today | `support-triage` | [A rubric for uploaded ticket exports](issue-triage/README.md) |
| Review a change | `code-review` | [A review format](code-reviewer/README.md) and [a read-only migration plan](repo-migration/README.md) |
| Document an API | `api-extractor` | [An OpenAPI draft from published docs](docs-to-openapi/README.md) |
| Review application security | `security-audit` | [The existing project configuration](security-auditor/README.md) |

## Run a research comparison

From the repository root, activate the CLI and enter the example directory.
The [configuration](competitive-analysis/sandstorm.json) defines the research
questions and the shape of the result.

```bash
uv sync --locked --inexact
source .venv/bin/activate
cd examples/competitive-analysis
```

Set `E2B_API_KEY` and your [model credentials](../docs/multi-llm.md) in this
directory's private `.env` or export them in the shell. The next command starts
a paid task.

```bash
ds "Compare Vercel, Netlify, and Cloudflare Pages as deployment platforms"
```

To adapt the comparison for your team, copy the example to your own project
without credentials. Change [the output fields](../docs/configuration.md#structured-output)
to match the criteria you use to choose a supplier.
