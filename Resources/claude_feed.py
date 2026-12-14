"""Read personal notifications through signed-in Claude Code MCP connections."""
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import uuid


TOOLS = ("slack_read_user_profile", "slack_search_public_and_private")
LINEAR_SERVER = {"mcpServers": {"linear": {"type": "http", "url": "https://mcp.linear.app/mcp"}}}


class FeedError(Exception):
    pass


class ConnectorTimeout(FeedError):
    pass


def timeout(signum, frame):
    raise ConnectorTimeout("The Claude connector timed out. Check the connection and try again.")


class Connector:
    def __init__(self, directory, service, activity=False, *, link_lookup=False):
        if service == "slack":
            self.name, self.server, self.prefix = "Slack", "claude.ai Slack", "mcp__claude_ai_Slack__"
            self.tools = (TOOLS[0], "slack_read_thread") if activity else TOOLS
            self.setup = "Connect Slack in Claude, or add a Slack user token."
            config = []
        elif service == "linear":
            self.name, self.server, self.prefix = "Linear", "linear", "mcp__linear__"
            if link_lookup:
                self.tools = ("get_issue", "get_document", "get_diff")
            else:
                self.tools = ("get_diff", "get_user", "list_comments") if activity else ("get_notifications",)
            self.setup = "Sign into the Linear MCP server in Claude Code, or add a Linear API key."
            config = ["--strict-mcp-config", "--mcp-config", json.dumps(LINEAR_SERVER)]
        else:
            raise ValueError("Unknown connector")
        paths = [Path.home() / ".local/bin/claude", Path("/opt/homebrew/bin/claude"),
                 Path("/usr/local/bin/claude"), Path(shutil.which("claude") or "/dev/null")]
        binary = next((str(path) for path in paths if path.is_file() and os.access(path, os.X_OK)), None)
        if not binary:
            raise FeedError("Install and sign into Claude Code. " + self.setup)
        args = [binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--no-session-persistence", "--permission-mode", "dontAsk",
                "--tools", "", "--allowedTools", ",".join(self.prefix + name for name in self.tools),
                "--disable-slash-commands", "--setting-sources", "", "--settings", '{"disableAllHooks":true}', *config]
        self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, cwd=directory, start_new_session=True)

    def close(self):
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()
            except ProcessLookupError:
                pass
        self.process.stdin.close()
        self.process.stdout.close()

    def request(self, subtype, **fields):
        request_id = str(uuid.uuid4())
        packet = {"type": "control_request", "request_id": request_id, "request": dict(subtype=subtype, **fields)}
        self.process.stdin.write((json.dumps(packet) + "\n").encode())
        self.process.stdin.flush()
        for line in self.process.stdout:
            frame = json.loads(line)
            response = frame.get("response", {})
            if frame.get("type") != "control_response" or response.get("request_id") != request_id:
                continue
            if response.get("subtype") != "success":
                failure = str(response.get("error", "")).lower()
                if "rate" in failure and "limit" in failure:
                    raise FeedError(self.name + " rate-limited the request. MentionBar will retry.")
                raise FeedError("The Claude connector declined the read request. " + self.setup)
            return response.get("response", {})
        raise FeedError("Claude Code stopped before the " + self.name + " check finished.")

    def connect(self):
        init = self.request("initialize")
        if "mcp_call_result_not_for_model_v1" not in init.get("capabilities", []):
            raise FeedError("Update Claude Code to read your connected " + self.name + " account.")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            servers = self.request("mcp_status").get("mcpServers", [])
            server = next((s for s in servers if s.get("name") == self.server and
                           (self.name != "Slack" or s.get("source") == "claudeai")), {})
            status = server.get("status")
            if status == "connected":
                allowed = {t["name"] for t in server.get("tools", []) if t.get("annotations", {}).get("readOnly")}
                if not set(self.tools).issubset(allowed):
                    raise FeedError(self.name + " did not grant the required read permissions. " + self.setup)
                return
            if status in ("needs-auth", "failed", "disabled"):
                break
            time.sleep(0.5)
        raise FeedError(self.setup)

    def call(self, tool, arguments):
        if tool not in self.tools:
            raise ValueError("Unknown connector tool")
        result = self.request("mcp_call", tool=self.prefix + tool, arguments=arguments,
                              result_not_for_model=True, check_permissions=True)
        blocks = result.get("content", [])
        if result.get("isError") or len(blocks) != 1 or blocks[0].get("type") != "text":
            raise FeedError(self.name + " returned an incomplete connector response.")
        return json.loads(blocks[0]["text"])


def parse_page(result, user_id, since, *, direct=False):
    body = result["results"]
    pagination = result["pagination_info"].strip()
    if pagination == "End of results - No more pages available.":
        cursor = None
    else:
        next_page = re.fullmatch(r"For the next page of results use cursor `([^`\s]{1,2048})`\.?", pagination)
        if not next_page:
            raise FeedError("Slack returned an incomplete page. The check will retry.")
        cursor = next_page.group(1)
    if body.strip().endswith("\nNo results found.") and not re.search(r"(?m)^### Result ", body):
        return [], cursor
    count = re.search(r"(?m)^## Messages \((\d+) results?\)\s*$", body)
    rows = re.split(r"(?m)^### Result \d+ of \d+[ \t]*$", body)[1:]
    if count is None or int(count.group(1)) != len(rows):
        raise FeedError("Slack changed its search result format. The check will retry.")
    mentions = []
    page_times = []
    marker = re.compile(r"<@" + re.escape(user_id) + r"(?:\|[^>\n]*)?>")
    for row in rows:
        channel = re.search(r"(?m)^Channel: (.+?) \(ID: ([CDG][A-Z0-9]+)\)", row)
        author = re.search(r"(?m)^From: (.*?) \(ID: ([A-Z0-9]+)\)([^\n]*)$", row)
        timestamp = re.search(r"(?m)^Message_ts: (\d{9,12}\.\d{6})\s*$", row)
        link = re.search(r"(?m)^Permalink: \[[^\]\n]+\]\((https://[^\s()]+)\)\s*$", row)
        text = re.search(r"(?m)^Text:[ \t]*\n((?:^>[^\n]*(?:\n|$))+)", row)
        if not (channel and timestamp):
            raise FeedError("Slack returned a message with incomplete metadata. The check will retry.")
        ts = timestamp.group(1)
        page_times.append(float(ts))
        channel_id = channel.group(2)
        is_dm = channel_id.startswith("D")
        if float(ts) < since or (direct and not is_dm) or (author and author[2] == user_id):
            continue
        if is_dm:
            if not author or not re.fullmatch(r"[UW][A-Z0-9]+", author[2]) or author[3].strip().lower() not in ("", "[user]"):
                continue
            participants = re.search(r"(?m)^Participants: (.+)$", row)
            if participants and set(re.findall(r"\b[UW][A-Z0-9]+\b", participants[1])) != {user_id, author[2]}:
                continue
        if not text and direct:
            continue
        if not (link and text):
            raise FeedError("Slack returned a message with incomplete metadata. The check will retry.")
        tagged = bool(marker.search(text[1]))
        if not direct and not tagged:
            continue
        url = urlsplit(link.group(1))
        if (url.scheme != "https" or not url.hostname or not url.hostname.endswith(".slack.com") or
                url.username or url.password or url.port or url.path != "/archives/{}/p{}".format(channel_id, ts.replace(".", ""))):
            raise FeedError("Slack returned a permalink that did not match the message.")
        raw = "\n".join(line[1:].removeprefix(" ") for line in text[1].splitlines())
        preview = " ".join(raw.splitlines())
        preview = marker.sub("@you", preview)
        preview = re.sub(r"<@[A-Z0-9]+\|([^>]+)>", r"@\1", preview)
        preview = re.sub(r"<https?://[^>|\s]+\|([^>]+)>", r"\1", preview)
        item = {"id": "slack:{}:{}".format(channel_id, ts), "title": "Mention in " + channel.group(1),
                "detail": preview[:380], "url": link.group(1), "date": float(ts)}
        if is_dm:
            item["directMessage"] = {"text": raw, "sender": author[1], "senderID": author[2], "mentionsViewer": tagged}
            if not tagged:
                item["title"] = "Direct message from " + author[1]
        mentions.append(item)
    if page_times and page_times == sorted(page_times, reverse=True) and page_times[-1] < since:
        cursor = None
    return mentions, cursor


def fetch(client, since):
    profile = client.call(TOOLS[0], {})
    identity = re.search(r"(?m)^User ID: ([UW][A-Z0-9]+)\s*$", profile["result"])
    if not identity:
        raise FeedError("Slack could not identify the signed-in user.")
    user_id = identity.group(1)
    # Slack accepts calendar dates. Widen the remote filter across time zones and apply the exact timestamp locally.
    start = datetime.datetime.fromtimestamp(since, tz=datetime.timezone.utc).date() - datetime.timedelta(days=1)
    cutoff = "after:" + start.isoformat()
    messages = {}
    for keywords, filters, direct in [(["<@" + user_id + ">"], cutoff, False), ([], "is:dm " + cutoff, True)]:
        args = {"keywords": keywords, "filters": filters, "limit": 20, "sort": "timestamp"}
        seen_cursors = set()
        for _ in range(30):
            page, cursor = parse_page(client.call(TOOLS[1], args), user_id, since, direct=direct)
            messages.update((item["id"], item) for item in page)
            if cursor is None:
                break
            if cursor in seen_cursors:
                raise FeedError("Slack repeated a search page. The check will retry.")
            seen_cursors.add(cursor)
            args["cursor"] = cursor
        else:
            raise FeedError("Slack returned more pages than MentionBar could finish. The check will retry.")
    return list(messages.values())


def linear_fetch(client, since):
    mentions = {}
    cursors = set()
    args = {"limit": 50}
    for _ in range(100):
        page = client.call("get_notifications", args)
        rows, has_next = page["notifications"], page["hasNextPage"]
        if not isinstance(rows, list) or not isinstance(has_next, bool):
            raise FeedError("Linear returned an incomplete inbox page.")
        dates = []
        for item in rows:
            created = datetime.datetime.fromisoformat(item["createdAt"].replace("Z", "+00:00"))
            if created.tzinfo is None:
                raise FeedError("Linear returned a notification date without a time zone.")
            stamp = created.timestamp()
            dates.append(stamp)
            category, event = item["category"], item["type"]
            relevant = (category == "mentions" or
                        category == "assignments" and event in ("issueAssignedToYou", "documentSharedWithYou") or
                        category == "reviews" and event in ("pullRequestReviewRequested", "pullRequestReviewRerequested"))
            if stamp < since or not relevant:
                continue
            link = urlsplit(item["url"])
            if (link.scheme != "https" or link.hostname not in ("linear.app", "github.com") or
                    link.username or link.password or link.port or not link.path.startswith("/")):
                raise FeedError("Linear returned an invalid notification link.")
            identifier = "linear:" + item["id"]
            mentions[identifier] = {"id": identifier, "title": item["title"], "detail": item["subtitle"] or "Linear inbox",
                                    "url": item["url"], "date": stamp}
        # The inbox is newest first. Verify ordering before using the oldest date as a cutoff.
        if dates != sorted(dates, reverse=True):
            raise FeedError("Linear returned inbox entries out of order. MentionBar will retry.")
        if not has_next or (dates and dates[-1] < since):
            return list(mentions.values())
        cursor = page.get("cursor")
        if not isinstance(cursor, str) or not cursor or cursor in cursors or not rows:
            raise FeedError("Linear returned an incomplete inbox cursor.")
        cursors.add(cursor)
        args["cursor"] = cursor
    raise FeedError("Linear returned more pages than MentionBar could finish. The check will retry.")




class LinearKeyClient:
    """Use the same Linear read tools with a personal key, without a Claude session."""
    def __init__(self, token):
        self.token = token
        self.session = None
        self.version = "2025-03-26"

    def post(self, url, packet, headers):
        import urllib.request
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None

        req = urllib.request.Request(url, data=json.dumps(packet).encode(), headers=headers)
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=15) as response:
            return response.headers, response.read(8 * 1024 * 1024)

    def rpc(self, method, params, notification=False):
        key = str(uuid.uuid4())
        packet = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            packet["id"] = key
        headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": self.version}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        meta, body = self.post("https://mcp.linear.app/mcp/readonly", packet, headers)
        if notification:
            return
        self.session = meta.get("Mcp-Session-Id", self.session)
        if meta.get_content_type() == "text/event-stream":
            packets = [json.loads(line[5:]) for line in body.decode().splitlines() if line.startswith("data:")]
            reply = next((p for p in packets if p.get("id") == key), {})
        else:
            reply = json.loads(body)
        if reply.get("id") != key or "result" not in reply:
            raise FeedError("Linear could not read this activity.")
        return reply["result"]

    def connect(self):
        result = self.rpc("initialize", {"protocolVersion": self.version, "capabilities": {},
                                          "clientInfo": {"name": "MentionBar", "version": "1"}})
        self.version = result["protocolVersion"]
        self.rpc("notifications/initialized", {}, notification=True)

    def call(self, name, args):
        if name not in ("get_diff", "get_user", "list_comments", "get_issue", "get_document"):
            raise ValueError("Unknown Linear read tool")
        result = self.rpc("tools/call", {"name": name, "arguments": args})
        if result.get("isError"):
            raise FeedError("Linear could not read this activity.")
        return json.loads(result["content"][0]["text"])

    def notification_review(self, key):
        query = "query($id:String!){notification(id:$id){... on PullRequestNotification{pullRequestId}}}"
        auth = "Bearer " + self.token if self.token.startswith("lin_oauth_") else self.token
        _, body = self.post("https://api.linear.app/graphql", {"query": query, "variables": {"id": key}},
                            {"Authorization": auth, "Content-Type": "application/json"})
        return json.loads(body)["data"]["notification"].get("pullRequestId")


def slack_thread(client, row, viewer):
    from urllib.parse import parse_qs
    match = re.fullmatch(r"slack:([CDG][A-Z0-9]+):(\d{9,12}\.\d{6})", row["id"])
    if not match:
        return {"complete": False}
    channel, event = match.groups()
    link = urlsplit(row["url"])
    if (link.scheme != "https" or not (link.hostname or "").endswith(".slack.com") or
            link.path != "/archives/{}/p{}".format(channel, event.replace(".", ""))):
        return {"complete": False}
    parent = parse_qs(link.query).get("thread_ts", [event])[0]
    if not re.fullmatch(r"\d{9,12}\.\d{6}", parent):
        return {"complete": False}
    args = {"channel_id": channel, "message_ts": parent, "limit": 100}
    actions, thread_ids, cursors = [], set(), set()
    root_ts, complete = None, False
    header = r"From: [^\n]+ \(([A-Z0-9]+)\)\s*\nTime: [^\n]+\nMessage TS: (\d{9,12}\.\d{6})\s*\n"
    for _ in range(15):
        response = client.call("slack_read_thread", args)
        segments = re.split(r"(?m)^--- Reply (\d+) of (\d+) ---\s*\n", response["messages"])
        root = re.match(r"=== THREAD PARENT MESSAGE ===\s*\n" + header, segments[0])
        if not root or (parent != event and root[2] != parent) or (root_ts and root[2] != root_ts):
            return {"complete": False}
        root_ts = root[2]
        thread_ids.add(root_ts)
        count = (len(segments) - 1) // 3
        declared = re.findall(r"(?m)^=== THREAD REPLIES \((\d+) total\) ===$", response["messages"])
        if count or declared:
            if declared != [str(count)]:
                return {"complete": False}
        elif not re.search(r"(?im)^(?:(?:This (?:thread|message) has|There are) )?no (?:thread )?replies(?: (?:in|to) this (?:thread|message))?\.?\s*$", response["messages"]):
            return {"complete": False}
        for i in range(count):
            ordinal, total, block = segments[1 + i * 3:4 + i * 3]
            post = re.match(header, block)
            if not post or post[2] in thread_ids or int(ordinal) != i + 1 or int(total) != count:
                return {"complete": False}
            thread_ids.add(post[2])
            if post[1] == viewer and float(post[2]) > float(event):
                path = "/archives/{}/p{}".format(channel, post[2].replace(".", ""))
                actions.append({"kind": "replied", "actor": viewer, "isBot": False, "date": float(post[2]),
                                "url": link._replace(path=path, query="", fragment="").geturl()})
        pagination = response.get("pagination_info", "").strip()
        if pagination == "There are no more messages in this thread.":
            complete = True
            break
        next_page = re.fullmatch(r"There are more messages in this thread\. To view the next page, use cursor: `([^`\s]{1,2048})`", pagination)
        if not next_page or next_page[1] in cursors:
            break
        cursors.add(next_page[1])
        args["cursor"] = next_page[1]
    if event not in thread_ids:
        return {"complete": False}
    return {"complete": complete, "actions": actions}


def linear_thread(client, row, viewer):
    link = urlsplit(row["url"])
    if link.scheme != "https" or link.username or link.password or link.port:
        return {"complete": False}
    if link.hostname == "github.com":
        return {"complete": False, "pullRequest": link.geturl()}
    parts = link.path.strip("/").split("/")
    if link.hostname == "linear.app" and len(parts) == 2 and parts[1] == "inbox" and isinstance(client, LinearKeyClient):
        review = client.notification_review(row["id"].removeprefix("linear:"))
        if review:
            return {"complete": False, "pullRequest": client.call("get_diff", {"urlOrId": review})["url"]}
    if link.hostname != "linear.app" or len(parts) < 3:
        return {"complete": False}
    if parts[1] == "review":
        diff = client.call("get_diff", {"urlOrId": row["url"]})
        return {"complete": False, "pullRequest": diff["url"]}
    if parts[1] != "issue" or not re.fullmatch(r"[a-zA-Z0-9_]+-\d+", parts[2]):
        return {"complete": False}
    anchor = None
    if link.fragment:
        anchor_match = re.fullmatch(r"comment-([a-fA-F0-9-]{36})", link.fragment)
        if not anchor_match:
            return {"complete": False}
        anchor = anchor_match[1]
    if not viewer:
        viewer.update(client.call("get_user", {"query": "me"}))
    viewer_id = viewer["id"]
    if not viewer_id:
        return {"complete": False}
    args = {"issueId": parts[2], "limit": 100}
    comments, cursors = {}, set()
    for _ in range(15):
        page = client.call("list_comments", args)
        for item in page["comments"]:
            comments[item["id"]] = item
        if page["hasNextPage"] is False:
            break
        cursor = page.get("cursor")
        if not cursor or cursor in cursors:
            return {"complete": False}
        cursors.add(cursor)
        args["cursor"] = cursor
    else:
        return {"complete": False}
    return linear_comment_actions(row, link, viewer_id, comments, anchor)


def linear_comment_actions(row, link, viewer_id, comments, anchor):
    if anchor and anchor not in comments:
        return {"complete": False}
    thread = anchor and (comments[anchor].get("parentId") or anchor)
    actions, complete = [], True
    for cid, item in comments.items():
        if thread and "parentId" not in item:
            return {"complete": False}
        if thread and cid != thread and item["parentId"] != thread:
            continue
        created = datetime.datetime.fromisoformat(item["createdAt"].replace("Z", "+00:00"))
        if not created.tzinfo:
            return {"complete": False}
        if created.timestamp() <= row["date"] or cid == anchor:
            continue
        author = item.get("author") or {}
        behalf = item.get("onBehalfOf") or {}
        if not author.get("id"):
            complete = False
        if author.get("id") != viewer_id and behalf.get("id") != viewer_id:
            continue
        bot = author.get("id") != viewer_id
        actions.append({"kind": "replied" if anchor else "commented", "actor": author.get("name") or author.get("id") or "Agent",
                        "isBot": bot, "date": created.timestamp(), "url": link._replace(fragment="comment-" + cid).geturl()})
    return {"complete": complete, "actions": actions}


def activities(client, service, rows):
    results, viewer = {}, {}
    if service == "slack":
        profile = client.call(TOOLS[0], {})["result"]
        identity = re.search(r"(?m)^User ID: ([UW][A-Z0-9]+)\s*$", profile)
        if not identity:
            raise FeedError("Slack could not identify the signed-in user.")
        viewer = identity[1]
    deadline = time.monotonic() + 50
    for row in rows:
        if time.monotonic() >= deadline:
            break
        try:
            result = slack_thread(client, row, viewer) if service == "slack" else linear_thread(client, row, viewer)
        except ConnectorTimeout:
            raise
        except (FeedError, OSError, KeyError, ValueError, IndexError, TypeError, AttributeError):
            result = {"complete": False}
        results[row["id"]] = result
    return results


def main():
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(85)
    try:
        service, argument = sys.argv[1:3]
        checking = argument == "activity"
        payload = json.load(sys.stdin) if checking else {}
        targets = payload.get("targets")
        if checking and service == "linear" and payload.get("linearToken"):
            client = LinearKeyClient(payload["linearToken"])
            client.connect()
            print(json.dumps({"activities": activities(client, service, targets)}))
            return
        with tempfile.TemporaryDirectory(prefix="mentionbar-feed-") as directory:
            client = Connector(directory, service, activity=checking)
            try:
                client.connect()
                if checking:
                    print(json.dumps({"activities": activities(client, service, targets)}))
                else:
                    since = float(argument)
                    rows = linear_fetch(client, since) if service == "linear" else fetch(client, since)
                    print(json.dumps({"mentions": rows}))
            finally:
                client.close()
    except FeedError as error:
        print(json.dumps({"error": str(error)}))
    except (BrokenPipeError, OSError, IndexError, KeyError, TypeError, ValueError):
        print(json.dumps({"error": "The Claude connector response could not be read. Check your connection and try again."}))


if __name__ == "__main__":
    main()
