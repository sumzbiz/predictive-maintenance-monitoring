"""Approve or reject a live-site fix with buttons in Slack (Socket Mode).

Why Socket Mode: Slack delivers button clicks to the app over a WebSocket that THIS service
opens (outgoing), so nothing on this PC has to be reachable from the internet - no public URL,
no open port, no tunnel. The incoming webhook (SLACK_WEBHOOK_URL) can only post text.

Flow:
  1. main.request_approval() -> post_approval(): a message with the reason, the confidence and
     two buttons; their value is the approval id.
  2. a click arrives as an "interactive" Socket Mode request -> handle_action():
       * the clicking user must be in SLACK_APPROVER_IDS (Slack user ids); anyone else is
         refused (the channel may have more members than people allowed to change the site)
       * main.apply_decision() runs exactly the same code as Mission Control's buttons
  3. the message is updated: buttons replaced by the outcome (also on expiry / cancel).

Configuration (.env; the tokens are secrets and are never logged or returned):
  SLACK_BOT_TOKEN     xoxb-...  (chat:write)
  SLACK_APP_TOKEN     xapp-...  (connections:write, for Socket Mode)
  SLACK_CHANNEL_ID    the channel the app posts approvals to (the app must be a member)
  SLACK_APPROVER_IDS  comma list of Slack user ids allowed to approve, e.g. U0123ABCD
Without the two tokens nothing here runs and the plain webhook message is used instead.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable

logger = logging.getLogger("remediation.slack")

APPROVE, REJECT = "pmims_approve", "pmims_reject"


class SlackApprovals:
    def __init__(
        self,
        bot_token: str = "",
        app_token: str = "",
        channel: str = "",
        approvers: set[str] | None = None,
        control_room_url: str = "http://localhost:8090",
        web_client=None,
    ) -> None:
        self.bot_token, self.app_token, self.channel = bot_token, app_token, channel
        self.approvers = approvers or set()
        self.control_room_url = control_room_url
        self._web = web_client
        self.messages: dict[str, tuple[str, str]] = {}  # approval id -> (channel, ts)
        self._socket = None
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, control_room_url: str) -> SlackApprovals:
        approvers = {u.strip() for u in os.getenv("SLACK_APPROVER_IDS", "").split(",") if u.strip()}
        return cls(
            os.getenv("SLACK_BOT_TOKEN", ""),
            os.getenv("SLACK_APP_TOKEN", ""),
            os.getenv("SLACK_CHANNEL_ID", ""),
            approvers,
            control_room_url,
        )

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.app_token and self.channel)

    @property
    def web(self):
        if self._web is None:
            from slack_sdk import WebClient

            self._web = WebClient(token=self.bot_token)
        return self._web

    # ---- messages ---------------------------------------------------------------------------
    def post_approval(self, approval: dict) -> bool:
        """The approval message with two buttons. False if Slack refused (best effort)."""
        what = f"*{approval['action_text']}* on *{approval['host']}*"
        why = approval.get("summary") or approval.get("alertname", "")
        sure = f" ({approval['confidence']} sure)" if approval.get("confidence") else ""
        minutes = round((approval["expires"] - approval["created"]) / 60)
        blocks = [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f":raised_hand: PMIMS asks: {what}?\nWhy: {why}{sure}",
                },
            },
            {
                "type": "actions",
                "block_id": "pmims_approval",
                "elements": [
                    {
                        "type": "button",
                        "action_id": APPROVE,
                        "value": approval["id"],
                        "style": "primary",
                        "text": {"type": "plain_text", "text": "Approve"},
                    },
                    {
                        "type": "button",
                        "action_id": REJECT,
                        "value": approval["id"],
                        "style": "danger",
                        "text": {"type": "plain_text", "text": "Reject"},
                    },
                ],
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": f"Expires in {minutes} min. Also in Mission Control: "
                        f"{self.control_room_url}",
                    }
                ],
            },
        ]
        try:
            resp = self.web.chat_postMessage(
                channel=self.channel, text=f"PMIMS asks: {approval['action_text']}", blocks=blocks
            )
            self.messages[approval["id"]] = (resp["channel"], resp["ts"])
            return True
        except Exception as exc:  # noqa: BLE001 - Slack is best effort; Mission Control still works
            logger.warning("slack approval message failed: %s", type(exc).__name__)
            return False

    def close_message(self, approval_id: str, outcome_text: str) -> None:
        """Replace the buttons by the outcome (decided, expired, cancelled)."""
        where = self.messages.pop(approval_id, None)
        if where is None:
            return
        try:
            self.web.chat_update(
                channel=where[0], ts=where[1], text=outcome_text,
                blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": outcome_text}}],
            )  # fmt: skip
        except Exception as exc:  # noqa: BLE001
            logger.warning("slack message update failed: %s", type(exc).__name__)

    # ---- clicks -----------------------------------------------------------------------------
    def handle_action(self, payload: dict, decide: Callable[[str, str, str], dict]) -> str:
        """One button click -> the text to show. `decide(approval_id, decision, by)`."""
        action = (payload.get("actions") or [{}])[0]
        decision = {APPROVE: "approve", REJECT: "reject"}.get(action.get("action_id"))
        approval_id = str(action.get("value", ""))
        user = payload.get("user") or {}
        if decision is None:
            return "unknown action"
        if user.get("id") not in self.approvers:
            logger.warning(
                "slack: refused a %s click from a user not in SLACK_APPROVER_IDS", decision
            )
            return f"<@{user.get('id', '?')}> is not allowed to approve fixes (SLACK_APPROVER_IDS)"
        name = user.get("username") or user.get("name") or user.get("id")
        # same characters as Mission Control's `by` (letters, digits, space, . _ @ -)
        by = "".join(c for c in f"Slack @{name}" if c.isalnum() or c in " ._@-")[:40]
        with self._lock:
            try:
                record = decide(approval_id, decision, by)
            except LookupError:
                return "already decided, or it expired"
        return f"{record.get('outcome')} ({decision} by {by})"

    def start(self, decide: Callable[[str, str, str], dict]) -> None:
        """Open the Socket Mode connection in a background thread (no-op without tokens)."""
        if not self.enabled or self._socket is not None:
            return
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse

        def on_request(client, req) -> None:
            client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
            if req.type != "interactive" or req.payload.get("type") != "block_actions":
                return
            text = self.handle_action(req.payload, decide)
            action = (req.payload.get("actions") or [{}])[0]
            channel = (req.payload.get("channel") or {}).get("id")
            user = (req.payload.get("user") or {}).get("id")
            if text.startswith(("success", "failed", "rejected")):
                self.close_message(str(action.get("value", "")), f":white_check_mark: {text}")
            elif channel and user:  # refused or too late: only the clicker sees why
                try:
                    self.web.chat_postEphemeral(channel=channel, user=user, text=text)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("slack ephemeral reply failed: %s", type(exc).__name__)

        self._socket = SocketModeClient(app_token=self.app_token, web_client=self.web)
        self._socket.socket_mode_request_listeners.append(on_request)
        threading.Thread(target=self._socket.connect, name="slack-socket", daemon=True).start()
        logger.info("slack: approval buttons enabled (Socket Mode)")
