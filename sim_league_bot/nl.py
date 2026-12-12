"""Natural-language front door: DMs only (no public ask channel - see the
design notes). Two Claude calls, not one, because this bot is open to
anyone in the Discord server rather than family-only like household-manager:

  1. A cheap classification call (Haiku, no rule book in context) decides
     whether the message is even in scope (schedule/rules) before paying
     for anything expensive. Off-topic messages stop here - no big call,
     no cost. Only `handle()` (the DM path, where intent is unknown) uses
     this; the /ruling and /schedule slash commands already know their
     own intent and skip straight to `ask()`.
  2. Only if in scope, AND the user hasn't hit the per-user rate limit,
     the real call goes out with the whole rule book in context (prompt
     caching - the rule book is the cacheable prefix, reused across many
     different questions). Claude answers directly for a clear ruling or
     a schedule question; for a genuinely ambiguous ruling it calls
     escalate_ruling instead of guessing.

The system prompt scoping alone is NOT the cost control - without the
classifier gate in front of it, anyone could still force an expensive
call just by asking anyway. The classifier is what actually caps spend.
"""
import asyncio
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Optional

import discord
from anthropic import Anthropic

from . import admins, cards, discordchan, feedback, ids, profiles, ratelimit, reviews, rule_changes, rule_chat, rules, voice

CLASSIFY_MODEL = "claude-haiku-4-5"
MAIN_MODEL = "claude-opus-4-5"

TOOLS = [
    {
        "name": "escalate_ruling",
        "description": (
            "Use this INSTEAD of answering when the rule book does not clearly cover the driver's scenario - "
            "never guess or invent a ruling the book doesn't support. Posts the question to the admin team."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "scenario": {"type": "string", "description": "The driver's scenario, summarized"},
                "reason": {"type": "string", "description": "Why the rule book doesn't clearly cover it"},
            },
            "required": ["scenario", "reason"],
        },
    },
    {
        "name": "report_bug",
        "description": "Report a bug/problem with the bot itself. Use when the user says something is broken or wrong.",
        "input_schema": {"type": "object", "properties": {"description": {"type": "string"}}, "required": ["description"]},
    },
    {
        "name": "request_feature",
        "description": "Suggest a new feature or improvement for the bot. Use when the user offers an idea or asks for something it can't do.",
        "input_schema": {"type": "object", "properties": {"description": {"type": "string"}}, "required": ["description"]},
    },
]

SCHEDULE_PATH = Path(__file__).resolve().parent.parent / "schedule.md"


def _load_schedule() -> str:
    try:
        return SCHEDULE_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "(no schedule loaded - tell the user the schedule isn't available yet)"


# Only offered in DMs (a report from inside the admin channel would just post
# to itself). Rule 12.1 of the rule book is the on-track complaint process
# (video evidence + exact wording to the admin team), but David's decision:
# evidence is NEVER a gate - harassment/verbal abuse may have no recording and
# must still reach the admins.
REPORT_TOOL = {
    "name": "report_to_admins",
    "description": (
        "Send a report or complaint from the driver to the admin team's channel. Use when a driver wants to "
        "report another driver, an on-track incident, harassment or verbal abuse (including in voice chat or "
        "anywhere else with no recording), or anything else for the admins to review. NEVER refuse or delay a "
        "report for lack of video or other evidence - the admins want these regardless. If the report is thin, "
        "ask ONCE for the useful details (who, when, which race/where, and for an on-track incident ALWAYS ask "
        "which lap it happened on, what was said or happened, and a "
        "clip/link/screenshot if they happen to have one, mentioning rule 12.1 asks for video of on-track "
        "issues but it is optional); if they have nothing more or just want it sent, file it right away. "
        "Do not use this for ambiguous rule questions (use escalate_ruling) or bot bugs/ideas "
        "(use report_bug / request_feature)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "The driver's complaint/report in their own words, neutral and complete"},
            "driver_involved": {"type": "string", "description": "Name of the driver being reported, if any"},
            "evidence": {"type": "string", "description": "Any video links or evidence mentioned in the text (attachments are added automatically)"},
        },
        "required": ["summary"],
    },
}

# Short-lived per-user DM memory, so follow-ups ("it happened today, in voice
# chat") are understood and don't get re-classified as off-topic on their own.
# In-process only (lost on restart, which is fine), keyed by Discord user ID.
HISTORY_TTL_SECONDS = 30 * 60
HISTORY_MAX_MESSAGES = 10  # 5 exchanges
_history: dict = {}  # user_id -> [(timestamp, role, content), ...]


def _get_history(user_id: str) -> list:
    """Recent messages as Anthropic-format dicts (user/assistant alternating,
    starting with user). Expired entries are dropped."""
    cutoff = time.time() - HISTORY_TTL_SECONDS
    entries = [e for e in _history.get(user_id, []) if e[0] >= cutoff]
    _history[user_id] = entries
    return [{"role": role, "content": content} for _, role, content in entries]


def _remember(user_id: str, user_text: str, reply: str) -> None:
    now = time.time()
    entries = _history.get(user_id, [])
    entries += [(now, "user", user_text), (now, "assistant", reply)]
    _history[user_id] = entries[-HISTORY_MAX_MESSAGES:]


def _forget(user_id: str) -> None:
    _history.pop(user_id, None)


# Offered only to League admins in the admin chat channel. It does NOT change
# anything: the bot shows the admin a before/after preview with Confirm/Cancel
# buttons (see rule_chat.py) and only applies it on their click.
RULE_TOOL = {
    "name": "propose_rule_changes",
    "description": (
        "Propose changes to the rule book when an admin asks to edit, reword, delete or renumber rules. This "
        "only PREVIEWS the change for the admin to confirm - it changes nothing, so never say a change has been "
        "made. Put the admin's whole request into ONE call, with operations in the order they should happen "
        "(e.g. delete 1.5.2 BEFORE renumbering 1.5.3 to 1.5.2). For 'replace', give the full new text of that "
        "rule starting with its own number and a period (copy the current wording from the rule book exactly and "
        "change only what the admin asked for). Renumbering moves a rule and its sub-rules within the same section "
        "and does not rewrite other rules' text. If the request is vague (which rule? what wording?), ask the admin "
        "instead of guessing."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "operations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "op": {"type": "string", "enum": ["replace", "delete", "renumber"]},
                        "number": {"type": "string", "description": "Existing rule number, e.g. 1.5.3"},
                        "text": {"type": "string", "description": "replace only: full new text, starting with the rule number and a period"},
                        "new_number": {"type": "string", "description": "renumber only: the new rule number"},
                    },
                    "required": ["op", "number"],
                },
            },
        },
        "required": ["operations"],
    },
}

# Admin-chat only (same gate as RULE_TOOL). These only touch the separate
# review-notes file, never the rule text, so they run immediately.
REVIEW_TOOLS = [
    {
        "name": "flag_rule_for_review",
        "description": (
            "Mark a rule for review with a note, when an admin says they want to flag / mark / note a rule to "
            "revisit. Call once per rule (several times if they flag several). Use the exact rule number as the "
            "admin gave it (e.g. 3.4.2) and keep their note in their own words."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"rule": {"type": "string", "description": "Rule number, e.g. 3.4.2"},
                           "note": {"type": "string", "description": "Why it needs review"}},
            "required": ["rule", "note"],
        },
    },
    {
        "name": "list_review_flags",
        "description": "List rules flagged for review. Use when an admin asks what is flagged / still needs review.",
        "input_schema": {"type": "object", "properties": {"include_resolved": {"type": "boolean"}}},
    },
    {
        "name": "resolve_review_flag",
        "description": "Mark a review flag as done, by its flag id number (e.g. #7 -> 7). Optional short resolution note.",
        "input_schema": {"type": "object",
                         "properties": {"id": {"type": "integer"}, "resolution": {"type": "string"}},
                         "required": ["id"]},
    },
]

_anthropic: Optional[Anthropic] = None


def _client() -> Anthropic:
    global _anthropic
    if _anthropic is None:
        _anthropic = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    return _anthropic


async def classify_in_scope(text: str) -> bool:
    """True if in scope (schedule or rules question), False otherwise.
    Fails open to "in scope" on an API error - rate limiting downstream
    still bounds the damage, and refusing a legitimate question because
    the classifier itself broke is a worse failure mode than one extra
    expensive call."""
    try:
        response = await asyncio.to_thread(
            _client().messages.create,
            model=CLASSIFY_MODEL,
            max_tokens=10,
            system=(
                "Reply with exactly one word: SCOPE or OTHER. SCOPE if the message is a question about the "
                "SCSRA iRacing league's race schedule, a rules/ruling question about a racing scenario, or a "
                "request to report/complain to the league admins about a driver, harassment, abusive language "
                "or conduct, or reporting a bug/problem with this Discord bot or suggesting a feature or "
                "improvement for it. OTHER for anything else (chitchat, unrelated topics, general testing, etc)."
            ),
            messages=[{"role": "user", "content": text}],
        )
        answer = "".join(b.text for b in response.content if b.type == "text").strip().upper()
        return "SCOPE" in answer
    except Exception as exc:
        print(f"WARN: classify call failed, failing open to in-scope: {exc}", file=sys.stderr)
        return True


@dataclass
class AskResult:
    reply: str
    notifications: list = field(default_factory=list)  # [(text, channel_env_var)]
    proposal: object = None  # rule_changes.Plan awaiting an admin's Confirm click


def _dispatch_tool(name: str, tool_input: dict, reporter_name: str, reporter_id: str, attachments=None) -> tuple:
    """Returns (result_text_or_None, notify_text_or_None, notify_channel_env_var_or_None)."""
    if name == "flag_rule_for_review":
        item, msg = reviews.add(tool_input.get("rule", ""), tool_input.get("note", ""), reporter_name, reporter_id)
        return msg, (reviews.mirror_flagged(item) if item else None), "RULE_REVIEW_CHANNEL_NAME"
    if name == "list_review_flags":
        return reviews.format_list(reviews.list_items(bool(tool_input.get("include_resolved")))), None, None
    if name == "resolve_review_flag":
        try:
            flag_id = int(tool_input.get("id"))
        except (TypeError, ValueError):
            return "I need the flag number to resolve.", None, None
        item, msg = reviews.resolve(flag_id, reporter_name, tool_input.get("resolution", ""))
        return msg, (reviews.mirror_resolved(item, reporter_name) if item else None), "RULE_REVIEW_CHANNEL_NAME"
    if name == "report_to_admins":
        summary = tool_input.get("summary", "")[:1500]
        lines = [f"{discordchan.ROLE_PLACEHOLDER} **Driver report** from {reporter_name} (<@{reporter_id}>)"]
        if tool_input.get("driver_involved"):
            lines.append(f"Driver involved: {tool_input['driver_involved'][:100]}")
        lines.append(summary)
        if tool_input.get("evidence"):
            lines.append(f"Evidence mentioned: {tool_input['evidence'][:500]}")
        if attachments:
            lines.append("Attachments:\n" + "\n".join(attachments[:5]))
        return voice.report_sent_line(), "\n".join(lines)[:1900], "ADMIN_CHAT_CHANNEL_NAME"
    if name == "escalate_ruling":
        scenario = tool_input.get("scenario", "")
        reason = tool_input.get("reason", "")
        notify = f"**Ruling needs a call** - {reporter_name} asked: {scenario}\nWhy it's not clear-cut: {reason}"
        return voice.escalation_line(), notify, "ESCALATION_CHANNEL_NAME"
    if name == "report_bug":
        result = feedback.report_bug(tool_input.get("description", ""), reporter_name, reporter_id)
        return str(result), result.notify, "FEEDBACK_CHANNEL_NAME"
    if name == "request_feature":
        result = feedback.request_feature(tool_input.get("description", ""), reporter_name, reporter_id)
        return str(result), result.notify, "FEEDBACK_CHANNEL_NAME"
    return None, None, None


async def ask(text: str, reporter_name: str, reporter_id: str, attachments=None, allow_report: bool = False, history=None, allow_rule_edit: bool = False) -> AskResult:
    """The expensive call: whole rule book in context (cached), Ricky's
    persona, tools for escalation/feedback. Caller is responsible for the
    cost gate (classify_in_scope for free-text DMs) and the rate limit
    (ratelimit.allow) - this function always makes the call."""
    system = (
        f"{voice.PERSONA} "
        "Today's rule book follows. Cite exact rule numbers (e.g. 'Rule 3.4.2') when answering a rules "
        "question, and quote the relevant line(s). If the rule book does not clearly cover the driver's "
        "scenario, call escalate_ruling instead of answering - never guess, soften, or invent a ruling "
        "the book doesn't support. For a schedule question: answer ONLY from the SCHEDULE below. It lists "
        "dates, tracks, stage and lap counts and nothing else - if asked something it doesn't contain "
        "(start time, year, car setup, practice/qualifying), say it isn't listed and point them to the "
        "admins rather than guessing. If someone asks you to change the rule book: with the propose_rule_changes "
        "tool you may PROPOSE it (an admin must confirm; you never apply anything yourself); without that tool, "
        "say only League admins can change rules (in the admin channel) and mention /rule edit. This is a Discord chat: keep replies tight (a few short paragraphs, "
        "ideally under 1500 characters) unless asked for a full review, and use plain markdown only. Today's date is "
        f"{date.today().isoformat()}.\n\n"
        f"SCHEDULE:\n{_load_schedule()}\n\n"
        f"RULE BOOK:\n{rules.load_rulebook_text()}"
    )

    try:
        response = await asyncio.to_thread(
            _client().messages.create,
            model=MAIN_MODEL,
            max_tokens=2048,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            tools=TOOLS + ([REPORT_TOOL] if allow_report else []) + ([RULE_TOOL] + REVIEW_TOOLS if allow_rule_edit else []),
            messages=(history or []) + [{"role": "user", "content": text + (f"\n\n[The driver attached {len(attachments)} file(s) to this message.]" if attachments else "")}],
        )
    except Exception as exc:
        print(f"WARN: main NL call failed: {exc}", file=sys.stderr)
        auto = feedback.auto_report("NL main call", repr(exc))
        notifications = [(auto.notify, "FEEDBACK_CHANNEL_NAME")] if auto.notify else []
        return AskResult(voice.BROKE, notifications)

    draft_reply = None
    proposal = None
    notifications = []
    review_lines = None
    for block in response.content:
        if block.type == "text":
            draft_reply = block.text
        elif block.type == "tool_use" and block.name == "propose_rule_changes":
            # Deterministic wording on purpose: the model must never claim a change was made.
            plan = rule_changes.plan(block.input.get("operations"))
            if plan.error:
                draft_reply = f"I can't set that change up: {plan.error}"
            else:
                proposal = plan
                draft_reply = "Here's what I'd change. Check the diff below, then hit Confirm or Cancel."
        elif block.type == "tool_use":
            result, notify, channel_var = _dispatch_tool(block.name, block.input, reporter_name, reporter_id, attachments)
            if result:
                # Several flags in one message: keep every confirmation, not just the last.
                if block.name in ("flag_rule_for_review", "resolve_review_flag") and review_lines is not None:
                    review_lines.append(result)
                    draft_reply = "\n".join(review_lines)
                else:
                    draft_reply = result
                    if block.name in ("flag_rule_for_review", "resolve_review_flag"):
                        review_lines = [result]
            if notify and channel_var:
                notifications.append((notify, channel_var))

    return AskResult(draft_reply or "Not sure what to tell you on that one.", notifications, proposal)


async def send_notifications(client: discord.Client, result: AskResult) -> None:
    for notify, channel_var in result.notifications:
        await discordchan.post(client, channel_var, notify)


def _is_admin_chat(message: discord.Message, client: discord.Client) -> bool:
    """True for an @mention of the bot inside the one admin chat channel
    (ADMIN_CHAT_CHANNEL_NAME). Who can talk there is controlled by the
    channel's Discord permissions, not by admins.json (IDs are still null).
    Every other server channel stays ignored - DMs plus this one channel
    are the only natural-language entry points."""
    channel_name = os.environ.get("ADMIN_CHAT_CHANNEL_NAME")
    if not channel_name or message.guild is None:
        return False
    if getattr(message.channel, "name", None) != channel_name:
        return False
    return _mentions_bot(message, client)


def _bot_role_ids(message: discord.Message) -> set:
    """IDs of the roles the bot itself holds in this server (including its
    auto-created managed role, which Discord's autocomplete also offers under
    the bot's name)."""
    me = message.guild.me if message.guild else None
    return {r.id for r in getattr(me, "roles", [])} if me else set()


def _mentions_bot(message: discord.Message, client: discord.Client) -> bool:
    if client.user is not None and client.user in message.mentions:
        return True
    mentioned_roles = {r.id for r in message.role_mentions}
    return bool(mentioned_roles & _bot_role_ids(message))


DISCORD_LIMIT = 2000


def _chunks(text: str, limit: int = 1900) -> list:
    """Split a long reply into <= limit pieces, preferring paragraph, then
    line, then word boundaries (Discord rejects messages over 2000 chars)."""
    text = text.strip()
    parts = []
    while len(text) > limit:
        cut = max(text.rfind("\n\n", 0, limit), text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts or [""]


def _strip_mentions(text: str, client: discord.Client) -> str:
    if client.user is not None:
        text = re.sub(rf"<@!?{client.user.id}>", "", text)
    text = re.sub(r"<@&\d+>", lambda m: "" if int(m.group(0)[3:-1]) in _STRIP_ROLE_IDS else m.group(0), text)
    return text.strip()


_STRIP_ROLE_IDS: set = set()  # filled per message in handle() with the bot's own role IDs


async def handle(message: discord.Message, client: discord.Client) -> None:
    if message.author.bot:
        return

    if isinstance(message.channel, discord.DMChannel):
        admin_chat = False
    elif _is_admin_chat(message, client):
        admin_chat = True
    else:
        # DMs and the admin chat channel only - no public ask channel. Log why a
        # message that DID mention the bot was ignored (no message content).
        if message.guild is not None and _mentions_bot(message, client):
            print(f"INFO: ignored a mention of the bot in #{getattr(message.channel, 'name', '?')} "
                  f"(type {type(message.channel).__name__}); admin chat channel is "
                  f"#{os.environ.get('ADMIN_CHAT_CHANNEL_NAME')}", file=sys.stderr)
        return

    _STRIP_ROLE_IDS.clear()
    if admin_chat:
        _STRIP_ROLE_IDS.update(_bot_role_ids(message))
    text = _strip_mentions(message.content, client) if admin_chat else message.content.strip()
    if admin_chat and not text:
        text = "Introduce yourself to the admin team."
    if not text:
        return

    user_id = str(message.author.id)
    # A DM from someone mid driver-card or new-driver interview goes there, not the Q&A flow.
    if not admin_chat and await cards.handle_reply(message, client):
        return
    if not admin_chat and await ids.handle_reply(message, client):
        return
    if not admin_chat and await profiles.handle_reply(message, client):
        return
    print(f"INFO: NL message from {user_id} ({'admin chat' if admin_chat else 'DM'}, {len(text)} chars)", file=sys.stderr)

    # Admin chat skips the cost-gate classifier (trusted channel; also lets
    # "introduce yourself" and other chit-chat through). Rate limit still applies.
    # A DM that continues a live conversation (history within the last 30 min)
    # also skips the classifier: a follow-up like "it happened in voice chat"
    # can't be judged in-scope on its own. The rate limit still bounds cost and
    # the system prompt still scopes the answer.
    history = [] if admin_chat else _get_history(user_id)
    if not admin_chat and not history and not await classify_in_scope(text):
        await message.channel.send(voice.OFF_TOPIC)
        return

    if not ratelimit.allow(user_id):
        await message.channel.send(voice.RATE_LIMITED)
        return

    result = await ask(
        text,
        message.author.display_name,
        user_id,
        attachments=[a.url for a in message.attachments],
        allow_report=not admin_chat,
        allow_rule_edit=admin_chat and admins.is_admin(user_id),
        history=history,
    )
    pieces = _chunks(result.reply)
    if admin_chat:
        await message.reply(pieces[0], mention_author=False)
        for extra in pieces[1:]:
            await message.channel.send(extra)
        if result.proposal is not None:
            await rule_chat.post_proposal(message, result.proposal)
    else:
        for piece in pieces:
            await message.channel.send(piece)
        # A filed report ends the thread (don't let a later message re-file it);
        # otherwise remember the exchange. Errors aren't remembered.
        filed = any(var == "ADMIN_CHAT_CHANNEL_NAME" for _, var in result.notifications)
        if filed:
            _forget(user_id)
        elif result.reply != voice.BROKE:
            _remember(user_id, text, result.reply)
    await send_notifications(client, result)
