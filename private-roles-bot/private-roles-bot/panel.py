import asyncio
import logging
from collections import defaultdict

import discord
import emoji as emoji_lib

import config
from utils import contains_banned, utcnow

log = logging.getLogger("subs-bot.panel")

# قفل لكل (عملية، مستخدم) عشان الضغط المتكرر السريع ما يتجاوز الحد أو يسوي رومات مكررة
_locks: defaultdict[tuple[str, int], asyncio.Lock] = defaultdict(asyncio.Lock)

# action -> (label, emoji, style, row)  — كل الأزرار بلون واحد (رمادي داكن) وبدون إيموجي
_STYLE = discord.ButtonStyle.secondary
ACTIONS = {
    "rename":      ("تغيير اسم الرتبة",       None, _STYLE, 0),
    "members":     ("إضافة أو إزالة شخص",     None, _STYLE, 0),
    "duration":    ("مدة الاشتراك",           None, _STYLE, 0),
    "add_icon":    ("إضافة أيقونة",           None, _STYLE, 1),
    "remove_icon": ("إزالة الأيقونة",         None, _STYLE, 1),
    "create_vc":   ("إنشاء روم صوتي",         None, _STYLE, 2),
    "rename_vc":   ("تغيير اسم الروم الصوتي", None, _STYLE, 2),
    "delete_vc":   ("إزالة الروم الصوتي",     None, _STYLE, 2),
}


# ---------------------------------------------------------------- panel message
def build_panel_message() -> tuple[discord.Embed, discord.File]:
    embed = discord.Embed(
        description=(
            "**لوحة التحكم بالرتب الخاصة**\n"
            "من الأزرار بالأسفل تقدر تخصص رتبتك الخاصة.\n"
            f"الحد الأقصى لأعضاء الرتبة: **{config.MAX_ROLE_MEMBERS}** (شامل أنت).\n"
            "*(للمشتركين فقط)*"
        ),
        color=config.EMBED_COLOR,
    )
    embed.set_image(url="attachment://banner.png")
    file = discord.File(config.BANNER_PATH, filename="banner.png")
    return embed, file


def build_panel_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in ACTIONS:
        view.add_item(PanelButton(action))
    return view


# ---------------------------------------------------------------- helpers
async def _get_active(interaction: discord.Interaction):
    """يرجع (sub, role) للمشترك الفعال، أو (None, None) بعد ما يرد على المستخدم."""
    sub = await interaction.client.db.get(interaction.user.id)
    if sub is None or sub["expires_at"] <= utcnow():
        await interaction.response.send_message(
            "❌ ما عندك اشتراك فعال بالرتب الخاصة. تواصل مع الدعم الفني للاشتراك.", ephemeral=True
        )
        return None, None
    role = interaction.guild.get_role(sub["role_id"])
    if role is None:
        await interaction.response.send_message(
            "❌ رتبتك غير موجودة حالياً. تواصل مع الدعم الفني.", ephemeral=True
        )
        return None, None
    return sub, role


# ---------------------------------------------------------------- the dynamic button
class PanelButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"rp:(?P<action>[a-z_]+)(?::[0-9]+)?",
):
    """زر واحد مشترك للجميع: كل مشترك يتعامل مع رتبته هو فقط (حسب ايدي الي ضغط)."""

    def __init__(self, action: str):
        label, emoji, style, row = ACTIONS[action]
        super().__init__(
            discord.ui.Button(label=label, emoji=emoji, style=style, row=row, custom_id=f"rp:{action}")
        )
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"])

    async def callback(self, interaction: discord.Interaction):
        sub, role = await _get_active(interaction)
        if sub is None:
            return
        handler = HANDLERS[self.action]
        try:
            await handler(interaction, sub, role)
        except discord.Forbidden:
            await _reply(interaction, "❌ ما عندي صلاحية أنفذ هالإجراء. تواصل مع الإدارة.")
        except discord.HTTPException as exc:
            log.warning("panel action %s failed: %s", self.action, exc)
            await _reply(interaction, "❌ صار خطأ، جرب مرة ثانية.")


async def _reply(interaction: discord.Interaction, text: str, **kwargs):
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True, **kwargs)
    else:
        await interaction.response.send_message(text, ephemeral=True, **kwargs)


# ---------------------------------------------------------------- 1) rename
class RenameModal(discord.ui.Modal, title="تغيير اسم الرتبة"):
    new_name = discord.ui.TextInput(label="الاسم الجديد", min_length=1, max_length=32)

    def __init__(self, current: str):
        super().__init__()
        self.new_name.default = current

    async def on_submit(self, interaction: discord.Interaction):
        name = " ".join(self.new_name.value.split())
        if not name:
            return await _reply(interaction, "❌ الاسم فاضي.")
        if contains_banned(name):
            return await _reply(interaction, "❌ هذا الاسم يحتوي على كلمات ممنوعة.")

        sub = await interaction.client.db.get(interaction.user.id)
        role = interaction.guild.get_role(sub["role_id"]) if sub else None
        if role is None:
            return await _reply(interaction, "❌ رتبتك غير موجودة.")

        await interaction.response.defer(ephemeral=True)
        try:
            await role.edit(name=name, reason=f"تغيير اسم الرتبة بواسطة {interaction.user}")
        except discord.HTTPException:
            return await interaction.followup.send("❌ ما قدرت أغير الاسم.", ephemeral=True)
        await interaction.client.db.set_role_name(interaction.user.id, name)

        await interaction.followup.send(f"✅ تم تغيير اسم الرتبة إلى **{discord.utils.escape_markdown(name)}**", ephemeral=True)


async def handle_rename(interaction, sub, role):
    await interaction.response.send_modal(RenameModal(role.name))


# ---------------------------------------------------------------- 2) members
class MembersView(discord.ui.View):
    def __init__(self, owner_id: int, role: discord.Role):
        super().__init__(timeout=120)
        self.owner_id = owner_id
        self.role = role
        self.target = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="اختر الشخص", min_values=1, max_values=1)
    async def pick(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        self.target = select.values[0]
        await interaction.response.defer()

    async def _apply(self, interaction: discord.Interaction, add: bool):
        if self.target is None:
            return await interaction.response.send_message("❌ اختر شخص أول.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        send = interaction.followup.send

        # القفل يمنع تجاوز الحد بالضغط السريع المتكرر
        async with _locks[("members", self.owner_id)]:
            member = interaction.guild.get_member(self.target.id)
            if member is None:
                return await send("❌ هذا الشخص مو موجود بالسيرفر.", ephemeral=True)
            if member.bot:
                return await send("❌ ما تقدر تختار بوت.", ephemeral=True)
            if member.id == self.owner_id:
                return await send("❌ ما تقدر تعدل على نفسك.", ephemeral=True)

            has_role = self.role in member.roles
            if add and has_role:
                return await send(f"ℹ️ {member.mention} عنده الرتبة أصلاً.", ephemeral=True)
            if not add and not has_role:
                return await send(f"ℹ️ {member.mention} ما عنده الرتبة.", ephemeral=True)

            if add and len(self.role.members) >= config.MAX_ROLE_MEMBERS:
                return await send(
                    f"❌ رتبتك وصلت الحد الأقصى ({config.MAX_ROLE_MEMBERS} أشخاص شامل أنت). أزل أحدهم أول.",
                    ephemeral=True,
                )

            try:
                if add:
                    await member.add_roles(self.role, reason=f"إضافة بواسطة مالك الرتبة {interaction.user}")
                else:
                    await member.remove_roles(self.role, reason=f"إزالة بواسطة مالك الرتبة {interaction.user}")
            except discord.HTTPException:
                return await send("❌ ما قدرت أنفذ العملية.", ephemeral=True)

            # ننتظر الكاش يتحدث عشان العدّاد يكون صحيح للضغطة اللي بعدها
            for _ in range(10):
                if (self.role in member.roles) == add:
                    break
                await asyncio.sleep(0.3)

        verb = "تمت إضافة" if add else "تمت إزالة"
        await send(f"✅ {verb} {member.mention} {'إلى' if add else 'من'} رتبتك.", ephemeral=True)

    @discord.ui.button(label="إضافة", style=discord.ButtonStyle.secondary, row=1)
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._apply(interaction, add=True)

    @discord.ui.button(label="إزالة", style=discord.ButtonStyle.secondary, row=1)
    async def remove_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._apply(interaction, add=False)


async def handle_members(interaction, sub, role):
    await interaction.response.send_message(
        "اختر الشخص ثم اضغط **إضافة** أو **إزالة**:",
        view=MembersView(interaction.user.id, role),
        ephemeral=True,
    )


# ---------------------------------------------------------------- 3) duration
async def handle_duration(interaction, sub, role):
    embed = discord.Embed(title="⏳ مدة الاشتراك", color=config.EMBED_COLOR)
    embed.add_field(name="بداية الاشتراك", value=discord.utils.format_dt(sub["started_at"], "F"), inline=False)
    embed.add_field(name="نهاية الاشتراك", value=discord.utils.format_dt(sub["expires_at"], "F"), inline=False)
    embed.add_field(name="المتبقي", value=discord.utils.format_dt(sub["expires_at"], "R"), inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ---------------------------------------------------------------- 4) add icon
async def handle_add_icon(interaction, sub, role):
    if "ROLE_ICONS" not in interaction.guild.features:
        return await interaction.response.send_message(
            "❌ أيقونات الرتب تحتاج السيرفر يوصل Boost Level 2.", ephemeral=True
        )
    await interaction.response.send_message(
        "📎 ارسل **صورة** (PNG أو JPG بحجم أقل من 256KB) أو **إيموجي** عادي بهالروم خلال 60 ثانية.",
        ephemeral=True,
    )

    def check(m: discord.Message) -> bool:
        return (
            m.author.id == interaction.user.id
            and m.channel.id == interaction.channel_id
            and (m.attachments or m.content.strip())
        )

    try:
        msg = await interaction.client.wait_for("message", check=check, timeout=60)
    except asyncio.TimeoutError:
        return await interaction.followup.send("⌛ انتهى الوقت، اضغط الزر وحاول مرة ثانية.", ephemeral=True)

    icon = None
    if msg.attachments:
        att = msg.attachments[0]
        if att.content_type not in ("image/png", "image/jpeg"):
            error = "❌ الصيغة لازم تكون PNG أو JPG."
        elif att.size > config.MAX_ICON_BYTES:
            error = "❌ حجم الصورة أكبر من 256KB."
        else:
            error, icon = None, await att.read()
    else:
        text = msg.content.strip()
        if emoji_lib.is_emoji(text):
            error, icon = None, text
        else:
            error = "❌ ارسل صورة أو إيموجي واحد فقط."

    try:
        await msg.delete()
    except discord.HTTPException:
        pass

    if error:
        return await interaction.followup.send(error, ephemeral=True)
    await role.edit(display_icon=icon, reason=f"إضافة أيقونة بواسطة {interaction.user}")
    await interaction.followup.send("✅ تم تحديث أيقونة الرتبة.", ephemeral=True)


# ---------------------------------------------------------------- 4b) remove icon
async def handle_remove_icon(interaction, sub, role):
    if role.display_icon is None:
        return await interaction.response.send_message("ℹ️ رتبتك ما عليها أيقونة.", ephemeral=True)
    await role.edit(display_icon=None, reason=f"إزالة الأيقونة بواسطة {interaction.user}")
    await interaction.response.send_message("✅ تمت إزالة الأيقونة.", ephemeral=True)


# ---------------------------------------------------------------- 5/6) voice room
def _get_voice(guild: discord.Guild, sub):
    channel_id = sub["voice_channel_id"]
    return guild.get_channel(channel_id) if channel_id else None


async def handle_create_vc(interaction, sub, role):
    guild = interaction.guild
    await interaction.response.defer(ephemeral=True)

    # القفل + إعادة قراءة السجل يمنعون إنشاء روم مكرر بالضغط السريع
    async with _locks[("vc", interaction.user.id)]:
        fresh = await interaction.client.db.get(interaction.user.id)
        if fresh is None:
            return await interaction.followup.send("❌ ما عندك اشتراك فعال.", ephemeral=True)
        existing = _get_voice(guild, fresh)
        if existing:
            return await interaction.followup.send(
                f"ℹ️ عندك روم صوتي بالفعل: {existing.mention}", ephemeral=True
            )

        owner = interaction.user  # Member داخل السيرفر، وما يرجع None
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=True, connect=False),
            role: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, stream=True),
            owner: discord.PermissionOverwrite(
                view_channel=True, connect=True, speak=True, stream=True,
                mute_members=True, deafen_members=True, move_members=True,
            ),
            guild.me: discord.PermissionOverwrite(view_channel=True, connect=True, manage_channels=True),
        }
        category = guild.get_channel(config.VOICE_CATEGORY_ID) if config.VOICE_CATEGORY_ID else None
        vc = await guild.create_voice_channel(
            name=f"🔊 {role.name}"[:100],
            category=category if isinstance(category, discord.CategoryChannel) else None,
            overwrites=overwrites,
            reason=f"روم صوتي خاص لـ {interaction.user}",
        )
        await interaction.client.db.set_voice(interaction.user.id, vc.id)
    await interaction.followup.send(f"✅ تم إنشاء الروم الصوتي: {vc.mention}", ephemeral=True)


class RenameVoiceModal(discord.ui.Modal, title="تغيير اسم الروم الصوتي"):
    new_name = discord.ui.TextInput(label="الاسم الجديد", min_length=1, max_length=50)

    def __init__(self, current: str):
        super().__init__()
        self.new_name.default = current[:50]

    async def on_submit(self, interaction: discord.Interaction):
        name = " ".join(self.new_name.value.split())
        if not name:
            return await _reply(interaction, "❌ الاسم فاضي.")
        if contains_banned(name):
            return await _reply(interaction, "❌ هذا الاسم يحتوي على كلمات ممنوعة.")

        sub = await interaction.client.db.get(interaction.user.id)
        vc = _get_voice(interaction.guild, sub) if sub else None
        if vc is None:
            return await _reply(interaction, "ℹ️ ما عندك روم صوتي.")

        await interaction.response.defer(ephemeral=True)
        try:
            # ديسكورد يحدد تغيير اسم القناة بمرتين كل 10 دقايق، فلا ننتظر طويلاً
            await asyncio.wait_for(vc.edit(name=name, reason=f"تغيير اسم الروم بواسطة {interaction.user}"), timeout=8)
        except asyncio.TimeoutError:
            return await interaction.followup.send(
                "⏳ ديسكورد يسمح بتغيير اسم الروم مرتين كل 10 دقائق فقط. جرب بعد شوي.", ephemeral=True
            )
        except discord.HTTPException:
            return await interaction.followup.send("❌ ما قدرت أغير الاسم.", ephemeral=True)
        await interaction.followup.send(f"✅ تم تغيير اسم الروم إلى **{discord.utils.escape_markdown(name)}**", ephemeral=True)


async def handle_rename_vc(interaction, sub, role):
    vc = _get_voice(interaction.guild, sub)
    if vc is None:
        return await interaction.response.send_message("ℹ️ ما عندك روم صوتي. أنشئ روم أول.", ephemeral=True)
    await interaction.response.send_modal(RenameVoiceModal(vc.name))


async def handle_delete_vc(interaction, sub, role):
    vc = _get_voice(interaction.guild, sub)
    if vc is None:
        await interaction.client.db.set_voice(interaction.user.id, None)
        return await interaction.response.send_message("ℹ️ ما عندك روم صوتي.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    await vc.delete(reason=f"حذف الروم بواسطة {interaction.user}")
    await interaction.client.db.set_voice(interaction.user.id, None)
    await interaction.followup.send("✅ تم حذف الروم الصوتي.", ephemeral=True)


HANDLERS = {
    "rename": handle_rename,
    "members": handle_members,
    "duration": handle_duration,
    "add_icon": handle_add_icon,
    "remove_icon": handle_remove_icon,
    "create_vc": handle_create_vc,
    "rename_vc": handle_rename_vc,
    "delete_vc": handle_delete_vc,
}
