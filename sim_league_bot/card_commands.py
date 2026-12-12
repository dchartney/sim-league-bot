"""/driver-card (one driver) and /driver-cards (every blank card on the website). Admin only."""
import asyncio
import os
from typing import Optional

import discord
from discord import app_commands

from . import admins, cards, ids, site_client


def _is_admin(interaction: discord.Interaction) -> bool:
    return admins.is_admin(str(interaction.user.id))


async def _plan(client: discord.Client) -> tuple:
    """(to_invite [(uid, name, number)], skipped [str]). Raises SiteError / LookupError."""
    blank = await asyncio.to_thread(site_client.blank_cards)
    who = await cards.roster(client)
    ready, skipped = [], []
    for driver in blank:
        number, name = driver["car_number"], driver["name"]
        uid = who.get(number)
        if uid is None:
            skipped.append(f"#{number} {name}: no single match in the signup list")
        elif cards.invited(uid):
            skipped.append(f"#{number} {name}: already invited (use /driver-card to restart)")
        else:
            ready.append((uid, name, number))
    return ready, skipped


async def _id_plan(client: discord.Client) -> tuple:
    """(to_ask [(uid, name, number)], skipped [str]). Raises SiteError / LookupError."""
    missing = await asyncio.to_thread(site_client.missing_ids)
    who = await cards.roster(client)
    ready, skipped = [], []
    for driver in missing:
        number, name = driver["car_number"], driver["name"]
        uid = who.get(number)
        if uid is None:
            skipped.append(f"#{number} {name}: no single match in the signup list")
        elif cards.live_session(uid) and not cards.live_session(uid).get("payload"):
            skipped.append(f"#{number} {name}: still in the card interview, which asks for it")
        elif ids.asked(uid):
            skipped.append(f"#{number} {name}: already asked")
        else:
            ready.append((uid, name, number))
    return ready, skipped


class _ConfirmInvites(discord.ui.View):
    def __init__(self, owner_id: int, ready: list, starter=None):
        super().__init__(timeout=600)
        self.owner_id = owner_id
        self.ready = ready
        self.starter = starter  # None = the card interview

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Send invites", style=discord.ButtonStyle.success)
    async def send(self, interaction: discord.Interaction, _button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content=f"Inviting {len(self.ready)} drivers...", view=None)
        sent, failed = 0, []
        for uid, name, number in self.ready:
            try:
                user = await interaction.client.fetch_user(int(uid))
                if self.starter:
                    ok, status = await self.starter(user, name, number)
                else:
                    ok, status = await cards.start(user, interaction.client, name, number)
            except discord.HTTPException:
                ok, status = False, "Discord couldn't find them"
            if ok:
                sent += 1
            else:
                failed.append(f"#{number} {name}: {status}")
            await asyncio.sleep(cards.INVITE_GAP_SECONDS)
        text = f"Invited {sent} of {len(self.ready)}." + ("\nNot sent:\n" + "\n".join(failed) if failed else "")
        await interaction.followup.send(text[:1900], ephemeral=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nobody was messaged.", view=None)


async def link_pages(client: discord.Client) -> tuple:
    """Send the website the Discord ID for every unlinked page the signup list names. (linked, skipped) lines."""
    missing = await asyncio.to_thread(site_client.missing_links)
    who = await cards.roster(client)
    linked, skipped = [], []
    for driver in missing:
        number, name = driver["car_number"], driver["name"]
        uid = who.get(number)
        if uid is None:
            skipped.append(f"#{number} {name}: no single match in the signup list")
            continue
        try:
            await asyncio.to_thread(site_client.send_link, name, number, uid)
        except site_client.SiteError as exc:
            skipped.append(f"#{number} {name}: {exc}")
        else:
            linked.append(f"#{number} {name} - <@{uid}>")
    return linked, skipped


def setup(tree: app_commands.CommandTree) -> None:
    @tree.command(name="driver-card", description="(Admin) DM one driver to fill out their website card")
    @app_commands.describe(member="Who Ricky should message", car_number="The car number on their website page")
    async def one(interaction: discord.Interaction, member: discord.Member, car_number: Optional[int] = None):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only an admin can do that.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            blank = await asyncio.to_thread(site_client.blank_cards)
            if car_number is None:
                mine = [n for n, uid in (await cards.roster(interaction.client)).items() if uid == str(member.id)]
                car_number = mine[0] if len(mine) == 1 else None
        except (site_client.SiteError, LookupError) as exc:
            await interaction.followup.send(f"Can't do that: {exc}", ephemeral=True)
            return
        page = next((d for d in blank if d["car_number"] == car_number), None)
        if page is None:
            await interaction.followup.send(
                "No blank card for that driver. Give the car_number of a page that only has a name and number.",
                ephemeral=True)
            return
        ok, status = await cards.start(member, interaction.client, page["name"], car_number)
        await interaction.followup.send(f"{page['name']} #{car_number}: {status}.", ephemeral=True)

    @tree.command(name="driver-cards", description="(Admin) Invite every driver whose website card is blank")
    async def every(interaction: discord.Interaction):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only an admin can do that.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            ready, skipped = await _plan(interaction.client)
        except (site_client.SiteError, LookupError) as exc:
            await interaction.followup.send(f"Can't do that: {exc}", ephemeral=True)
            return
        lines = [f"**{len(ready)} drivers would get a DM** (website: {os.environ.get('SITE_URL') or site_client.DEFAULT_SITE_URL})"]
        lines += [f"#{number} {name} - <@{uid}>" for uid, name, number in ready]
        if skipped:
            lines += ["", f"Skipped ({len(skipped)}):", *skipped]
        options = {"view": _ConfirmInvites(interaction.user.id, ready)} if ready else {}
        await interaction.followup.send("\n".join(lines)[:1900], ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none(), **options)

    @tree.command(name="driver-ids", description="(Admin) Ask drivers who have no iRacing Customer ID on their page")
    async def missing(interaction: discord.Interaction):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only an admin can do that.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            ready, skipped = await _id_plan(interaction.client)
        except (site_client.SiteError, LookupError) as exc:
            await interaction.followup.send(f"Can't do that: {exc}", ephemeral=True)
            return
        lines = [f"**{len(ready)} drivers would get a DM asking for their iRacing Customer ID**"]
        lines += [f"#{number} {name} - <@{uid}>" for uid, name, number in ready]
        if skipped:
            lines += ["", f"Skipped ({len(skipped)}):", *skipped]
        options = {"view": _ConfirmInvites(interaction.user.id, ready, ids.start)} if ready else {}
        await interaction.followup.send("\n".join(lines)[:1900], ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none(), **options)

    @tree.command(name="driver-links", description="(Admin) Link website driver pages to Discord accounts from the signup list")
    async def link(interaction: discord.Interaction):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only an admin can do that.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            linked, skipped = await link_pages(interaction.client)
        except (site_client.SiteError, LookupError) as exc:
            await interaction.followup.send(f"Can't do that: {exc}", ephemeral=True)
            return
        lines = [f"**Linked {len(linked)} driver pages** (nobody was messaged)", *linked]
        if skipped:
            lines += ["", f"Not linked ({len(skipped)}):", *skipped]
        await interaction.followup.send("\n".join(lines)[:1900], ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())
