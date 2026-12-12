"""Short follow-up for drivers who have a website page but no iRacing customer ID.

No AI call: Ricky sends a fixed message that says why he is asking, and only
grabs a reply that is basically just the number (or "skip"), so anything else a
driver DMs still reaches the normal Q&A. State lives in ids.json (gitignored).
"""
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Optional

import discord

from . import discordchan, site_client

STATE_PATH = Path(__file__).resolve().parent.parent / "ids.json"
TTL_SECONDS = 30 * 24 * 3600

WHY = ("Why I'm asking: it's how your race results and stats get matched to your driver page, even if names or car "
       "numbers change. Only league admins can see it - it is never shown on the website.")
HOW = "You'll find your Customer ID on your iRacing account/profile page."

_NUMBER = re.compile(r"^\D{0,25}?(\d{2,8})\D{0,10}$")
_SKIP = {"skip", "no", "no thanks", "pass"}


def message_for(name: str) -> str:
    return (f"Howdy {name}, Ricky Bobby here. One more thing for your driver page: what's your **iRacing Customer ID**? "
            f"{HOW}\n\n{WHY}\n\nJust reply with the number, or say **skip**.")


def parse_id(text: str) -> Optional[int]:
    """The ID if the message is basically just a number, else None."""
    match = _NUMBER.match(text.strip().replace(",", ""))
    return int(match.group(1)) if match and int(match.group(1)) > 0 else None


def _load() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _save(data: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def _update(user_id: str, **changes) -> None:
    data = _load()
    data.setdefault(user_id, {}).update(changes)
    _save(data)


def waiting(user_id: str) -> Optional[dict]:
    entry = _load().get(user_id)
    if entry and not entry.get("closed") and time.time() - entry["asked"] <= TTL_SECONDS:
        return entry
    return None


def asked(user_id: str) -> bool:
    """True if a bulk run should leave this driver alone (waiting, answered or declined)."""
    entry = _load().get(user_id)
    return bool(entry) and (bool(entry.get("closed")) or waiting(user_id) is not None)


async def start(user: discord.abc.User, name: str, car_number: int) -> tuple:
    """DM the question. Returns (sent, short status)."""
    if user.bot:
        return False, "that's a bot"
    try:
        await user.send(message_for(name))
    except discord.Forbidden:
        return False, "their DMs are closed"
    except discord.HTTPException as exc:
        print(f"WARN: ID DM to {user.id} failed: {exc!r}", file=sys.stderr)
        return False, "Discord rejected the DM"
    data = _load()
    data[str(user.id)] = {"name": name, "car_number": car_number, "asked": time.time()}
    _save(data)
    return True, "asked"


async def handle_reply(message: discord.Message, client: discord.Client) -> bool:
    """If this DM answers an ID question, handle it and return True."""
    user_id = str(message.author.id)
    entry = waiting(user_id)
    if entry is None:
        return False
    text = message.content.strip()
    if text.lower().rstrip(".!") in _SKIP:
        _update(user_id, closed="skipped")
        await message.channel.send("No problem. If you change your mind, just tell an admin.")
        return True
    cust_id = parse_id(text)
    if cust_id is None:
        return False
    try:
        await asyncio.to_thread(site_client.send_cust_id, entry["name"], entry["car_number"], cust_id)
    except site_client.SiteError as exc:
        await message.channel.send("I couldn't save that one - I've told the admins and they'll sort it out.")
        await discordchan.post(
            client, "FEEDBACK_CHANNEL_NAME",
            f"**iRacing ID for {entry['name']} #{entry['car_number']} was NOT saved:** {exc}\n"
            f"They sent: {cust_id}")
        return True
    _update(user_id, closed="saved")
    await message.channel.send(f"Got it - {cust_id} is on file (admins only). Thanks, driver!")
    return True
