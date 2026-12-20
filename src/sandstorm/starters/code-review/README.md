# Code review

Read a GitHub pull request, compare the diff with existing comments and check
results, and draft a review. Sandstorm can post inline comments when asked.

## Try a draft

From the generated project directory, set the provider and E2B keys in your
private `.env`. Add `GITHUB_PERSONAL_ACCESS_TOKEN` for the repository you want
to review. Start with read access to pull requests, contents and metadata.
Check results also depend on access to the repository's checks.

Replace `owner/repo` and `123` with a pull request you can read.

```bash
ds doctor
ds "Draft a review of PR 123 in owner/repo. Keep it here."
```

The [GitHub MCP server](https://github.com/github/github-mcp-server) supplies
the diff and review tools over HTTP. `ds doctor` checks local settings.
The first live task tests access to the repository. The sandbox starts
without a checkout of your repository.

If you set `LINEAR_API_KEY`, Sandstorm can also look up linked tickets through
[Linear's read-only MCP endpoint](https://linear.app/docs/mcp). Leave it
unset to skip Linear.

## Publishing a review

Posting requires write access to pull requests. In Slack, you can have
Sandstorm ask the requester before each write by setting this in `.env`
and restarting the app.

```dotenv
SANDSTORM_SLACK_APPROVAL_TOOLS=mcp__github__pull_request_review_write,mcp__github__add_comment_to_pending_review
```

For draft-only use, keep the token read-only and remove both write tools and
`Bash` from `allowed_tools`. A prompt alone cannot enforce that restriction.
