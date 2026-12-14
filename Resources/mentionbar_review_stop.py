"""Run the user's pinned-review Stop gate inside a dedicated MentionBar conversation."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mentionbar_herdr_worker import worker_session_id
from mentionbar_reviews import ReviewQueue, ReviewError
from mentionbar_routing import ReviewRouter


def stop(rid, event, *, job=None, status=None, gate=None):
    if event.get("session_id") != worker_session_id(rid):
        return {}
    if job is None:
        job = ReviewRouter(ReviewQueue()).job
    if status is None:
        from mentionbar_review_panel import panel_status
        status = panel_status
    if gate is None:
        from mentionbar_review_source import review_gate
        gate = review_gate
    try:
        _, phase, _, item = job(rid)
    except ReviewError:
        return {}
    if phase in ("held", "posted", "dismissed", "no_findings"):
        return {}
    panel = status(item)
    if panel.get("state") == "complete":
        result = gate(item)
        if result.get("status") in ("marked", "passed"):
            return {}
        return {"systemMessage": "The revision-specific review gate could not verify completion. Check the private review report."}
    if panel.get("state") == "failed" or event.get("stop_hook_active"):
        return {"systemMessage": "The graded review is incomplete. MentionBar is holding this request for attention."}
    return {"decision": "block", "reason": "Finish the pinned six-pass review with get_graded_review. If it is still running, wait for its result. If it fails, explain the missing evidence in this tab."}


if __name__ == "__main__":
    try:
        result = stop(sys.argv[1], json.load(sys.stdin))
    except Exception:
        result = {"systemMessage": "MentionBar could not verify the local review hook. Check the private review report."}
    print(json.dumps(result))
