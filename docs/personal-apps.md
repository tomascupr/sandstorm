# Ask Sandstorm about your own apps

**DM Sandstorm “My Linear: Which of my open issues are due this week?”** Sandstorm uses your Linear account and replies in that DM. A teammate who asks the same question gets results from their own connection.

## Connect an account

1. Open **Home → My apps** or run `/my-apps`. Choose **Connect** beside an app.
2. Select **Continue**, choose the account in your browser and check the requested permissions. Composio manages sign-in. Keep the link private. The consent screen may request broader access than the reads Sandstorm enables.
3. Return to Slack and choose **Refresh**. When the app shows **Connected**, send a DM. Connect each Google app you want to use separately.

| App | Try in a direct message |
| --- | --- |
| Linear | `My Linear: Which of my issues are blocked? Include links.` |
| Notion | `My Notion: Find the page about our returns process and summarize the exceptions.` |
| Gmail | `My Gmail: Find the latest email about the vendor renewal. What date did they propose?` |
| Google Calendar | `My Calendar: Find a free half hour tomorrow afternoon.` |
| Google Drive | `My Drive: Find the latest file named Supplier rates.` |
| Google Sheets | `My Sheets: Compare columns C and D on the Rates tab of the Q4 pricing sheet.` |
| Google Docs | `My Docs: Summarize the decisions in the latest weekly update.` |

Use **My**, the app name and a colon in every request. Give each question enough context to stand alone. A lookup can read one account in one app. It skips earlier messages, attachments, preferences, Slack search and project tools. It cannot send mail, change an issue or update a document. Channels, reactions and [routines](routines.md) cannot use these accounts. Ordinary messages can still use the operator’s [shared project tools](custom-mcps.md).

Choose **Disconnect** in **My apps** before switching accounts. It removes the Sandstorm connections for that app and Slack identity, including pending connections. Check the provider's own account settings if you also want to revoke a grant there. Earlier Slack messages stay in place.

## Enable personal apps for your workspace

Personal apps are optional. A standard [Slack installation](slack.md#install-a-test-app) includes the dependencies. Full workspace members can use this feature when configured.

1. Create a dedicated [Composio project](https://docs.composio.dev/docs/authentication/manually-authenticating) for this installation. Use the standard hosted service with managed OAuth 2.0. Review your app policies, requested scopes, provider costs and retention settings.
2. Create a [scoped project key](https://docs.composio.dev/reference/authenticating-to-composio/project-api-key-permissions). Grant **Connected accounts** and **Session management** read and write access, plus **Session tool execution** write access. Execution uses a POST even for reads. Keep unrelated permissions off.
3. Set `SANDSTORM_COMPOSIO_API_KEY` in the Sandstorm host's private environment. Keep it out of tool configuration, Slack messages and Git. Restart the service and [update the Slack manifest](slack.md#upgrade-an-existing-slack-app) for `/my-apps` and interactivity. The OAuth flow uses Composio's hosted link, so Socket Mode needs no extra public callback.
4. Test with two members and a harmless document visible to only one of them. Check each DM, disconnect the first account and repeat. Try a channel mention and confirm that Sandstorm directs the person back to a DM.

To require an approval for every personal read, add `mcp__personal__*` to [the Slack approval list](slack.md#approve-selected-tools). The global `*` includes personal reads too. For a single operation, use its full SDK name, such as `mcp__personal__GMAIL_FETCH_EMAILS`.

## Add another app

Choose a managed OAuth app in the [Composio catalog](https://docs.composio.dev/toolkits/asana). Review the inputs, provider scopes and side effects of each operation. Add a JSON object to the host's private `.env` and restart. For example, this lets a user look up an Asana task by ID.

```dotenv
SANDSTORM_PERSONAL_TOOLS='{"asana":["ASANA_GET_A_TASK"]}'
```

Use the toolkit slug in the DM, for example `My Asana: Summarize task 12345.` The [operator list](../src/sandstorm/personal_apps.py) accepts up to 30 additional apps with up to eight named reads each. The host checks [tool hints](https://docs.composio.dev/docs/governance/tool-hints) as an extra filter. It excludes deprecated tools, write hints, unrecognized operations and whole-toolkit grants. Review the semantics yourself before enabling an extension. Availability depends on the provider's OAuth configuration and current tool schemas.

## Where the data goes

- The host binds the workspace and Slack member to a private Composio account. It checks the account before every call and again before posting. Keep the Sandstorm-generated connection alias intact. Changes to the alias or multiple active accounts can prevent a lookup.
- Composio handles app credentials and receives the workspace and member identifiers, tool requests and results. Its own retention and logging settings apply. Manage orphaned connections in Composio when removing an app or offboarding a member.
- The model and a fresh E2B sandbox receive the question, selected tool schemas and returned data. The Composio project key stays on the host. A lookup makes at most eight calls and sends at most 20 KB of data per call to the agent. Ask for a smaller range if results are incomplete.
- Slack retains the DM under your workspace rules. Sandstorm stores a neutral run label, routing details and usage in [run history](api.md#run-history-in-the-browser). It omits the private question and answer from replay and does not resume the sandbox.
