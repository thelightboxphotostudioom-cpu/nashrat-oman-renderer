"""Illustration library: free, pre-generated images used when a story has no real photo.

Images live in assets/library/<topic>.jpg (also <topic>-2.jpg, <topic>-3.jpg ... for variety).
Sensitive stories (death, crime, war, named officials) and unmatched stories get "plain":
no picture at all, just the page's own navy background.
"""
import base64
import glob
import os
import re
import zlib

DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "library")

SENSITIVE = (
    "وفاة", "توفي", "ينعى", "تنعى", "مقتل", "قتل", "تقتل", "يقتل", "قتلى", "قتيل", "جثمان", "جثة", "عزاء", "تعازي", "تعزية",
    "برقية", "شهيد", "شهداء", "استشهاد", "ضحايا", "مصرع", "إصابة", "إصابات", "مصابين", "حادث", "حريق", "انفجار", "غرق",
    "القبض", "ضبط", "توقيف", "توقف مقيم", "يوقف", "اعتقال", "سجن", "بسجن", "محكمة", "المحكمة", "جريمة", "جرائم", "نصب",
    "احتيال", "مخدرات", "تهريب", "تسلل", "متسلل", "هجوم", "هجمات", "الهجمات", "غارة", "غارات", "قصف", "صاروخ", "مسيرة مفخخة",
    "بمسيّرات", "حرب", "الحرب", "عسكري", "عسكرية", "إسرائيل", "الإسرائيلي", "الإسرائيلية", "غزة", "حزب الله", "الحوثي", "حوثي",
    "الاحتلال", "احتجاجات", "معتدية", "استهداف", "ألغام", "إدانة", "تدين",
    "جلالة", "السلطان هيثم", "صاحب السمو", "السيدة الجليلة", "وزير", "وزيرة", "رئيس الوزراء", "الرئيس", "سفير",
    "انتخابات", "مرشح", "ناخب",
)

# Keep these narrow: a football picture on a paragliding story, or rain on a dust
# story, misleads readers. No match simply falls back to the plain brand background.
TOPICS = {
    "weather": ("أمطار", "الأمطار", "رعدية", "أودية", "الأودية", "منخفض", "المنخفض", "سيول"),
    "sports": ("كرة القدم", "مونديال", "المونديال", "كأس العالم", "كأس الخليج", "دوري جندال", "لكرة القدم"),
    "health": ("صحة", "الصحة", "صحي", "الصحية", "مستشفى", "المستشفى", "مرض", "علاج", "دواء", "أدوية", "لقاح", "فيروس", "طبي", "الطبية", "أطباء"),
    "education": ("تعليم", "التعليم", "مدرسة", "المدارس", "مدارس", "جامعة", "الجامعة", "كلية", "طلبة", "طلاب", "بعثات", "بعثة", "الدراسي", "امتحانات"),
    "energy": ("نفط", "النفط", "خام", "غاز", "الغاز", "طاقة", "الطاقة", "كهرباء", "الكهرباء", "مصفاة", "برميل", "هيدروجين", "وقود", "الوقود"),
    "transport": ("طريق", "الطريق", "طرق", "الطرق", "مرور", "المرور", "مركبات", "حافلات", "جسر", "النقل", "نقل الركاب", "ازدواجية"),
    "ports": ("ميناء", "الميناء", "موانئ", "الموانئ", "سفن", "سفينة", "شحن", "الشحن", "حاويات", "لوجستي", "اللوجستية", "صادرات", "الصادرات", "واردات", "جمارك", "الجمارك", "التبادل التجاري"),
    "technology": ("تقنية", "التقنية", "ذكاء اصطناعي", "الذكاء الاصطناعي", "رقمي", "الرقمي", "الرقمية", "سيبراني", "السيبراني", "مركز بيانات", "اتصالات", "الاتصالات"),
    "tourism": ("سياحة", "السياحة", "سياحي", "السياحي", "السياحية", "سياح", "السياح", "فندق", "فنادق", "قلعة", "حصن", "شاطئ"),
    "culture": ("سينما", "السينما", "فيلم", "الفيلم", "أفلام", "الأفلام", "سينمائي", "السينمائي"),
    "economy": ("اقتصاد", "الاقتصاد", "اقتصادي", "الاقتصادي", "ريال", "بورصة", "البورصة", "استثمار", "الاستثمار", "المستثمرين", "بنك", "البنك",
                "قروض", "القروض", "تمويل", "التمويلات", "ميزانية", "الميزانية", "ضريبة", "أسعار", "تضخم", "الناتج المحلي", "أسهم", "صندوق", "شركات", "ذهب", "الذهب"),
}


def _norm(text: str) -> str:
    text = re.sub(r"[\u064B-\u0652\u0670\u0640]", "", text or "")
    text = re.sub(r"[أإآٱ]", "ا", text).replace("ى", "ي")
    return " " + re.sub(r"[^\w]+", " ", text) + " "


def _hits(words, text: str) -> int:
    # whole-word match, allowing the attached prefixes و ف ب ك ل
    return sum(bool(re.search(rf" (?:[وفبكل])?{re.escape(_norm(w).strip())} ", text)) for w in words)


def is_sensitive(headline: str, summary: str = "") -> bool:
    return bool(_hits(SENSITIVE, _norm(headline)) or _hits(SENSITIVE, _norm(summary)))


def pick_topic(headline: str, summary: str = "") -> str:
    head, body = _norm(headline), _norm(summary)
    if is_sensitive(headline, summary):
        return "plain"
    best, score = "plain", 1  # one passing mention in the summary is not enough
    for topic, words in TOPICS.items():
        s = 3 * _hits(words, head) + _hits(words, body)
        if s > score:
            best, score = topic, s
    return best


def load(topic: str, seed: str = "") -> str | None:
    files = sorted(glob.glob(os.path.join(DIR, f"{topic}.jpg")) + glob.glob(os.path.join(DIR, f"{topic}-*.jpg")))
    if not files:
        return None
    path = files[zlib.crc32(seed.encode()) % len(files)]
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()
