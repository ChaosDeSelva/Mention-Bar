# MentionBar

MentionBar checks Slack every three minutes and GitHub, Linear and email every 15 minutes while you’re signed in to your Mac. Open **MentionBar** or click **@** in the menu bar to see your inbox. Select a source in the sidebar to filter the list. Click an item to open its source, or click **Acknowledge** on an unread alert to mark it as read in MentionBar. The sidebar also opens Connections, where you can check a source’s last successful poll, manage notifications, or change launch at login.

| Source | What appears | Connection |
| --- | --- | --- |
| GitHub | Threads with a mention, team mention, assignment, or review request | Your active GitHub CLI login on github.com |
| Slack | Direct mentions and action requests in incoming one-to-one DMs | The Slack connector in Claude Code, or a Slack user token with `search:read` and [history access for the conversation type](https://docs.slack.dev/reference/methods/conversations.replies/) |
| Linear | Personal inbox mentions, assignments, and review requests | The official Linear connector in Claude Code, or a read-only Linear API key |
| Gmail | Unread inbox messages addressed directly to your Gmail or Workspace address | Google app password saved in your Mac’s login Keychain |

The first check looks back 24 hours. After a failed check or sleep, each source resumes from its last success, with up to 30 days of history. MentionBar keeps the inbox and read status in your local Application Support folder. Acknowledging an item also works from a new macOS notification’s action menu. For a grouped notification, **Acknowledge these items** marks the alerts in that group as read. Read status is local to MentionBar. Optional tokens are stored in Keychain. Claude Code supplies the signed-in connectors through read-only tool calls. Polling requires no model prompt.

In Slack, a direct message can ask you to review a PR, read an issue or document, or follow up. MentionBar uses the message wording to identify the request and looks up supported GitHub and Linear links with your connected accounts. A request appears even when its linked details are unavailable. Click the row to return to Slack or its action link to open the work. The **Slack DM requests** activity filter shows just these requests. Casual link shares stay quiet. The first DM scan checks the past 24 hours.

## Alert activity

Click the status beneath an alert to see who acted, when, and a link to the recorded action when available. The activity filter can show your responses, your bot’s activity, items with no response found, or items awaiting verification. Opening an alert only marks it read in MentionBar.

GitHub PRs show submitted reviews, approvals, change requests, inline comments, and replies. An outstanding review request or a later commit can appear alongside an earlier review. To track a bot with its own GitHub identity, open **Connections → Activity tracking** and save its exact login, including `[bot]` if present. GitHub attributes actions performed with your credentials to your account. Linked Linear reviews use the same GitHub review history.

Slack threads, Linear issue discussions, and direct Gmail connections are checked for replies. On each poll MentionBar checks up to 40 saved alerts per source, starting with the least recently checked. **No response found** means the source check completed. **Status unavailable** means the source could not verify the activity. If a subsequent check fails after an action was found, its badge shows **Last known**.

## Review a PR in Claude Code

Enable **Review new PR requests in Herdr** in **Connections → Claude PR reviews**. Keep MentionBar running and Herdr available. On each 15-minute GitHub check, new personal PR review requests and direct PR mentions open individual Claude Code tabs in the **MentionBar** Herdr workspace. You can return to any tab and close it yourself. **Check now** runs the inbox check immediately.

The **Auto-post findings** switch is in the GitHub inbox header and the Claude PR reviews settings. With it on, Claude publishes actionable findings as a comment review from your signed-in GitHub account. With it off, the same review opens in Herdr, where you can read the draft and choose whether to post. Turning the switch on later leaves existing held drafts private. A review with no findings ends locally. MentionBar checks the PR and revision again before submitting and records the GitHub receipt. Turning on automatic reviews starts with new invitations.

For each new request, the review session can search and read files at the exact GitHub commit, including unchanged callers, storage code, schemas and tests. It runs six independent review passes using the bundled rubric, records GitHub checks at the commit and attempts the affected Go package build, vet, tests and lint in a disposable offline sandbox. The private Herdr report distinguishes passing checks, failures and unavailable coverage. Only evidence-backed findings can proceed to posting. The Stop hook checks the pinned review state.

In the GitHub inbox, click **Claude is reviewing**, **Feedback posted**, **No findings**, or **Review needs attention** to open the associated Herdr conversation. Older sessions waiting for a manual decision show **Draft ready**. Use the row’s context menu to open the PR on GitHub.

Open **Private explainer** on any GitHub PR row. The top explains what changed in everyday language, with a before-and-after comparison and a simple diagram. Scroll down or choose **Technical deep dive** for implementation details, source file references and flowcharts with labeled transitions. Claude uses the PR description, available diff excerpts and, when available, source excerpts from the same commit in your local checkout. The explainer identifies the material it covered. Use + and − to adjust text size or the green window button for full screen. MentionBar stores the explainer privately on this Mac. Auto-post applies only to review findings.

After the panel verifies its findings, Claude regrades all six dimensions using the evidence from the reviewed commit. The inbox row shows the latest grades for that revision. Click a grade to read the rationale and see what would reach A−. **Grade history** keeps the original assessment, the verified regrade, and later reviewed revisions together by PR and account. Each entry shows its date and commit so you can distinguish a change in the code from a change in the reviewer's assessment.

The bundled MCP server can also be registered in other clients as `/usr/bin/python3 -I "/path/to/MentionBar.app/Contents/Resources/mentionbar_mcp.py"`. The manual Claude launcher supports `--continue` and `--resume SESSION_ID` for existing conversations.

## Connect Gmail

Open **Connections → Email → Connect Gmail**. Follow the Google Account link to generate an app password named **MentionBar**. Enter your Gmail address and the generated password in the app, then click **Connect**. Google requires 2-Step Verification and your account must allow app passwords and IMAP. [Google’s app password guide](https://support.google.com/accounts/answer/185833)

MentionBar verifies the sign-in over TLS before saving the credential to this Mac’s Keychain. It opens the inbox in read-only mode and checks message headers. Opening a match takes you to its Gmail thread. An app password can grant broader account access than the reads MentionBar performs. You can revoke it in your Google Account.

## Build and test

On macOS 14 or later with current Apple Command Line Tools installed, run:

```sh
./scripts/test
./scripts/build
open build/MentionBar.app
```

The build script creates an ad-hoc signed app for local use.
