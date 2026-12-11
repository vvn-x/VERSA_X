import asyncio
import logging
import os
from datetime import timedelta
from typing import Optional

import discord
from discord import app_commands
from discord.ext import tasks

import config
from database import Database
from panel import PanelButton, build_panel_message, build_panel_view
from utils import duration_label, utcnow

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("subs-bot")

GUILD = discord.Object(id=config.GUILD_ID)
# روم اللوحة: أي رسالة تنرسل فيه (من غير البوت والأدمن) تنحذف. حطه بـ Railway باسم PANEL_CHANNEL_ID
_panel_ch = os.getenv("PANEL_CHANNEL_ID", "").strip()
PANEL_CHANNEL_ID = int(_panel_ch) if _panel_ch.isdigit() else None
GREEN, BLUE, RED = 0x2ECC71, 0x3498DB, 0xE74C3C

EXPIRED_DM = (
    "انتهى الاشتراك الخاص بك بالرتب الخاصة , في حال تريد الاشتراك مرة اخرى "
    "توجه الى الدعم الفني و تواصل مع مسؤول الرتب الخاصة ."
)


class SubscriptionBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True           # Server Members Intent
        intents.message_content = True   # Message Content Intent (لإضافة الأيقونة)
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.db = Database(config.DATABASE_URL)

    async def setup_hook(self):
        await self.db.connect()
        self.add_dynamic_items(PanelButton)
        await self.tree.sync(guild=GUILD)
        self.expiry_loop.start()

    async def close(self):
        await super().close()
        await self.db.close()

    async def on_ready(self):
        log.info("Logged in as %s (%s)", self.user, self.user.id)

    # حذف أي رسالة بروم اللوحة (بما فيها الصورة/الإيموجي بعد ما البوت يقراها)
    async def on_message(self, message: discord.Message):
        if (
            PANEL_CHANNEL_ID is None
            or message.guild is None
            or message.channel.id != PANEL_CHANNEL_ID
            or message.author.bot
            or (isinstance(message.author, discord.Member) and message.author.guild_permissions.administrator)
        ):
            return
        await asyncio.sleep(1.5)  # نعطي panel.py وقت يقرا الصورة قبل الحذف
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    # إذا رجع المشترك للسيرفر نرجع له رتبته
    async def on_member_join(self, member: discord.Member):
        if member.guild.id != config.GUILD_ID:
            return
        sub = await self.db.get(member.id)
        if sub and sub["expires_at"] > utcnow():
            role = member.guild.get_role(sub["role_id"])
            if role:
                try:
                    await member.add_roles(role, reason="رجوع مشترك فعال")
                except discord.HTTPException:
                    log.warning("could not restore role for %s", member.id)

    # ------------------------------------------------------------ expiry
    @tasks.loop(seconds=30)
    async def expiry_loop(self):
        try:
            for sub in await self.db.expired():
                try:
                    await self.expire_subscription(sub)
                except Exception:
                    log.exception("failed to expire subscription of %s", sub["user_id"])
        except Exception:
            log.exception("expiry loop error")

    @expiry_loop.before_loop
    async def _before_expiry(self):
        await self.wait_until_ready()

    async def expire_subscription(self, sub):
        guild = self.get_guild(config.GUILD_ID)
        if guild is None:
            return
        user_id = sub["user_id"]
        reason = "انتهاء الاشتراك"
        role = guild.get_role(sub["role_id"])
        role_name = role.name if role else sub["role_name"]
        member = guild.get_member(user_id)

        # 1) نشيل الرتبة من صاحب الاشتراك
        if member and role:
            try:
                await member.remove_roles(role, reason=reason)
            except discord.HTTPException:
                log.warning("could not remove role from %s", user_id)

        # 2) نحذف الروم الصوتي
        vc = guild.get_channel(sub["voice_channel_id"]) if sub["voice_channel_id"] else None
        if vc:
            try:
                await vc.delete(reason=reason)
            except discord.HTTPException:
                log.warning("could not delete voice channel %s", vc.id)

        # 3) الرتبة جاهزة من الإدارة: ما نحذفها، ننظفها ونشيلها من كل الأعضاء
        if role:
            if sub["original_name"] is None:
                # اشتراك قديم كانت الرتبة فيه منشأة من البوت
                try:
                    await role.delete(reason=reason)
                except discord.HTTPException:
                    await strip_role_members(role, reason)
            else:
                await strip_role_members(role, reason)
                changes = {}
                if role.name != sub["original_name"]:
                    changes["name"] = sub["original_name"]
                if not sub["had_icon"] and role.display_icon is not None:
                    changes["display_icon"] = None
                if changes:
                    try:
                        await role.edit(reason=reason, **changes)
                    except discord.HTTPException:
                        log.warning("could not reset role %s", role.id)

        # 4) نمسح السجل
        await self.db.delete(user_id)

        # 5) رسالة خاص + لوق
        user = member
        if user is None:
            try:
                user = await self.fetch_user(user_id)
            except discord.HTTPException:
                user = None
        if user:
            try:
                await user.send(EXPIRED_DM)
            except discord.HTTPException:
                pass  # الخاص مسكّر
            await self.send_log("⌛ انتهاء اشتراك", RED, user, role_name, "انتهى الاشتراك")
        log.info("subscription expired for %s", user_id)

    # ------------------------------------------------------------ log
    async def send_log(self, title: str, color: int, user: discord.abc.User, role_name: str, duration_text: str):
        if not config.LOG_CHANNEL_ID:
            return
        channel = self.get_channel(config.LOG_CHANNEL_ID)
        if channel is None:
            log.warning("LOG_CHANNEL_ID not found")
            return
        embed = discord.Embed(title=title, color=color, timestamp=utcnow())
        embed.add_field(name="يوزر المشترك", value=f"{user.mention} (`{user.id}`)", inline=False)
        embed.add_field(name="اسم الرتبة", value=discord.utils.escape_markdown(role_name), inline=False)
        embed.add_field(name="مدة الاشتراك", value=duration_text, inline=False)
        embed.set_thumbnail(url=user.display_avatar.url)
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("failed to send log")


bot = SubscriptionBot()


# ---------------------------------------------------------------- helpers
def staff_only(interaction: discord.Interaction) -> bool:
    member = interaction.user
    if not isinstance(member, discord.Member):
        return False
    return member.guild_permissions.administrator or any(r.id in config.STAFF_ROLE_IDS for r in member.roles)


def resolve_days(duration: Optional[app_commands.Choice[int]], custom_days: Optional[int]) -> Optional[int]:
    if custom_days:
        return custom_days
    return duration.value if duration else None


async def strip_role_members(role: discord.Role, reason: str) -> None:
    for m in list(role.members):
        try:
            await m.remove_roles(role, reason=reason)
        except discord.HTTPException:
            log.warning("could not remove role %s from %s", role.id, m.id)


def check_role(guild: discord.Guild, role: discord.Role) -> Optional[str]:
    if role.is_default():
        return "❌ ما بينفع تختار @everyone."
    if role.managed:
        return "❌ هذه رتبة تابعة لبوت أو تكامل، اختر رتبة ثانية."
    if role >= guild.me.top_role:
        return "❌ هذه الرتبة فوق رتبة البوت أو بنفس مستواها. ارفع رتبة البوت فوقها."
    return None


def period_text(expires_at) -> str:
    return f"{discord.utils.format_dt(expires_at, 'F')} ({discord.utils.format_dt(expires_at, 'R')})"


duration_choices = [app_commands.Choice(name=name, value=days) for name, days in config.DURATIONS]
NO_PERMS = "❌ ما عندي صلاحية. لازم أملك Manage Roles ورتبة البوت تكون فوق الرتب الخاصة."


# ---------------------------------------------------------------- /add_sub
@bot.tree.command(name="add_sub", description="إعطاء شخص اشتراك رتبة خاصة", guild=GUILD)
@app_commands.describe(
    member="الشخص",
    role="الرتبة الخاصة اللي بتوصله",
    duration="مدة الاشتراك",
    custom_days="مدة مخصصة بالأيام (تتجاوز المدة المختارة)",
)
@app_commands.choices(duration=duration_choices)
@app_commands.check(staff_only)
async def add_sub(
    interaction: discord.Interaction,
    member: discord.Member,
    role: discord.Role,
    duration: Optional[app_commands.Choice[int]] = None,
    custom_days: Optional[app_commands.Range[int, 1, 3650]] = None,
):
    days = resolve_days(duration, custom_days)
    if days is None:
        return await interaction.response.send_message("❌ اختر المدة أو اكتب عدد الأيام.", ephemeral=True)
    if member.bot:
        return await interaction.response.send_message("❌ ما بينفع تعطي اشتراك لبوت.", ephemeral=True)
    if error := check_role(interaction.guild, role):
        return await interaction.response.send_message(error, ephemeral=True)
    if await bot.db.get(member.id):
        return await interaction.response.send_message(
            f"❌ {member.mention} عنده اشتراك فعال. استخدم `/renew_sub` للتجديد.", ephemeral=True
        )
    holder = await bot.db.get_by_role(role.id)
    if holder:
        return await interaction.response.send_message(
            f"❌ الرتبة {role.mention} مستخدمة حالياً عند <@{holder['user_id']}>.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )

    await interaction.response.defer()
    try:
        await member.add_roles(role, reason=f"تفعيل اشتراك - {interaction.user}")
    except discord.Forbidden:
        return await interaction.followup.send(NO_PERMS)
    expires_at = utcnow() + timedelta(days=days)
    try:
        await bot.db.create(member.id, role.id, role.name, expires_at, role.name, role.display_icon is not None)
    except Exception:
        try:
            await member.remove_roles(role, reason="فشل تفعيل الاشتراك")
        except discord.HTTPException:
            pass
        raise

    label = duration_label(days)
    embed = discord.Embed(title="✅ تم تفعيل الاشتراك", color=GREEN)
    embed.add_field(name="الشخص", value=member.mention)
    embed.add_field(name="الرتبة", value=role.mention)
    embed.add_field(name="المدة", value=label, inline=False)
    embed.add_field(name="ينتهي", value=period_text(expires_at), inline=False)
    await interaction.followup.send(embed=embed)
    await bot.send_log("✅ اشتراك جديد", GREEN, member, role.name, f"{label}\nينتهي: {period_text(expires_at)}")


# ---------------------------------------------------------------- /renew_sub
@bot.tree.command(name="renew_sub", description="تجديد اشتراك (تنضاف المدة على المتبقي)", guild=GUILD)
@app_commands.describe(member="الشخص", duration="المدة المضافة", custom_days="مدة مخصصة بالأيام (تتجاوز المدة المختارة)")
@app_commands.choices(duration=duration_choices)
@app_commands.check(staff_only)
async def renew_sub(
    interaction: discord.Interaction,
    member: discord.Member,
    duration: Optional[app_commands.Choice[int]] = None,
    custom_days: Optional[app_commands.Range[int, 1, 3650]] = None,
):
    days = resolve_days(duration, custom_days)
    if days is None:
        return await interaction.response.send_message("❌ اختر المدة أو اكتب عدد الأيام.", ephemeral=True)
    sub = await bot.db.get(member.id)
    if sub is None:
        return await interaction.response.send_message(
            f"❌ {member.mention} ما عنده اشتراك فعال. استخدم `/add_sub`.", ephemeral=True
        )

    await interaction.response.defer()
    guild = interaction.guild
    role = guild.get_role(sub["role_id"])
    if role is None:
        # الرتبة انحذفت من السيرفر: ما في شي نجدده
        vc = guild.get_channel(sub["voice_channel_id"]) if sub["voice_channel_id"] else None
        if vc:
            try:
                await vc.delete(reason="الرتبة محذوفة")
            except discord.HTTPException:
                pass
        await bot.db.delete(member.id)
        return await interaction.followup.send(
            f"❌ رتبة **{discord.utils.escape_markdown(sub['role_name'])}** انحذفت من السيرفر، "
            f"فتم إلغاء الاشتراك القديم. استخدم `/add_sub` لـ {member.mention} من جديد.",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    try:
        if role not in member.roles:
            await member.add_roles(role, reason="تجديد اشتراك")
    except discord.Forbidden:
        return await interaction.followup.send(NO_PERMS)

    new_expiry = max(sub["expires_at"], utcnow()) + timedelta(days=days)
    await bot.db.set_expiry(member.id, new_expiry)

    label = duration_label(days)
    embed = discord.Embed(title="🔄 تم تجديد الاشتراك", color=BLUE)
    embed.add_field(name="الشخص", value=member.mention)
    embed.add_field(name="الرتبة", value=role.mention)
    embed.add_field(name="المدة المضافة", value=label, inline=False)
    embed.add_field(name="ينتهي الآن", value=period_text(new_expiry), inline=False)
    await interaction.followup.send(embed=embed)
    await bot.send_log("🔄 تجديد اشتراك", BLUE, member, role.name, f"{label} (إضافة)\nينتهي: {period_text(new_expiry)}")


# ---------------------------------------------------------------- /roles_panel
@bot.tree.command(name="roles_panel", description="إرسال لوحة تعديل الرتب الخاصة (لكل المشتركين)", guild=GUILD)
@app_commands.check(staff_only)
async def roles_panel(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    embed, file = build_panel_message()
    await interaction.channel.send(embed=embed, file=file, view=build_panel_view())
    await interaction.followup.send("✅ تم إرسال اللوحة.", ephemeral=True)


# ---------------------------------------------------------------- /current_sub
class SubsPager(discord.ui.View):
    PER_PAGE = 10

    def __init__(self, rows):
        super().__init__(timeout=120)
        self.rows = rows
        self.page = 0
        self.pages = max(1, -(-len(rows) // self.PER_PAGE))
        self._sync()

    def _sync(self):
        self.prev_btn.disabled = self.page == 0
        self.next_btn.disabled = self.page >= self.pages - 1

    def embed(self) -> discord.Embed:
        start = self.page * self.PER_PAGE
        lines = [
            f"**{start + i}.** <@{r['user_id']}> • <@&{r['role_id']}> • {discord.utils.format_dt(r['expires_at'], 'R')}"
            for i, r in enumerate(self.rows[start:start + self.PER_PAGE], 1)
        ]
        embed = discord.Embed(
            title="📋 الاشتراكات الفعالة",
            description="\n".join(lines) or "لا توجد اشتراكات فعالة حالياً.",
            color=config.EMBED_COLOR,
        )
        embed.set_footer(text=f"الصفحة {self.page + 1}/{self.pages} • العدد الكلي: {len(self.rows)}")
        return embed

    @discord.ui.button(emoji="◀️", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)


@bot.tree.command(name="current_sub", description="عرض الاشتراكات الفعالة حالياً", guild=GUILD)
@app_commands.check(staff_only)
async def current_sub(interaction: discord.Interaction):
    rows = await bot.db.all()
    pager = SubsPager(rows)
    await interaction.response.send_message(
        embed=pager.embed(),
        view=pager if pager.pages > 1 else discord.utils.MISSING,
        allowed_mentions=discord.AllowedMentions.none(),
    )


# ---------------------------------------------------------------- errors
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        text = "❌ هذا الأمر للإدارة فقط."
    else:
        log.exception("command error", exc_info=error)
        text = "❌ صار خطأ غير متوقع."
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


if __name__ == "__main__":
    bot.run(config.TOKEN, log_handler=None)
