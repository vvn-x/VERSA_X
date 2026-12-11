import os

from dotenv import load_dotenv

load_dotenv()


def _require(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"المتغير {name} غير موجود. ضيفه في Variables على Railway.")
    return value


def _optional_int(name: str):
    value = os.getenv(name)
    return int(value) if value and value.strip().isdigit() else None


def _int_set(name: str) -> set[int]:
    raw = os.getenv(name, "")
    return {int(x) for x in raw.replace(" ", "").split(",") if x.isdigit()}


# ---- مطلوب ----
TOKEN = _require("DISCORD_TOKEN")
DATABASE_URL = _require("DATABASE_URL")
GUILD_ID = int(_require("GUILD_ID"))

# ---- اختياري ----
LOG_CHANNEL_ID = _optional_int("LOG_CHANNEL_ID")        # روم لوق الاشتراكات
VOICE_CATEGORY_ID = _optional_int("VOICE_CATEGORY_ID")  # كاتيجوري الرومات الصوتية
STAFF_ROLE_IDS = _int_set("STAFF_ROLE_IDS")             # رتب تقدر تستخدم الأوامر (غير الأدمن)
BANNED_WORDS = [w.strip() for w in os.getenv("BANNED_WORDS", "").split(",") if w.strip()]

# ---- ثوابت ----
BANNER_PATH = os.path.join(os.path.dirname(__file__), "assets", "banner.png")
EMBED_COLOR = 0xC8402E
MAX_ICON_BYTES = 256 * 1024
# أقصى عدد أشخاص بالرتبة الواحدة (شامل صاحب الاشتراك): 3 = المشترك + شخصين
MAX_ROLE_MEMBERS = int(os.getenv("MAX_ROLE_MEMBERS", "3"))

DURATIONS = [
    ("أسبوع", 7),
    ("أسبوعين", 14),
    ("شهر", 30),
    ("شهرين", 60),
    ("3 أشهر", 90),
    ("6 أشهر", 180),
    ("سنة", 365),
]
