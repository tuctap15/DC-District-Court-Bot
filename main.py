# court_staged.py
# Discord Court Bot — staged flow + evidence buttons
# Requires: discord.py >= 2.3.2
# Run: set TOKEN then `python court_staged.py`

import os
import asyncio
import hashlib
import sqlite3
from typing import Optional, List

import discord
from discord import app_commands
from discord.ext import commands

INTENTS = discord.Intents.default()
INTENTS.guilds = True
INTENTS.members = True
INTENTS.message_content = False

DB = "court.db"


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as c:
        c.executescript(
            """
CREATE TABLE IF NOT EXISTS cases(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  guild_id INTEGER, created_by INTEGER, accused_id INTEGER,
  type TEXT, reason TEXT, state TEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  linked_case_id INTEGER,
  evidence_deadline DATETIME,
  vote_deadline DATETIME,
  channel_id INTEGER
);
CREATE TABLE IF NOT EXISTS participants(
  case_id INTEGER, role TEXT, user_id INTEGER
);
CREATE TABLE IF NOT EXISTS evidence(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER, submitted_by INTEGER,
  kind TEXT, url TEXT, sha256 TEXT, summary TEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS votes(
  case_id INTEGER, juror_id INTEGER, decision TEXT, sanction TEXT, notes TEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS config(
  guild_id INTEGER PRIMARY KEY,
  case_category_id INTEGER,
  court_log_channel_id INTEGER,
  verdicts_channel_id INTEGER,
  court_admin_role_id INTEGER,
  clerk_role_id INTEGER,
  evidence_hours INTEGER DEFAULT 24,
  vote_hours INTEGER DEFAULT 12,
  retention_days INTEGER DEFAULT 90,
  auto_enforce INTEGER DEFAULT 0
);
"""
        )


class EvidenceModal(discord.ui.Modal, title="Add Evidence"):
    def __init__(self, court_cog: "Court", case_id: int, submitter_role: str):
        super().__init__(custom_id=f"ev_modal_{case_id}_{submitter_role}")
        self.court = court_cog
        self.case_id = case_id
        self.submitter_role = submitter_role
        self.summary = discord.ui.TextInput(label="Summary", style=discord.TextStyle.paragraph, max_length=500)
        self.link = discord.ui.TextInput(label="Optional link (https://...)", required=False, max_length=300)
        self.add_item(self.summary)
        self.add_item(self.link)

    async def on_submit(self, interaction: discord.Interaction):
        # Permission: only prosecutor/defendant may use their button
        with db() as c:
            parties = c.execute("SELECT role, user_id FROM participants WHERE case_id=?", (self.case_id,)).fetchall()
            rolemap = {r["role"]: r["user_id"] for r in parties}
        required_id = rolemap.get(self.submitter_role)
        if required_id != interaction.user.id:
            return await interaction.response.send_message("This button is only for the assigned party.", ephemeral=True)

        # Check case phase
        with db() as c:
            row = c.execute("SELECT state, evidence_deadline, channel_id FROM cases WHERE id=?", (self.case_id,)).fetchone()
            if not row:
                return await interaction.response.send_message("Case not found.", ephemeral=True)
            if row["state"] != "EVIDENCE":
                return await interaction.response.send_message("Evidence phase is closed.", ephemeral=True)
            late = c.execute(
                "SELECT CASE WHEN datetime('now') > evidence_deadline THEN 1 ELSE 0 END AS late FROM cases WHERE id=?",
                (self.case_id,)
            ).fetchone()["late"]
        if late:
            return await interaction.response.send_message("The evidence window has closed.", ephemeral=True)

        # Save evidence
        kind, url, sha = "link" if self.link.value else "text", self.link.value.strip(), ""
        with db() as c:
            c.execute("INSERT INTO evidence(case_id, submitted_by, kind, url, sha256, summary) VALUES(?,?,?,?,?,?)",
                      (self.case_id, interaction.user.id, kind, url, sha, str(self.summary.value)))

        # Post card
        ch = interaction.guild.get_channel(row["channel_id"]) if row["channel_id"] else None
        if ch:
            embed = discord.Embed(title=f"Evidence added • Case #{self.case_id}", description=str(self.summary.value))
            embed.add_field(name="Submitted by", value=interaction.user.mention, inline=True)
            embed.add_field(name="Party", value=self.submitter_role.capitalize(), inline=True)
            embed.add_field(name="Type", value=kind, inline=True)
            if url:
                embed.add_field(name="Link", value=url, inline=False)
            try:
                await ch.send(embed=embed)
            except discord.Forbidden:
                pass

        await interaction.response.send_message("Evidence recorded.", ephemeral=True)


class EvidenceView(discord.ui.View):
    def __init__(self, court_cog: "Court", case_id: int):
        super().__init__(timeout=None)  # live as long as the bot runs
        self.court = court_cog
        self.case_id = case_id

    @discord.ui.button(label="Add Prosecution Evidence", style=discord.ButtonStyle.primary, custom_id="ev_btn_pros")
    async def pros_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(EvidenceModal(self.court, self.case_id, "prosecutor"))

    @discord.ui.button(label="Add Defense Evidence", style=discord.ButtonStyle.secondary, custom_id="ev_btn_def")
    async def def_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(EvidenceModal(self.court, self.case_id, "defendant"))


class Court(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ---------- helpers ----------

    async def get_cfg(self, guild_id: int):
        with db() as c:
            row = c.execute("SELECT * FROM config WHERE guild_id=?", (guild_id,)).fetchone()
        return row

    def is_admin(self, member: discord.Member, cfg_row) -> bool:
        if member.guild_permissions.manage_guild:
            return True
        rid = cfg_row["court_admin_role_id"] if cfg_row else None
        return bool(rid and discord.utils.get(member.roles, id=rid))

    @staticmethod
    async def safe_dm(user: discord.abc.User, content: Optional[str] = None, embed: Optional[discord.Embed] = None):
        try:
            await user.send(content=content, embed=embed)
        except Exception:
            pass

    @staticmethod
    def get_parties(case_id: int):
        with db() as c:
            rows = c.execute(
                "SELECT role, user_id FROM participants WHERE case_id=? AND role IN ('prosecutor','defendant')",
                (case_id,),
            ).fetchall()
        roles = {r["role"]: r["user_id"] for r in rows}
        return roles.get("prosecutor"), roles.get("defendant")

    async def ensure_case_channel(self, guild: discord.Guild, case_id: int, title: str, parties_ids: List[int]):
        cfg = await self.get_cfg(guild.id)
        category = guild.get_channel(cfg["case_category_id"]) if (cfg and cfg["case_category_id"]) else None

        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
        # Always grant the bot full access
        bot_member = guild.me
        if bot_member:
            overwrites[bot_member] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True,
                attach_files=True, embed_links=True, manage_channels=True
            )
        # Staff
        if cfg and cfg["court_admin_role_id"]:
            ra = guild.get_role(cfg["court_admin_role_id"])
            if ra:
                overwrites[ra] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        if cfg and cfg["clerk_role_id"]:
            rc = guild.get_role(cfg["clerk_role_id"])
            if rc:
                overwrites[rc] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        # Parties
        party_perms = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True
        )
        for uid in parties_ids:
            m = guild.get_member(uid)
            if m:
                overwrites[m] = party_perms

        name = f"court-case-{case_id}"
        ch = await guild.create_text_channel(name=name, category=category, overwrites=overwrites, topic=title[:100])
        with db() as c:
            c.execute("UPDATE cases SET channel_id=? WHERE id=?", (ch.id, case_id))
        return ch

    async def grant_panel_access(self, guild: discord.Guild, case_id: int, judge_id: int, juror_ids: List[int]):
        with db() as c:
            row = c.execute("SELECT channel_id FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row or not row["channel_id"]:
            return
        ch = guild.get_channel(row["channel_id"])
        if not ch:
            return
        # Ensure we can manage
        bot_member = guild.me
        try:
            await ch.set_permissions(bot_member, overwrite=discord.PermissionOverwrite(manage_channels=True, view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True))
        except discord.Forbidden:
            try:
                await ch.send("⚠️ I need **Manage Channels** here to add Judge/Jurors. Please allow it and re-run `/court_assign`.")
            except Exception:
                pass
            return

        panel_perms = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True
        )
        try:
            judge = guild.get_member(judge_id)
            if judge:
                await ch.set_permissions(judge, overwrite=panel_perms)
            for jid in juror_ids:
                m = guild.get_member(jid)
                if m:
                    await ch.set_permissions(m, overwrite=panel_perms)
        except discord.Forbidden:
            try:
                await ch.send("⚠️ Couldn't set panel permissions (Missing Permissions). Check the category sync and my role permissions.")
            except Exception:
                pass

    # ---------- commands ----------

    @app_commands.command(name="court_config", description="Configure Discord Court for this server.")
    async def court_config(
        self,
        interaction: discord.Interaction,
        case_category: Optional[discord.CategoryChannel] = None,
        court_log: Optional[discord.TextChannel] = None,
        verdicts: Optional[discord.TextChannel] = None,
        court_admin_role: Optional[discord.Role] = None,
        clerk_role: Optional[discord.Role] = None,
        evidence_hours: Optional[int] = None,
        vote_hours: Optional[int] = None,
        retention_days: Optional[int] = None,
        auto_enforce: Optional[bool] = None,
    ):
        cfg = await self.get_cfg(interaction.guild_id)
        if not (interaction.user.guild_permissions.manage_guild or (cfg and self.is_admin(interaction.user, cfg))):
            return await interaction.response.send_message("You lack permission.", ephemeral=True)

        with db() as c:
            if not cfg:
                c.execute("INSERT INTO config(guild_id) VALUES(?)", (interaction.guild_id,))
            c.execute(
                """
            UPDATE config SET
              case_category_id=COALESCE(?,case_category_id),
              court_log_channel_id=COALESCE(?,court_log_channel_id),
              verdicts_channel_id=COALESCE(?,verdicts_channel_id),
              court_admin_role_id=COALESCE(?,court_admin_role_id),
              clerk_role_id=COALESCE(?,clerk_role_id),
              evidence_hours=COALESCE(?,evidence_hours),
              vote_hours=COALESCE(?,vote_hours),
              retention_days=COALESCE(?,retention_days),
              auto_enforce=COALESCE(?,auto_enforce)
            WHERE guild_id=?
            """,
                (
                    case_category.id if case_category else None,
                    court_log.id if court_log else None,
                    verdicts.id if verdicts else None,
                    court_admin_role.id if court_admin_role else None,
                    clerk_role.id if clerk_role else None,
                    evidence_hours,
                    vote_hours,
                    retention_days,
                    1 if auto_enforce else (0 if auto_enforce is not None else None),
                    interaction.guild_id,
                ),
            )

        await interaction.response.send_message("Court config updated.", ephemeral=True)

    @app_commands.command(name="court_report", description="Open a court case (text-only).")
    async def court_report(
        self,
        interaction: discord.Interaction,
        prosecutor: discord.Member,
        defendant: discord.Member,
        reason: str,
    ):
        if prosecutor.id == defendant.id:
            return await interaction.response.send_message("Prosecutor and Defendant cannot be the same user.", ephemeral=True)

        cfg = await self.get_cfg(interaction.guild_id)
        ev_hours = cfg["evidence_hours"] if cfg else 24
        with db() as c:
            cur = c.execute(
                "INSERT INTO cases(guild_id, created_by, accused_id, type, reason, state, evidence_deadline) "
                "VALUES(?,?,?,?,?,?, datetime('now', ? || ' hours'))",
                (interaction.guild_id, interaction.user.id, defendant.id, "report", reason, "EVIDENCE", ev_hours),
            )
            case_id = cur.lastrowid
            c.execute("INSERT INTO participants(case_id, role, user_id) VALUES(?,?,?)", (case_id, "prosecutor", prosecutor.id))
            c.execute("INSERT INTO participants(case_id, role, user_id) VALUES(?,?,?)", (case_id, "defendant", defendant.id))

        ch = await self.ensure_case_channel(interaction.guild, case_id, f"Case #{case_id}: {reason}", [prosecutor.id, defendant.id])

        with db() as c:
            dl = c.execute("SELECT evidence_deadline FROM cases WHERE id=?", (case_id,)).fetchone()["evidence_deadline"]

        # Post Evidence buttons
        await ch.send("**Evidence Phase** — parties can add evidence using the buttons below.",
                      view=EvidenceView(self, case_id))

        embed = discord.Embed(title=f"Case #{case_id} opened • Evidence phase", description=reason)
        embed.add_field(name="Prosecutor", value=prosecutor.mention, inline=True)
        embed.add_field(name="Defendant", value=defendant.mention, inline=True)
        embed.set_footer(text=f"Evidence deadline: {dl} UTC")
        await ch.send(embed=embed)
        await interaction.response.send_message(f"Case #{case_id} opened. Private channel: {ch.mention}", ephemeral=True)

        await self.safe_dm(prosecutor, f"You are Prosecutor in Case #{case_id}. Evidence phase started. Channel: {ch.mention}")
        await self.safe_dm(defendant, f"You are Defendant in Case #{case_id}. You may submit evidence until the deadline. Channel: {ch.mention}")

    @app_commands.command(name="court_controls", description="Re-post the evidence buttons in the case channel.")
    async def court_controls(self, interaction: discord.Interaction, case_id: int):
        with db() as c:
            row = c.execute("SELECT state, channel_id FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return await interaction.response.send_message("Case not found.", ephemeral=True)
        ch = interaction.guild.get_channel(row["channel_id"]) if row["channel_id"] else None
        if not ch:
            return await interaction.response.send_message("Case channel missing.", ephemeral=True)
        await ch.send("**Evidence Phase controls**", view=EvidenceView(self, case_id))
        await interaction.response.send_message("Controls posted.", ephemeral=True)

    @app_commands.command(name="court_next", description="Advance the case to the next stage.")
    async def court_next(self, interaction: discord.Interaction, case_id: int):
        cfg = await self.get_cfg(interaction.guild_id)
        # Only Court Admin or assigned Judge may advance
        ok = False
        if self.is_admin(interaction.user, cfg):
            ok = True
        else:
            with db() as c:
                is_judge = c.execute("SELECT 1 FROM participants WHERE case_id=? AND role='judge' AND user_id=?",
                                     (case_id, interaction.user.id)).fetchone()
                ok = bool(is_judge)
        if not ok:
            return await interaction.response.send_message("Only Court Admin or the assigned Judge can advance stages.", ephemeral=True)

        with db() as c:
            case = c.execute("SELECT state, channel_id FROM cases WHERE id=?", (case_id,)).fetchone()
        if not case:
            return await interaction.response.send_message("Case not found.", ephemeral=True)

        ch = interaction.guild.get_channel(case["channel_id"]) if case["channel_id"] else None
        state = case["state"]

        if state == "EVIDENCE":
            # Move to PROSECUTION (opening statement)
            with db() as c:
                c.execute("UPDATE cases SET state='PROSECUTION' WHERE id=?", (case_id,))
            if ch:
                await ch.send("🗣️ **Prosecution Section** — The prosecutor now explains their case.\n"
                              "Please post your opening statement. When done, the Judge can run `/court_next`.")
            return await interaction.response.send_message("Advanced to PROSECUTION section.", ephemeral=True)

        if state == "PROSECUTION":
            # Move to QUESTIONING
            with db() as c:
                c.execute("UPDATE cases SET state='QUESTIONING' WHERE id=?", (case_id,))
            if ch:
                await ch.send("❓ **Questioning Section** — Judge and Jurors may ask the Defendant questions.\n"
                              "Keep it concise and respectful. When finished, run `/court_next` to proceed to voting.")
            return await interaction.response.send_message("Advanced to QUESTIONING section.", ephemeral=True)

        if state == "QUESTIONING":
            # Move to DELIBERATION (juror voting)
            vote_hours = (await self.get_cfg(interaction.guild_id))["vote_hours"] if await self.get_cfg(interaction.guild_id) else 12
            with db() as c:
                c.execute("UPDATE cases SET state='DELIBERATION', vote_deadline=datetime('now', ? || ' hours') WHERE id=?",
                          (vote_hours, case_id))
                row = c.execute("SELECT vote_deadline FROM cases WHERE id=?", (case_id,)).fetchone()
            if ch:
                await ch.send(f"🗳️ **Deliberation** — Jurors may now vote until **{row['vote_deadline']} UTC**.\n"
                              "Use `/court_vote` to cast your decision.")
            return await interaction.response.send_message("Advanced to DELIBERATION (voting) section.", ephemeral=True)

        if state == "DELIBERATION":
            return await interaction.response.send_message(
                "Already in DELIBERATION. When votes are in, use `/court_publish` to post the verdict.", ephemeral=True
            )

        if state == "VERDICT":
            return await interaction.response.send_message("Case already concluded (VERDICT).", ephemeral=True)

        # Fallback: if an unknown state, move to EVIDENCE
        with db() as c:
            c.execute("UPDATE cases SET state='EVIDENCE' WHERE id=?", (case_id,))
        await interaction.response.send_message("State corrected to EVIDENCE.", ephemeral=True)

    @app_commands.command(name="court_evidence", description="Add evidence (also available via buttons).")
    async def court_evidence(self, interaction: discord.Interaction, case_id: int, summary: str,
                             file: Optional[discord.Attachment]=None, link: Optional[str]=None):
        with db() as c:
            row = c.execute("SELECT state, evidence_deadline, channel_id FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return await interaction.response.send_message("Case not found.", ephemeral=True)
        if row["state"] != "EVIDENCE":
            return await interaction.response.send_message("Evidence phase is closed.", ephemeral=True)
        with db() as c:
            late = c.execute("SELECT CASE WHEN datetime('now') > evidence_deadline THEN 1 ELSE 0 END AS late FROM cases WHERE id=?", (case_id,)).fetchone()["late"]
        if late:
            return await interaction.response.send_message("The evidence window has closed.", ephemeral=True)

        kind, url, sha = "text", "", ""
        if file:
            data = await file.read()
            sha = hashlib.sha256(data).hexdigest()
            kind, url = "file", file.url
        elif link:
            kind, url = "link", link

        with db() as c:
            c.execute("INSERT INTO evidence(case_id, submitted_by, kind, url, sha256, summary) VALUES(?,?,?,?,?,?)",
                      (case_id, interaction.user.id, kind, url, sha, summary))

        ch = interaction.guild.get_channel(row["channel_id"]) if row["channel_id"] else None
        if ch:
            embed = discord.Embed(title=f"Evidence added • Case #{case_id}", description=summary)
            embed.add_field(name="Submitted by", value=interaction.user.mention, inline=True)
            embed.add_field(name="Type", value=kind, inline=True)
            if url:
                embed.add_field(name="Link", value=url, inline=False)
            if sha:
                embed.set_footer(text=f"SHA-256: {sha[:12]}…")
            try:
                await ch.send(embed=embed)
            except discord.Forbidden:
                pass

        await interaction.response.send_message("Evidence recorded.", ephemeral=True)

    @app_commands.command(name="court_evidence_list", description="List evidence for a case (latest 10 by default).")
    async def court_evidence_list(self, interaction: discord.Interaction, case_id: int, limit: int = 10):
        limit = max(1, min(25, limit))
        with db() as c:
            rows = c.execute(
                "SELECT id, submitted_by, kind, url, sha256, summary, created_at FROM evidence WHERE case_id=? ORDER BY id ASC LIMIT ?",
                (case_id, limit)
            ).fetchall()
        if not rows:
            return await interaction.response.send_message("No evidence found for that case.", ephemeral=True)

        guild = interaction.guild
        embed = discord.Embed(title=f"Evidence list • Case #{case_id}")
        for r in rows:
            author = guild.get_member(r["submitted_by"])
            who = author.mention if author else f"<@{r['submitted_by']}>"
            line = f"**#{r['id']}** • {r['kind']} • {r['created_at']}\n{r['summary']}"
            if r["url"]:
                line += f"\n{r['url']}"
            embed.add_field(name=who, value=line, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="court_assign", description="Assign judge and jurors to a case (grants access).")
    async def court_assign(self, interaction: discord.Interaction, case_id: int, judge: discord.Member,
                           juror1: discord.Member, juror2: discord.Member, juror3: Optional[discord.Member]=None, juror4: Optional[discord.Member]=None):
        cfg = await self.get_cfg(interaction.guild_id)
        if not self.is_admin(interaction.user, cfg):
            return await interaction.response.send_message("You lack permission.", ephemeral=True)

        prosecutor_id, defendant_id = self.get_parties(case_id)
        if not prosecutor_id or not defendant_id:
            return await interaction.response.send_message("Case parties not set.", ephemeral=True)
        party_ids = {prosecutor_id, defendant_id}

        jurors = [x for x in [juror1, juror2, juror3, juror4] if x]
        if any(j.id in party_ids for j in jurors) or judge.id in party_ids:
            return await interaction.response.send_message("Judge/Jurors cannot be the Prosecutor or Defendant.", ephemeral=True)

        await self.grant_panel_access(interaction.guild, case_id, judge.id, [j.id for j in jurors])
        with db() as c:
            c.execute("INSERT INTO participants(case_id, role, user_id) VALUES(?,?,?)",(case_id,"judge",judge.id))
            for j in jurors:
                c.execute("INSERT INTO participants(case_id, role, user_id) VALUES(?,?,?)",(case_id,"juror",j.id))
            row = c.execute("SELECT channel_id, evidence_deadline FROM cases WHERE id=?", (case_id,)).fetchone()

        ch = interaction.guild.get_channel(row["channel_id"]) if row and row["channel_id"] else None
        if ch:
            await ch.send(f"**Panel assigned.** Judge: {judge.mention}. Jurors: {', '.join(j.mention for j in jurors)}\nEvidence deadline: **{row['evidence_deadline']} UTC**")
        await interaction.response.send_message(f"Panel assigned to Case #{case_id}.", ephemeral=True)

        await self.safe_dm(judge, f"You are Judge for Case #{case_id}.")
        for j in jurors: await self.safe_dm(j, f"You are a Juror for Case #{case_id}.")

    @app_commands.command(name="court_vote", description="Juror vote (during DELIBERATION).")
    @app_commands.describe(decision="guilty | not_guilty | insufficient", sanction="none | warning | tempmute | kick | ban", notes="Optional notes")
    async def court_vote(self, interaction: discord.Interaction, case_id: int, decision: str, sanction: str="none", notes: str=""):
        decision = decision.lower().strip()
        sanction = sanction.lower().strip()
        if decision not in ("guilty","not_guilty","insufficient"):
            return await interaction.response.send_message("Decision must be guilty | not_guilty | insufficient.", ephemeral=True)

        with db() as c:
            case = c.execute("SELECT state, vote_deadline FROM cases WHERE id=?", (case_id,)).fetchone()
            juror = c.execute("SELECT 1 FROM participants WHERE case_id=? AND role='juror' AND user_id=?", (case_id, interaction.user.id)).fetchone()
            voted = c.execute("SELECT 1 FROM votes WHERE case_id=? AND juror_id=?", (case_id, interaction.user.id)).fetchone()
        if not juror:
            return await interaction.response.send_message("Only assigned jurors can vote.", ephemeral=True)
        if voted:
            return await interaction.response.send_message("You have already voted.", ephemeral=True)
        if case["state"] != "DELIBERATION":
            return await interaction.response.send_message("Voting is not open yet.", ephemeral=True)
        with db() as c:
            late = c.execute("SELECT CASE WHEN datetime('now') > vote_deadline THEN 1 ELSE 0 END AS late FROM cases WHERE id=?", (case_id,)).fetchone()["late"]
        if late:
            return await interaction.response.send_message("Voting window is closed.", ephemeral=True)

        with db() as c:
            c.execute("INSERT INTO votes(case_id, juror_id, decision, sanction, notes) VALUES(?,?,?,?,?)", (case_id, interaction.user.id, decision, sanction, notes))
        await interaction.response.send_message("Vote recorded (hidden until tally).", ephemeral=True)

    @app_commands.command(name="court_show", description="Show the docket card for a case.")
    async def court_show(self, interaction: discord.Interaction, case_id: int):
        with db() as c:
            case = c.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
            parties = c.execute("SELECT role, user_id FROM participants WHERE case_id=?", (case_id,)).fetchall()
            votes = c.execute("SELECT decision, COUNT(*) c FROM votes WHERE case_id=? GROUP BY decision", (case_id,)).fetchall()
        if not case:
            return await interaction.response.send_message("Case not found.", ephemeral=True)

        guild = interaction.guild
        rolemap = {}
        for p in parties:
            mention = guild.get_member(p["user_id"]).mention if guild.get_member(p["user_id"]) else f"<@{p['user_id']}>"
            rolemap.setdefault(p["role"], []).append(mention)
        votes_str = ", ".join(f"{v['decision']}:{v['c']}" for v in votes) if votes else "—"

        friendly_state = case["state"]
        embed = discord.Embed(title=f"Case #{case_id} • {friendly_state}", description=case["reason"])
        embed.add_field(name="Prosecutor", value=", ".join(rolemap.get("prosecutor", ["—"])))
        embed.add_field(name="Defendant", value=", ".join(rolemap.get("defendant", ["—"])))
        embed.add_field(name="Judge", value=", ".join(rolemap.get("judge", ["—"])))
        embed.add_field(name="Jurors", value=", ".join(rolemap.get("juror", ["—"])), inline=False)
        embed.add_field(name="Evidence deadline", value=case["evidence_deadline"] or "—")
        embed.add_field(name="Vote deadline", value=case["vote_deadline"] or "—")
        ch_mention = (guild.get_channel(case["channel_id"]).mention if case["channel_id"] and guild.get_channel(case["channel_id"]) else "—")
        embed.add_field(name="Case room", value=ch_mention, inline=False)
        embed.add_field(name="Linked case", value=f"#{case['linked_case_id']}" if case["linked_case_id"] else "—")
        embed.add_field(name="Votes", value=votes_str, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="court_publish", description="Publish verdict for a case.")
    @app_commands.describe(verdict_channel="Optional: override the configured verdicts channel")
    async def court_publish(self, interaction: discord.Interaction, case_id: int, verdict_channel: Optional[discord.TextChannel]=None):
        cfg = await self.get_cfg(interaction.guild_id)
        if not self.is_admin(interaction.user, cfg):
            return await interaction.response.send_message("You lack permission.", ephemeral=True)

        with db() as c:
            votes = c.execute("SELECT decision, sanction FROM votes WHERE case_id=?", (case_id,)).fetchall()
            if not votes:
                return await interaction.response.send_message("No votes recorded.", ephemeral=True)
            tally, sancs = {}, {}
            for v in votes:
                tally[v["decision"]] = tally.get(v["decision"], 0) + 1
                sancs[v["sanction"]] = sancs.get(v["sanction"], 0) + 1
            decision = max(tally, key=tally.get)
            sanction = max(sancs, key=sancs.get)
            c.execute("UPDATE cases SET state='VERDICT' WHERE id=?", (case_id,))

        pros_id, def_id = self.get_parties(case_id)
        guild = interaction.guild
        pros_mention = guild.get_member(pros_id).mention if pros_id and guild.get_member(pros_id) else (f"<@{pros_id}>" if pros_id else "—")
        def_mention  = guild.get_member(def_id).mention if def_id and guild.get_member(def_id) else (f"<@{def_id}>" if def_id else "—")

        embed = discord.Embed(title=f"Verdict • Case #{case_id}")
        embed.add_field(name="Prosecutor", value=pros_mention, inline=True)
        embed.add_field(name="Defendant", value=def_mention, inline=True)
        embed.add_field(name="Decision", value=f"**{decision.upper()}**", inline=False)
        embed.add_field(name="Sanction (if any)", value=sanction, inline=False)
        embed.add_field(name="Vote split", value=", ".join([f"{k}:{v}" for k, v in tally.items()]), inline=False)

        target = verdict_channel
        if not target and cfg and cfg["verdicts_channel_id"]:
            target = guild.get_channel(cfg["verdicts_channel_id"])
        if not target:
            target = interaction.channel

        await target.send(embed=embed)
        await interaction.response.send_message("Verdict published.", ephemeral=True)

        if pros_id:
            m = guild.get_member(pros_id)
            if m:
                await self.safe_dm(m, f"Verdict published for Case #{case_id}: {decision.upper()}, sanction: {sanction}.")
        if def_id:
            m = guild.get_member(def_id)
            if m:
                await self.safe_dm(m, f"Verdict published for Case #{case_id}: {decision.upper()}, sanction: {sanction}.")


class CourtBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=INTENTS)

    async def setup_hook(self):
        init_db()
        await self.add_cog(Court(self))
        # Register a dummy persistent view so custom_ids are known to Discord (buttons will be posted per-case)
        self.add_view(EvidenceView(self.get_cog("Court"), case_id=0))
        await self.tree.sync()

        async def ticker():
            await self.wait_until_ready()
            while not self.is_closed():
                try:
                    with db() as c:
                        ev = c.execute(
                            """
                        SELECT id, guild_id, channel_id FROM cases
                        WHERE state='EVIDENCE' AND evidence_deadline IS NOT NULL
                          AND datetime('now','+15 minutes') > evidence_deadline
                          AND datetime('now') < evidence_deadline
                        """
                        ).fetchall()
                        dv = c.execute(
                            """
                        SELECT id, guild_id, channel_id FROM cases
                        WHERE state='DELIBERATION' AND vote_deadline IS NOT NULL
                          AND datetime('now','+15 minutes') > vote_deadline
                          AND datetime('now') < vote_deadline
                        """
                        ).fetchall()
                        lock = c.execute(
                            """
                        SELECT id, guild_id, channel_id FROM cases
                        WHERE state='EVIDENCE' AND evidence_deadline IS NOT NULL
                          AND datetime('now') > evidence_deadline
                        """
                        ).fetchall()
                except Exception:
                    ev, dv, lock = [], [], []

                for row in ev:
                    g = self.get_guild(row["guild_id"])
                    if g:
                        ch = self.get_channel(row["channel_id"])
                        if ch:
                            try:
                                await ch.send("⏰ **Evidence deadline in ~15 minutes.** Please submit anything outstanding now.")
                            except Exception:
                                pass
                for row in dv:
                    g = self.get_guild(row["guild_id"])
                    if g:
                        ch = self.get_channel(row["channel_id"])
                        if ch:
                            try:
                                await ch.send("⏰ **Voting deadline in ~15 minutes.** Jurors who haven’t voted, please do so.")
                            except Exception:
                                pass
                for row in lock:
                    g = self.get_guild(row["guild_id"])
                    if g:
                        ch = self.get_channel(row["channel_id"])
                        if ch:
                            try:
                                await ch.send("🔒 **Evidence window has closed.** Judge may now start the next section with `/court_next`.")
                            except Exception:
                                pass

                await asyncio.sleep(60)

        self.loop.create_task(ticker())


def main():
    token = os.getenv("TOKEN") or "YOUR_BOT_TOKEN"
    if token == "YOUR_BOT_TOKEN":
        print("⚠️  Replace YOUR_BOT_TOKEN in the script or set environment variable TOKEN.")
    bot = CourtBot()
    bot.run(token)


if __name__ == "__main__":
    main()
