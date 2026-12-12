"""Driver-card interviews for drivers who already have a (blank) page on the website.

An admin starts them (/driver-card for one driver, /driver-cards for every blank
card). Ricky DMs the driver, asks for the card details plus the fun Q&A, then
shows a preview. Only when the DRIVER presses "Send to admins" does the profile
go to the website, and only as a draft: an admin still has to click Publish.

Name and car number come from the website page, never from the interview, so
there is no number claiming and no nickname change here (that is profiles.py,
for new members). State lives in cards.json (gitignored). Every save re-reads
the file and replaces just one driver's entry, because many interviews run at
once.
"""
import asyncio
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Optional

import discord

from . import discordchan, numbers, profiles, site_client, voice

STATE_PATH = Path(__file__).resolve().parent.parent / "cards.json"
SESSION_TTL_SECONDS = 14 * 24 * 3600
MAX_DRIVER_REPLIES = 30
INVITE_GAP_SECONDS = 2.0  # pause between DMs in a bulk run

# Field name -> longest value the website accepts.
ABOUT_LIMITS = {"hometown": 80, "sim_racing_since": 40, "favorite_track": 80, "favorite_car": 80,
                "racing_hero": 80, "bio": 600}
RIG_LIMITS = {"wheel_base": 80, "wheel_rim": 80, "pedals": 80, "shifter": 80, "handbrake": 80}
DISPLAYS = {"single": "Single monitor", "triples": "Triples", "ultrawide": "Ultrawide", "vr": "VR"}
LABELS = {"hometown": "Hometown", "sim_racing_since": "Sim racing since", "favorite_track": "Favorite track",
          "favorite_car": "Favorite car", "racing_hero": "Racing hero", "bio": "Bio", "wheel_base": "Wheel base",
          "wheel_rim": "Wheel", "pedals": "Pedals", "shifter": "Shifter", "handbrake": "Handbrake"}
MAX_QA = 8

SYSTEM = (
    f"{voice.PERSONA}\n\n"
    "RIGHT NOW your job is different: you are helping an SCSRA driver, already signed up, fill out their driver "
    "card for the league website, in DMs. Keep the swagger friendly - never mean, never about rules or penalties.\n"
    "How to run it:\n"
    "- Your first message: greet them by name, say you're Ricky Bobby and their driver card on the SCSRA website "
    "is empty, say a few quick questions will fill it, that what they share will be on the public website after an "
    "admin reviews it, that they can pass on any question or say 'skip' to stop, and ask your first question.\n"
    "- Ask ONE or TWO questions at a time and react briefly to the answers. Do not ask for their name, car number, "
    "iRating or how they found the league.\n"
    "- Early on, ask for their iRacing Customer ID (the number on their iRacing account/profile page) and ALWAYS say "
    "why: it is how their race results and stats get matched to their driver page, only league admins can see it, and "
    "it is never shown on the website. It is optional. Pass it to finish_card as iracing_cust_id, digits only.\n"
    "- Card details to cover: hometown (town and state or country only); what year they started sim racing; "
    "favorite track; favorite car; racing hero.\n"
    "- Rig: wheel base, wheel, pedals, shifter, handbrake, and display (single monitor, triples, ultrawide or VR). "
    "Group these so it takes one or two messages.\n"
    "- Then a few fun Q&A questions (at most 8 in total), for example how they got into racing, real-life racing "
    "background, proudest or most painful moment on track, why they race in the SCSRA, a fun fact off the track.\n"
    "- Never ask for contact info, address, age, employer or anything private. If they volunteer something "
    "sensitive, leave it out.\n"
    "- When you have enough (or they say they're done), call finish_card. Use their words, tidied; invent nothing; "
    "leave a field out if they passed on it. The optional bio is two or three sentences built only from their "
    "answers. The bot then shows them a preview, so do not repeat the answers yourself.\n"
    "- If they ask for a change after the preview, call finish_card again with everything, corrected.\n"
    "- If they say skip / no thanks / not interested, call skip_card and reply with a short, gracious line.\n"
    "- Plain text only, keep every message short (under 600 characters)."
)

_TEXT = {"type": "string"}
TOOLS = [
    {
        "name": "finish_card",
        "description": "Call when the card questions are done (or again after a correction). Shows the driver a preview.",
        "input_schema": {
            "type": "object",
            "properties": {
                **{key: _TEXT for key in (*ABOUT_LIMITS, *RIG_LIMITS)},
                "display": {"type": "string", "enum": list(DISPLAYS)},
                "iracing_cust_id": _TEXT,
                "qa": {"type": "array", "maxItems": MAX_QA, "items": {
                    "type": "object", "properties": {"question": _TEXT, "answer": _TEXT},
                    "required": ["question", "answer"]}},
            },
        },
    },
    {
        "name": "skip_card",
        "description": "Call when the driver declines or asks to stop.",
        "input_schema": {"type": "object", "properties": {}},
    },
]

_locks: dict = defaultdict(asyncio.Lock)  # one turn at a time per driver


# ---- persistence -----------------------------------------------------------

def _load() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        data = {}
    data.setdefault("sessions", {})
    data.setdefault("done", {})
    return data


def _save(data: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def _put(user_id: str, session: dict) -> None:
    data = _load()
    data["sessions"][user_id] = session
    data["done"].pop(user_id, None)
    _save(data)


def _close(user_id: str, outcome: dict) -> None:
    data = _load()
    data["sessions"].pop(user_id, None)
    data["done"][user_id] = {**outcome, "finished": time.time()}
    _save(data)


def live_session(user_id: str) -> Optional[dict]:
    session = _load()["sessions"].get(user_id)
    if session and time.time() - session["last"] > SESSION_TTL_SECONDS:
        return None
    return session


def invited(user_id: str) -> bool:
    """True if a bulk run should leave this driver alone (in progress, sent or declined)."""
    return live_session(user_id) is not None or user_id in _load()["done"]


# ---- who is who ------------------------------------------------------------

async def roster(client: discord.Client) -> dict:
    """{car number: Discord user id} from mentions in the signup list. Ambiguous numbers are left out."""
    return numbers.roster_from_lines(await numbers.signup_lines(client))


# ---- payload + preview -----------------------------------------------------

def _clip(value, limit: int) -> str:
    return value.strip()[:limit].strip() if isinstance(value, str) else ""


def build_payload(name: str, car_number: int, fields: dict) -> dict:
    """Exactly what the website accepts; anything else the model sent is dropped."""
    payload = {"name": name, "car_number": car_number}
    for key, limit in ABOUT_LIMITS.items():
        if value := _clip(fields.get(key), limit):
            payload[key] = value
    rig = {key: value for key, limit in RIG_LIMITS.items() if (value := _clip(fields.get(key), limit))}
    if rig:
        payload["rig"] = rig
    if fields.get("display") in DISPLAYS:
        payload["display"] = fields["display"]
    digits = str(fields.get("iracing_cust_id") or "").strip()
    if digits.isascii() and digits.isdigit() and 0 < int(digits) < 2**31:
        payload["iracing_cust_id"] = int(digits)
    qa = []
    for item in fields.get("qa") or []:
        if isinstance(item, dict):
            question, answer = _clip(item.get("question"), 150), _clip(item.get("answer"), 500)
            if question and answer:
                qa.append({"question": question, "answer": answer})
    if qa:
        payload["qa"] = qa[:MAX_QA]
    return payload


def has_content(payload: dict) -> bool:
    return bool(set(payload) - {"name", "car_number"})


def preview_chunks(payload: dict) -> list:
    lines = [f"**Your driver card: {payload['name']} #{payload['car_number']}**"]
    values = {**payload, **payload.get("rig", {})}
    lines += [f"**{label}:** {values[key]}" for key, label in LABELS.items() if key in values]
    if "display" in payload:
        lines.append(f"**Display:** {DISPLAYS[payload['display']]}")
    if "iracing_cust_id" in payload:
        lines.append(f"**iRacing Customer ID:** {payload['iracing_cust_id']} (admins only, never on the website)")
    for item in payload.get("qa", []):
        lines += ["", f"**Q:** {item['question']}", f"**A:** {item['answer']}"]
    lines += ["", "Look right? Press **Send to admins**. To change something, just tell me."]
    chunks, current = [], ""
    for line in "\n".join(lines).split("\n"):
        if current and len(current) + len(line) + 1 > 1900:
            chunks.append(current)
            current = ""
        current += line + "\n"
    chunks.append(current)
    return chunks


class CardButton(discord.ui.DynamicItem[discord.ui.Button], template=r"scsra-card:(?P<action>send|stop):(?P<uid>\d+)"):
    """Persistent buttons under a card preview (survive restarts)."""

    def __init__(self, action: str, uid: str):
        send = action == "send"
        super().__init__(discord.ui.Button(
            label="Send to admins" if send else "Don't send",
            style=discord.ButtonStyle.success if send else discord.ButtonStyle.danger,
            custom_id=f"scsra-card:{action}:{uid}"))
        self.action = action
        self.uid = uid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["uid"])

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return str(interaction.user.id) == self.uid

    async def callback(self, interaction: discord.Interaction) -> None:
        async with _locks[self.uid]:
            session = live_session(self.uid)
            if not session or not session.get("payload"):
                await interaction.response.send_message("Nothing waiting to be sent.")
                return
            if self.action == "stop":
                _close(self.uid, {"skipped": True, "name": session["name"]})
                await interaction.response.edit_message(view=None)
                await interaction.followup.send("No problem - nothing was sent.")
                return
            await interaction.response.defer()
            payload = session["payload"]
            try:
                link, warning = await asyncio.to_thread(site_client.send_card, payload)
            except site_client.SiteError as exc:
                await interaction.followup.send(
                    "I couldn't get it to the website just now. Your answers are saved - "
                    "the admins have been told, and you can press the button again later.")
                await discordchan.post(
                    interaction.client, "FEEDBACK_CHANNEL_NAME",
                    f"**Driver card for {payload['name']} #{payload['car_number']} was NOT sent:** {exc}")
                return
            _close(self.uid, {"sent": True, "name": session["name"], "payload": payload})
            await interaction.message.edit(view=None)
            await interaction.followup.send("Sent! An admin will look it over and publish it. Thanks, driver!")
            await discordchan.post(
                interaction.client, "PROFILE_CHANNEL_NAME",
                f"**Driver card ready for review: {payload['name']} #{payload['car_number']}**\n<{link}>"
                + (f"\nNote: {warning}" if warning else ""))


# ---- turn handling ---------------------------------------------------------

async def _turn(session: dict):
    return await asyncio.to_thread(
        profiles._client().messages.create,
        model=profiles.PROFILE_MODEL,
        max_tokens=2048,
        system=SYSTEM + f"\n\nThe driver's name is: {session['name']}.",
        tools=TOOLS,
        messages=session["messages"],
    )


async def _run_turn(user_id: str, session: dict, channel) -> None:
    try:
        response = await _turn(session)
    except Exception as exc:
        print(f"WARN: card turn failed for {user_id}: {exc!r}", file=sys.stderr)
        await channel.send(voice.BROKE)  # the failed message was never saved, so they can just resend it
        return

    reply, tool = profiles._split(response)

    if tool is not None and tool.name == "skip_card":
        _close(user_id, {"skipped": True, "name": session["name"]})
        await channel.send(reply or "No sweat, friend. If you change your mind, just holler at an admin.")
        return

    if tool is not None and tool.name == "finish_card":
        payload = build_payload(session["name"], session["car_number"], tool.input or {})
        if has_content(payload):
            session["payload"] = payload
            session["messages"].append(
                {"role": "assistant", "content": "[I showed the driver a preview of their card with Send buttons.]"})
            _put(user_id, session)
            if reply:
                await channel.send(reply[:1900])
            chunks = preview_chunks(payload)
            for i, chunk in enumerate(chunks):
                view = None
                if i == len(chunks) - 1:
                    view = discord.ui.View(timeout=None)
                    view.add_item(CardButton("send", user_id))
                    view.add_item(CardButton("stop", user_id))
                await channel.send(chunk, view=view, allowed_mentions=discord.AllowedMentions.none())
            return
        reply = reply or "I don't have anything for the card yet. Where do you call home?"

    reply = reply or "Go on, I'm listening."
    session["messages"].append({"role": "assistant", "content": reply})
    _put(user_id, session)
    await channel.send(reply[:1900])


# ---- public API ------------------------------------------------------------

async def start(user: discord.abc.User, client: discord.Client, name: str, car_number: int) -> tuple:
    """DM a driver the opening question. Returns (started, short status)."""
    if user.bot:
        return False, "that's a bot"
    user_id = str(user.id)
    if profiles._live_session(profiles._load(), user_id):
        return False, "still in the new-member interview"
    session = {
        "name": name, "car_number": car_number, "started": time.time(), "last": time.time(), "replies": 0,
        "messages": [{"role": "user", "content": "[Send your opening message.]"}],
    }
    try:
        text, _ = profiles._split(await _turn(session))
    except Exception as exc:
        print(f"WARN: card opener failed for {user_id}: {exc!r}", file=sys.stderr)
        return False, "couldn't write the opening message"
    if not text:
        return False, "the model returned no opening message"
    try:
        await user.send(text[:1900])
    except discord.Forbidden:
        return False, "their DMs are closed"
    except discord.HTTPException as exc:
        print(f"WARN: card DM to {user_id} failed: {exc!r}", file=sys.stderr)
        return False, "Discord rejected the DM"
    session["messages"].append({"role": "assistant", "content": text})
    _put(user_id, session)
    print(f"INFO: card interview started for {user_id} (#{car_number})", file=sys.stderr)
    return True, "invited"


async def handle_reply(message: discord.Message, client: discord.Client) -> bool:
    """If this DM is part of a live card interview, handle it and return True."""
    user_id = str(message.author.id)
    if live_session(user_id) is None:
        return False
    text = message.content.strip()
    if not text:
        return True
    async with _locks[user_id]:
        session = live_session(user_id)
        if session is None:
            return False
        session["replies"] += 1
        session["last"] = time.time()
        if session["replies"] > MAX_DRIVER_REPLIES:
            await message.channel.send("We've covered plenty. Use the buttons on your preview, or ask an admin.")
            return True
        if session["replies"] == MAX_DRIVER_REPLIES:
            text += "\n\n[System: length limit reached - call finish_card now with what you have.]"
        session["messages"].append({"role": "user", "content": text})
        await _run_turn(user_id, session, message.channel)
    return True
