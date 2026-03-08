"""
telegram_bot.py — Telegram bot entry point

Run with: python execution/telegram_bot.py

The bot:
  - Gates access by Telegram user ID (checked against execution/users.json)
  - Routes leave-related messages to the leave handler (Excel-based)
  - Routes policy questions to the RAG query engine
  - Runs a state machine for the multi-turn leave request flow
  - Provides HR commands: /pending, /approve, /reject
  - Supports Egyptian Arabic and English (auto-detected per message)
  - Transcribes voice messages via OpenAI Whisper
"""

import os
import re
import sys
import json
import logging
import tempfile
from pathlib import Path

from dotenv import load_dotenv
from telegram import (
    Update,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.constants import ChatAction
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

PROJECT_ROOT = Path(__file__).parent.parent

sys.path.insert(0, str(PROJECT_ROOT))
import execution.query as query_engine
import execution.leave_handler as leave_handler
import execution.attendance_handler as attendance_handler
import execution.voice_handler as voice_handler
import execution.workorder_handler as workorder_handler
import execution.ticket_handler as ticket_handler

load_dotenv(PROJECT_ROOT / ".env")

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
USERS_FILE = PROJECT_ROOT / "execution" / "users.json"

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ── State machine constants ───────────────────────────────────────────────────
STATE_AWAIT_REGISTRATION       = "AWAIT_REGISTRATION"
STATE_AWAIT_DATES              = "AWAIT_DATES"
STATE_AWAIT_CONFIRM            = "AWAIT_CONFIRM"
STATE_AWAIT_CHECKIN_LOCATION   = "AWAIT_CHECKIN_LOCATION"
STATE_AWAIT_CHECKOUT_LOCATION  = "AWAIT_CHECKOUT_LOCATION"
STATE_AWAIT_LOCATION_UPDATE    = "AWAIT_LOCATION_UPDATE"
STATE_AWAIT_WORKORDER_CLIENT   = "AWAIT_WORKORDER_CLIENT"
STATE_AWAIT_WORKORDER_PHOTO    = "AWAIT_WORKORDER_PHOTO"
STATE_AWAIT_CLIENTREPORT_NAME  = "AWAIT_CLIENTREPORT_NAME"

MANAGEMENT_ROLES = {"management", "admin"}
DEPT_ROLES = {"technical", "financial", "maintenance"}  # dept users who can update ticket status

# ── Regex helpers ─────────────────────────────────────────────────────────────
_EMP_ID_RE = re.compile(r'\bEMP-\d+\b', re.IGNORECASE)

def _extract_emp_id(text: str) -> str | None:
    """Return the first EMP-XXXX ID found in text, uppercased, or None."""
    m = _EMP_ID_RE.search(text)
    return m.group(0).upper() if m else None


# ── Intent keyword lists (English + Egyptian Arabic) ──────────────────────────
LEAVE_QUERY_PHRASES = [
    # English
    "leave balance", "leaves remaining", "days left", "days remaining",
    "my leaves", "my leave", "annual leave", "how many days",
    # Egyptian Arabic
    "رصيد الإجازة", "رصيد اجازتي", "رصيد إجازتي", "كام يوم إجازة",
    "كام يوم اجازة", "كام يوم فاضل", "إجازتي", "اجازتي",
    "رسيدي","عندي كاميوم","أيام الإجازة", "فاضلي قد ايه", "عندي كام يوم", "رصيدي",
]

LEAVE_REQUEST_PHRASES = [
    # English
    "request leave", "apply for leave", "book leave", "take leave",
    "i want leave", "i need leave", "request a leave", "apply leave",
    "leave request", "submit leave",
    # Egyptian Arabic
    "عايز إجازة", "عايز اجازة", "عايزة إجازة", "عايزة اجازة",
    "طلب إجازة", "طلب اجازة", "أطلب إجازة", "اطلب اجازة",
    "محتاج إجازة", "محتاج اجازة", "محتاجة إجازة", "محتاجة اجازة",
    "طلب أجازة","هقدم طلب إجازة", "هقدم طلب اجازة", "عايز آخد إجازة", "عايز اخد اجازة",
]

CHECKIN_PHRASES = [
    # English
    "check in", "checking in", "clock in", "clocking in",
    "i'm attending", "i am attending", "mark attendance",
    "i'm here", "i am here", "i arrived", "register attendance",
    "i'm in", "i am in",
    # Egyptian Arabic
    "تسجيل حضور", "سجل حضوري", "سجّل حضوري", "حضرت", "جيت",
    "وصلت", "أنا هنا", "انا هنا", "أنا في الشغل", "انا في الشغل",
    "بدأت شغلي", "دخلت",
]

CHECKOUT_PHRASES = [
    # English
    "check out", "checking out", "clock out", "clocking out",
    "i'm leaving", "i am leaving", "going home", "end of day",
    "signing off", "i'm done for today", "i am done for today",
    "logging off",
    # Egyptian Arabic
    "تسجيل انصراف", "سجل انصرافي", "سجّل انصرافي", "انصرفت",
    "مشيت", "أنا رايح", "انا رايح", "خلصت", "طالع", "نزلت",
    "أنا مشيت", "انا مشيت",
]


# ── Translations ──────────────────────────────────────────────────────────────
STRINGS = {
    "system_error": {
        "en": "System error. Please contact your administrator.",
        "ar": "فيه مشكلة في النظام. تواصل مع المسؤول.",
    },
    "short_message": {
        "en": "Please send a complete message.",
        "ar": "ابعت رسالة أوضح من كده.",
    },
    "cancelled": {
        "en": "Cancelled.",
        "ar": "اتلغى.",
    },
    "error_try_again": {
        "en": "An error occurred. Please try again.",
        "ar": "حصل خطأ. حاول تاني.",
    },
    "access_disabled": {
        "en": "Your access has been disabled. Please contact your administrator.",
        "ar": "وصولك اتوقف. تواصل مع المسؤول.",
    },
    "not_registered_start": {
        "en": "You are not registered. Please send /start to register.",
        "ar": "مش مسجّل. ابعت /start عشان تسجّل.",
    },
    # Registration
    "welcome_new": {
        "en": (
            "Welcome to the DigitalCom HR Assistant!\n\n"
            "To get started, please provide your Employee ID.\n"
            "Example: EMP-1001"
        ),
        "ar": (
            "أهلاً بيك في مساعد الموارد البشرية!\n\n"
            "عشان تبدأ، ابعت رقم موظفك.\n"
            "مثال: EMP-1001"
        ),
    },
    "reg_not_found": {
        "en": (
            "Employee ID '{emp_id}' was not found in the system.\n"
            "Please check your ID and try again, or contact Management."
        ),
        "ar": (
            "مش لاقيين رقم الموظف '{emp_id}' في النظام.\n"
            "اتأكد من الرقم وحاول تاني، أو تواصل مع الإدارة."
        ),
    },
    "reg_already_taken": {
        "en": (
            "Employee ID '{emp_id}' is already registered to another account.\n"
            "Each Employee ID can only be linked to one Telegram account.\n"
            "Please contact Management if you believe this is an error."
        ),
        "ar": (
            "رقم الموظف '{emp_id}' مربوط بحساب تاني.\n"
            "كل رقم موظف يتربط بحساب واحد بس.\n"
            "تواصل مع الإدارة لو فيه غلطة."
        ),
    },
    "reg_success": {
        "en": (
            "Welcome, {name}! You have been registered successfully.\n\n"
            "  Employee ID : {emp_id}\n"
            "  Department  : {department}\n\n"
            "You can ask policy questions, check your leave balance, or request leave."
        ),
        "ar": (
            "أهلاً، {name}! اتسجّلت بنجاح.\n\n"
            "  رقم الموظف : {emp_id}\n"
            "  القسم      : {department}\n\n"
            "تقدر تسأل عن سياسات الشركة، تشوف رصيد إجازتك، أو تطلب إجازة."
        ),
    },
    "reg_management_note": {
        "en": (
            "\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Management Commands\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "📸 Work Orders\n"
            "  /workorder              — submit a work order photo\n"
            "  /pendingorders          — list unactioned pending work orders\n"
            "  /clientreport [name]    — email a client's full history report\n"
            "  /tickets                — view & manage all tickets\n\n"
            "📝 Leave Management\n"
            "  /pending                — list pending leave requests\n"
            "  /approve <id>           — approve a leave request\n"
            "  /reject <id> [reason]   — reject a leave request\n"
            "  /balance <EMP-ID>       — check an employee's leave balance\n\n"
            "👤 Employee Management\n"
            "  /addemployee <ID> <Name> <Dept>\n"
            "  /removeemployee <EMP-ID>\n\n"
            "📊 Attendance\n"
            "  /dailyreport            — today's attendance report"
        ),
        "ar": (
            "\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "أوامر الإدارة\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "📸 أوامر العمل\n"
            "  /workorder              — إرسال صورة أمر عمل\n"
            "  /pendingorders          — أوامر العمل المعلقة بدون إجراء\n"
            "  /clientreport [اسم]     — إرسال تقرير تاريخ العميل بالبريد\n"
            "  /tickets                — عرض وإدارة التذاكر\n\n"
            "📝 إدارة الإجازات\n"
            "  /pending                — طلبات الإجازة المعلقة\n"
            "  /approve <id>           — قبول طلب\n"
            "  /reject <id> [سبب]      — رفض طلب\n"
            "  /balance <EMP-ID>       — رصيد إجازة موظف\n\n"
            "👤 إدارة الموظفين\n"
            "  /addemployee <ID> <الاسم> <القسم>\n"
            "  /removeemployee <EMP-ID>\n\n"
            "📊 الحضور\n"
            "  /dailyreport            — تقرير الحضور اليومي"
        ),
    },
    # /start
    "start_hello": {
        "en": (
            "Hello, {name}! I'm your company policy and HR assistant.\n\n"
            "You can:\n"
            "  - Ask about company policies (answered from official documents)\n"
            "  - Check your leave balance (e.g. 'what's my leave balance')\n"
            "  - Request leave (e.g. 'I want to request leave')\n"
            "  - Record attendance: /checkin  and  /checkout\n\n"
            "Type CANCEL at any time to abort an in-progress leave request."
        ),
        "ar": (
            "أهلاً، {name}! أنا مساعدك لسياسات الشركة والموارد البشرية.\n\n"
            "تقدر:\n"
            "  - تسأل عن سياسات الشركة (من وثائق رسمية)\n"
            "  - تشوف رصيد إجازتك (مثلاً: 'كام يوم إجازة فاضلني')\n"
            "  - تطلب إجازة (مثلاً: 'عايز إجازة')\n"
            "  - تسجّل حضورك: /checkin  و  /checkout\n\n"
            "ابعت 'إلغاء' في أي وقت عشان تلغي طلب الإجازة."
        ),
    },
    "start_management_commands": {
        "en": (
            "\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Management Commands\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "📸 Work Orders\n"
            "  /workorder              — submit a work order photo\n"
            "  /pendingorders          — list unactioned pending work orders\n"
            "  /clientreport [name]    — email a client's full history report\n"
            "  /tickets                — view & manage all tickets\n\n"
            "📝 Leave Management\n"
            "  /pending                — list pending leave requests\n"
            "  /approve <id>           — approve a leave request\n"
            "  /reject <id> [reason]   — reject a leave request\n"
            "  /balance <EMP-ID>       — check an employee's leave balance\n\n"
            "👤 Employee Management\n"
            "  /addemployee <ID> <Name> <Dept>\n"
            "  /removeemployee <EMP-ID>\n\n"
            "📊 Attendance\n"
            "  /dailyreport            — today's attendance report"
        ),
        "ar": (
            "\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "أوامر الإدارة\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "📸 أوامر العمل\n"
            "  /workorder              — إرسال صورة أمر عمل\n"
            "  /pendingorders          — أوامر العمل المعلقة بدون إجراء\n"
            "  /clientreport [اسم]     — إرسال تقرير تاريخ العميل بالبريد\n"
            "  /tickets                — عرض وإدارة التذاكر\n\n"
            "📝 إدارة الإجازات\n"
            "  /pending                — طلبات الإجازة المعلقة\n"
            "  /approve <id>           — قبول طلب\n"
            "  /reject <id> [سبب]      — رفض طلب\n"
            "  /balance <EMP-ID>       — رصيد إجازة موظف\n\n"
            "👤 إدارة الموظفين\n"
            "  /addemployee <ID> <الاسم> <القسم>\n"
            "  /removeemployee <EMP-ID>\n\n"
            "📊 الحضور\n"
            "  /dailyreport            — تقرير الحضور اليومي"
        ),
    },
    # Leave flow
    "no_emp_id": {
        "en": "Your Employee ID is not linked to your account. Please contact Management.",
        "ar": "رقم موظفك مش مربوط بحسابك. تواصل مع الإدارة.",
    },
    "leave_data_error": {
        "en": "Could not retrieve your leave data. Please contact Management.",
        "ar": "مش قادر أجيب بيانات إجازتك. تواصل مع الإدارة.",
    },
    "leave_ask_dates": {
        "en": (
            "Please provide your requested leave dates.\n"
            "Example: 10 March to 14 March\n"
            "Please note that according to Digitalcom policy, leave requests must be submitted at least three (3) days in advance..\n"
        ),
        "ar": (
            "ابعتلي التواريخ اللي عايز تاخد فيها إجازة.\n"
            "مثال: 10 مارس لـ 14 مارس\n"
            "أو: 10 March to 14 March\n"
            "برجاء العلم أنه وفقًا لسياسة شركة ديجيتالكم، يجب تقديم طلبات الإجازة قبلها بثلاثة (3) أيام على الأقل.\n"
        ),
    },
    "leave_date_error": {
        "en": (
            "I couldn't understand those dates. Please use a format like:\n"
            "10 March to 14 March\n\n"
            "Or type CANCEL to abort."
        ),
        "ar": (
            "مش فاهم التواريخ دي. استخدم شكل زي:\n"
            "10 March to 14 March\n\n"
            "أو ابعت 'إلغاء' عشان تلغي."
        ),
    },
    "leave_no_working_days": {
        "en": (
            "The selected dates fall entirely on the weekend (Friday/Saturday).\n"
            "Working days are Sunday to Thursday.\n"
            "Please choose dates that include at least one working day, or type CANCEL to abort."
        ),
        "ar": (
            "التواريخ اللي اخترتها واقعة كلها في الإجازة الأسبوعية (الجمعة/السبت).\n"
            "أيام العمل من الأحد للخميس.\n"
            "اختار تواريخ فيها يوم عمل على الأقل، أو ابعت 'إلغاء' عشان تلغي."
        ),
    },
    "leave_confirm_prompt": {
        "en": (
            "You are requesting {days} day(s) leave:\n"
            "  From : {start}\n"
            "  To   : {end}\n\n"
            "{balance}"
            "Reply YES to confirm or NO to cancel."
        ),
        "ar": (
            "بتطلب إجازة {days} يوم:\n"
            "  من  : {start}\n"
            "  لـ  : {end}\n\n"
            "{balance}"
            "ابعت 'نعم' عشان تأكد أو 'لأ' عشان تلغي."
        ),
    },
    "leave_balance_line": {
        "en": "You currently have {days} day(s) remaining.\n\n",
        "ar": "عندك {days} يوم إجازة فاضل.\n\n",
    },
    "leave_cancelled": {
        "en": "Leave request cancelled.",
        "ar": "طلب الإجازة اتلغى.",
    },
    "leave_confirm_invalid": {
        "en": "Please reply YES to confirm or NO to cancel.",
        "ar": "ابعت 'نعم' عشان تأكد أو 'لأ' عشان تلغي.",
    },
    "leave_emp_data_error": {
        "en": "Could not retrieve your employee data. Please try again.",
        "ar": "مش قادر أجيب بياناتك. حاول تاني.",
    },
    "leave_submitted": {
        "en": (
            "Your leave request #{req_id} has been submitted to Management.\n\n"
            "  Employee : {name} ({emp_id})\n"
            "  From     : {start}\n"
            "  To       : {end}\n"
            "  Days     : {days}\n\n"
            "You will be notified here once Management approves or rejects your request."
        ),
        "ar": (
            "طلب إجازتك #{req_id} اتبعت للإدارة.\n\n"
            "  الموظف : {name} ({emp_id})\n"
            "  من     : {start}\n"
            "  لـ     : {end}\n"
            "  أيام   : {days}\n\n"
            "هتتبلّغ هنا لما الإدارة تقبّل أو ترفض الطلب."
        ),
    },
    "leave_email_failed": {
        "en": (
            "Your leave request #{req_id} has been recorded but the email to Management could not be sent.\n"
            "Please inform Management directly."
        ),
        "ar": (
            "طلب إجازتك #{req_id} اتسجّل بس الإيميل للإدارة ما اتبعتش.\n"
            "كلّم الإدارة مباشرةً."
        ),
    },
    # Attendance
    "checkin_ok": {
        "en": (
            "Check-in recorded!\n\n"
            "  Employee  : {name} ({emp_id})\n"
            "  Time      : {time} (Cairo time)\n\n"
            "Have a productive day!"
        ),
        "ar": (
            "تم تسجيل حضورك!\n\n"
            "  الموظف  : {name} ({emp_id})\n"
            "  الوقت   : {time} (توقيت القاهرة)\n\n"
            "يوم منتج وموفق!"
        ),
    },
    "already_checked_in": {
        "en": "You have already checked in today at {time}.",
        "ar": "إنت عملت تسجيل حضور النهارده الساعة {time} قبل كده.",
    },
    "checkout_ok": {
        "en": (
            "Check-out recorded!\n\n"
            "  Employee  : {name} ({emp_id})\n"
            "  Time      : {time} (Cairo time)\n"
            "{duration}"
            "\nSee you tomorrow!"
        ),
        "ar": (
            "تم تسجيل انصرافك!\n\n"
            "  الموظف  : {name} ({emp_id})\n"
            "  الوقت   : {time} (توقيت القاهرة)\n"
            "{duration}"
            "\nإلى اللقاء بكرة!"
        ),
    },
    "checkout_duration": {
        "en": "  Duration  : {hours:.1f} hours\n",
        "ar": "  المدة    : {hours:.1f} ساعة\n",
    },
    "already_checked_out": {
        "en": "You have already checked out today at {time}.",
        "ar": "إنت عملت تسجيل انصراف النهارده الساعة {time} قبل كده.",
    },
    "not_checked_in": {
        "en": "You haven't checked in today yet. Please check in first.",
        "ar": "ما عملتيش تسجيل حضور النهارده لسه. سجّل حضورك الأول.",
    },
    # Language switching
    "lang_switched_en": {
        "en": "Language set to English.",
        "ar": "Language set to English.",
    },
    "lang_switched_ar": {
        "en": "تم التغيير للعربي.",
        "ar": "تم التغيير للعربي.",
    },
    # Location
    "location_ask_checkin": {
        "en": "Please tap the button below to share your location and complete check-in:",
        "ar": "اضغط الزر عشان تشارك موقعك وتكمل تسجيل الحضور:",
    },
    "location_ask_checkout": {
        "en": "Please tap the button below to share your location and complete check-out:",
        "ar": "اضغط الزر عشان تشارك موقعك وتكمل تسجيل الانصراف:",
    },
    "location_required": {
        "en": "Please tap the 📍 Share Location button to share your location.",
        "ar": "اضغط زر 📍 شارك موقعك عشان تشارك موقعك.",
    },
    "location_ask_update": {
        "en": "Please tap the button below to share your current location:",
        "ar": "اضغط الزر عشان تشارك موقعك الحالي:",
    },
    "location_update_ok": {
        "en": "📍 Location updated at {time}.",
        "ar": "📍 تم تحديث موقعك الساعة {time}.",
    },
    # Voice
    "voice_transcribed": {
        "en": "Transcribed: \"{text}\"",
        "ar": "النص من صوتك: \"{text}\"",
    },
    "voice_error_whisper": {
        "en": (
            "Voice messages require openai-whisper and ffmpeg to be installed.\n"
            "Please type your message instead."
        ),
        "ar": (
            "الرسائل الصوتية محتاجة برنامج Whisper وffmpeg.\n"
            "ابعت رسالتك كتابةً من فضلك."
        ),
    },
    "voice_error_general": {
        "en": "Could not transcribe your voice message. Please type your message instead.",
        "ar": "مش قادر أفهم الرسالة الصوتية. ابعت رسالتك كتابةً من فضلك.",
    },
    # Work order flow
    "workorder_ask_client": {
        "en": (
            "Please type the client's name (Arabic or English).\n"
            "Example: Ahmed Hassan  or  أحمد حسن"
        ),
        "ar": (
            "ابعت اسم العميل (عربي أو إنجليزي).\n"
            "مثال: Ahmed Hassan  أو  أحمد حسن"
        ),
    },
    "workorder_select_client": {
        "en": "Found these matching clients — please select the correct one:",
        "ar": "لاقينا العملاء دول — اختار الصح:",
    },
    "workorder_no_match": {
        "en": (
            "No matching client found for \"{name}\".\n"
            "Please try again with a different spelling, or type CANCEL to abort."
        ),
        "ar": (
            "مش لاقيين عميل باسم \"{name}\".\n"
            "حاول تاني بإملاء مختلف، أو ابعت 'إلغاء' للإلغاء."
        ),
    },
    "workorder_ask_photo": {
        "en": "Please send the work order photo now:",
        "ar": "ابعت صورة أمر العمل دلوقتي:",
    },
    "workorder_photo_only": {
        "en": "Please send a photo — use your camera or gallery to select the work order image.",
        "ar": "ابعت صورة — استخدم الكاميرا أو المعرض عشان تختار صورة أمر العمل.",
    },
    "workorder_photo_hint": {
        "en": "To submit a work order photo, tap the 📸 Work Order button first.",
        "ar": "عشان تبعت صورة أمر عمل، اضغط على زر 📸 أمر عمل الأول.",
    },
    "workorder_submitted": {
        "en": (
            "✅ Work order submitted!\n\n"
            "  Reference   : {req_id}\n"
            "  Client      : {client}\n"
            "  Submitted by: {name}\n\n"
            "Management has been notified and will review the request."
        ),
        "ar": (
            "✅ أمر العمل اتبعت!\n\n"
            "  المرجع   : {req_id}\n"
            "  العميل   : {client}\n"
            "  مقدمه    : {name}\n\n"
            "تم إخطار الإدارة وهيراجعوه."
        ),
    },
    "workorder_email_failed": {
        "en": (
            "Work order recorded (Ref: {req_id}) but the Management notification email could not be sent.\n"
            "Please inform Management directly."
        ),
        "ar": (
            "أمر العمل اتسجّل (مرجع: {req_id}) بس الإيميل للإدارة ما اتبعتش.\n"
            "كلّم الإدارة مباشرةً."
        ),
    },
    "workorder_mgmt_notify": {
        "en": (
            "📋 New Work Order — {req_id}\n\n"
            "  Client      : {client}\n"
            "  Address     : {address}\n"
            "  Submitted by: {emp_name} ({emp_id})\n"
            "  Time        : {time}\n\n"
            "Forward to a department or dismiss:"
        ),
        "ar": (
            "📋 أمر عمل جديد — {req_id}\n\n"
            "  العميل   : {client}\n"
            "  العنوان  : {address}\n"
            "  مقدمه    : {emp_name} ({emp_id})\n"
            "  الوقت    : {time}\n\n"
            "حول لقسم أو ارفض:"
        ),
    },
    "workorder_stored": {
        "en": "✅ Work order {req_id} has been stored for client {client}.",
        "ar": "✅ أمر العمل {req_id} اتحفظ للعميل {client}.",
    },
    "workorder_dismissed": {
        "en": "🗑 Work order {req_id} dismissed.",
        "ar": "🗑 أمر العمل {req_id} اترفض.",
    },
    "workorder_already_done": {
        "en": "This work order has already been processed.",
        "ar": "أمر العمل ده اتعمل له إجراء قبل كده.",
    },
    # Ticket system
    "ticket_created": {
        "en": "✅ Ticket {ticket_id} opened and work order stored.\n  Client : {client}\n  Type   : {dept}",
        "ar": "✅ التذكرة {ticket_id} اتفتحت وأمر العمل اتحفظ.\n  العميل : {client}\n  النوع  : {dept}",
    },
    "ticket_dept_notify": {
        "en": (
            "📋 New {dept} Ticket — {ticket_id}\n\n"
            "  Client      : {client}\n"
            "  Address     : {address}\n"
            "  Work Order  : {req_id}\n"
            "  Submitted by: {emp_name}\n\n"
            "Please take action using the buttons below:"
        ),
        "ar": (
            "📋 تذكرة {dept} جديدة — {ticket_id}\n\n"
            "  العميل  : {client}\n"
            "  العنوان : {address}\n"
            "  أمر عمل : {req_id}\n"
            "  مقدمه   : {emp_name}\n\n"
            "اتخذ الإجراء باستخدام الأزرار أدناه:"
        ),
    },
    "ticket_updated": {
        "en": "✅ Ticket {ticket_id} updated to: {status}",
        "ar": "✅ تذكرة {ticket_id} اتحدّثت إلى: {status}",
    },
    "ticket_mgmt_update_notify": {
        "en": "📬 Ticket {ticket_id} — {client}\n  New status: {status}\n  Updated by: {by}",
        "ar": "📬 تذكرة {ticket_id} — {client}\n  الحالة الجديدة: {status}\n  حدّثها: {by}",
    },
    "ticket_cancelled": {
        "en": "🗑 Ticket {ticket_id} has been cancelled.",
        "ar": "🗑 تذكرة {ticket_id} اتلغت.",
    },
    "ticket_already_done": {
        "en": "This ticket has already been processed or cancelled.",
        "ar": "التذكرة دي اتعمل لها إجراء قبل كده أو اتلغت.",
    },
    "ticket_no_open": {
        "en": "No open tickets at this time.",
        "ar": "مفيش تذاكر مفتوحة دلوقتي.",
    },
    "tickets_header": {
        "en": "📋 Active Tickets ({count})",
        "ar": "📋 التذاكر النشطة ({count})",
    },
    "my_tickets_header": {
        "en": "📋 My Department Tickets ({count})",
        "ar": "📋 تذاكر قسمي ({count})",
    },
}


# ── Menu button labels (bilingual) ───────────────────────────────────────────
BUTTON_LABELS = {
    "en": {
        "checkin":           "✅ Check In",
        "checkout":          "🚪 Check Out",
        "leave_balance":     "📋 Leave Balance",
        "leave_request":     "📝 Request Leave",
        "update_location":   "📍 Update Location",
        "workorder":         "📸 Work Order",
        "tickets":           "🎫 Tickets",
        "my_tickets":        "🎫 My Tickets",
        "lang_toggle":       "🌐 العربية",
        "cancel":            "❌ Cancel",
        "confirm_yes":       "✅ Confirm",
        "confirm_no":        "❌ Cancel",
        "share_location":    "📍 Share Location",
    },
    "ar": {
        "checkin":           "✅ تسجيل حضور",
        "checkout":          "🚪 تسجيل انصراف",
        "leave_balance":     "📋 رصيد إجازتي",
        "leave_request":     "📝 طلب إجازة",
        "update_location":   "📍 تحديث موقعك",
        "workorder":         "📸 أمر عمل",
        "tickets":           "🎫 التذاكر",
        "my_tickets":        "🎫 تذاكري",
        "lang_toggle":       "🌐 English",
        "cancel":            "❌ إلغاء",
        "confirm_yes":       "✅ تأكيد",
        "confirm_no":        "❌ إلغاء",
        "share_location":    "📍 شارك موقعك",
    },
}

# Reverse lookup: button label text → action key (covers both languages)
_ALL_BUTTON_ACTIONS: dict[str, str] = {}
for _blang, _bdict in BUTTON_LABELS.items():
    for _baction, _blabel in _bdict.items():
        _ALL_BUTTON_ACTIONS[_blabel] = _baction

# Cancel labels across all languages — used to reliably detect the Cancel button
# even when "confirm_no" shares the same label and overwrites "cancel" in the dict above.
_CANCEL_LABELS: frozenset = frozenset(v["cancel"] for v in BUTTON_LABELS.values())


def _s(key: str, lang: str, **kwargs) -> str:
    """Look up a translation by key and language, then format with kwargs."""
    entry = STRINGS.get(key, {})
    text = entry.get(lang) or entry.get("en", f"[missing: {key}]")
    return text.format(**kwargs) if kwargs else text


def _detect_lang(text: str) -> str:
    """Return 'ar' if text contains Arabic characters, 'en' otherwise."""
    for ch in text:
        cp = ord(ch)
        if 0x0600 <= cp <= 0x06FF or 0x0750 <= cp <= 0x077F:
            return "ar"
    return "en"


# ── Arabic date normalisation ─────────────────────────────────────────────────
_ARABIC_MONTHS = {
    "يناير": "January", "فبراير": "February", "مارس": "March",
    "أبريل": "April",   "ابريل": "April",    "مايو": "May",
    "يونيو": "June",    "يوليو": "July",      "أغسطس": "August",
    "اغسطس": "August",  "سبتمبر": "September","أكتوبر": "October",
    "اكتوبر": "October","نوفمبر": "November", "ديسمبر": "December",
}
_ARABIC_SEPS = ["لحد", "لـ ", " لـ", "لغاية", "إلى", "الى", "حتى", " ل"]

# Eastern Arabic-Indic digits → ASCII digits
_EASTERN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


# ── Language-switch detection ─────────────────────────────────────────────────
_LANG_SWITCH_EN = {
    "english", "en", "switch to english", "change to english",
    "speak english", "in english", "change language to english",
}
_LANG_SWITCH_AR = {
    "arabic", "ar", "عربي", "بالعربي", "عايز عربي", "كلمني عربي",
    "بالعربية", "اتكلم عربي", "غير اللغة للعربي", "عربية",
}


def _detect_lang_switch(text: str) -> str | None:
    """Return 'en', 'ar', or None if the message is not a language switch request."""
    t = text.strip().lower()
    if t in _LANG_SWITCH_EN:
        return "en"
    if t in _LANG_SWITCH_AR:
        return "ar"
    return None


# ── Keyboard builders ─────────────────────────────────────────────────────────

def build_main_keyboard(lang: str) -> ReplyKeyboardMarkup:
    """Persistent bottom keyboard with the main employee actions + language toggle."""
    b = BUTTON_LABELS.get(lang, BUTTON_LABELS["en"])
    keyboard = [
        [KeyboardButton(b["checkin"]),       KeyboardButton(b["checkout"])],
        [KeyboardButton(b["leave_balance"]), KeyboardButton(b["leave_request"])],
        [KeyboardButton(b["update_location"]), KeyboardButton(b["workorder"])],
        [KeyboardButton(b["lang_toggle"])],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, is_persistent=True)


def build_dept_keyboard(lang: str) -> ReplyKeyboardMarkup:
    """Keyboard for technical / financial / maintenance staff: employee actions + My Tickets."""
    b = BUTTON_LABELS.get(lang, BUTTON_LABELS["en"])
    keyboard = [
        [KeyboardButton(b["checkin"]),       KeyboardButton(b["checkout"])],
        [KeyboardButton(b["leave_balance"]), KeyboardButton(b["leave_request"])],
        [KeyboardButton(b["update_location"]), KeyboardButton(b["workorder"])],
        [KeyboardButton(b["my_tickets"])],
        [KeyboardButton(b["lang_toggle"])],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, is_persistent=True)


def build_cancel_keyboard(lang: str) -> ReplyKeyboardMarkup:
    """Single-button keyboard shown during multi-step flows so the user can abort."""
    b = BUTTON_LABELS.get(lang, BUTTON_LABELS["en"])
    return ReplyKeyboardMarkup(
        [[KeyboardButton(b["cancel"])]],
        resize_keyboard=True,
        is_persistent=True,
    )


def build_confirm_inline(lang: str) -> InlineKeyboardMarkup:
    """Inline YES / NO keyboard attached to the leave confirmation message."""
    b = BUTTON_LABELS.get(lang, BUTTON_LABELS["en"])
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(b["confirm_yes"], callback_data="leave_confirm:yes"),
        InlineKeyboardButton(b["confirm_no"],  callback_data="leave_confirm:no"),
    ]])


def build_location_keyboard(lang: str) -> ReplyKeyboardMarkup:
    """One-tap location share button + cancel, shown during check-in/out."""
    b = BUTTON_LABELS.get(lang, BUTTON_LABELS["en"])
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(b["share_location"], request_location=True)],
            [KeyboardButton(b["cancel"])],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def _keyboard_for(user_record: dict | None, lang: str) -> ReplyKeyboardMarkup | ReplyKeyboardRemove | None:
    """Return the appropriate keyboard based on user role, or None if unregistered."""
    if user_record is None:
        return None
    role = user_record.get("role", "general")
    if role in MANAGEMENT_ROLES:
        return ReplyKeyboardRemove()
    if role in DEPT_ROLES:
        return build_dept_keyboard(lang)
    return build_main_keyboard(lang)


def _normalize_date_text(text: str) -> str:
    # Convert Eastern Arabic-Indic numerals (٠١٢٣٤٥٦٧٨٩) to ASCII digits first
    text = text.translate(_EASTERN_DIGITS)
    for ar, en in _ARABIC_MONTHS.items():
        text = text.replace(ar, en)
    for sep in _ARABIC_SEPS:
        text = text.replace(sep, " to ")
    return text


# ── Status translation for Arabic leave info ──────────────────────────────────
_STATUS_AR = {
    "Available":   "متاح",
    "Low Balance": "رصيد منخفض",
    "Fully Used":  "مستنفد",
}


# ── User registry helpers ─────────────────────────────────────────────────────

def load_users() -> dict:
    with open(USERS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_employee_id(telegram_id: str, employee_id: str) -> None:
    data = load_users()
    if telegram_id in data["users"]:
        data["users"][telegram_id]["employee_id"] = employee_id
        tmp = USERS_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        tmp.replace(USERS_FILE)


_DEPT_ROLE_MAP = {
    "MANAGEMENT":  "management",
    "ENGINEERING": "engineering",
    "TECHNICAL":   "technical",
    "FINANCIAL":   "financial",
    "MAINTENANCE": "maintenance",
    "GENERAL":     "general",
}


def create_user(telegram_id: str, emp: dict) -> str:
    """
    Register a new user from their Excel employee record.
    Role is determined by department name mapping.
    Returns the assigned role.
    """
    role = _DEPT_ROLE_MAP.get(emp["department"].strip().upper(), "general")
    data = load_users()
    data["users"][telegram_id] = {
        "name": emp["name"],
        "role": role,
        "active": True,
        "employee_id": emp["employee_id"],
    }
    tmp = USERS_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    tmp.replace(USERS_FILE)
    logger.info(f"Registered new user {telegram_id}: {emp['name']} ({emp['employee_id']}) as {role}")
    return role


# ── Reply formatters ──────────────────────────────────────────────────────────

def format_rag_reply(result: dict) -> str:
    if not result["found"]:
        return result["answer"]
    sources_lines = [f"  \u2022 {s['file']} (page {s['page']})" for s in result["sources"]]
    return f"{result['answer']}\n\nSources:\n" + "\n".join(sources_lines)


def format_leave_info(emp: dict, lang: str = "en") -> str:
    if lang == "ar":
        status_display = _STATUS_AR.get(emp["status"], emp["status"])
        return (
            f"رصيد الإجازة لـ {emp['name']} ({emp['employee_id']})\n"
            f"القسم: {emp['department']}\n\n"
            f"  الإجازة السنوية  : {emp['annual_leave']} يوم\n"
            f"  المأخوذ          : {emp['leaves_taken']} يوم\n"
            f"  المتبقي          : {emp['leaves_remaining']} يوم\n"
            f"  الحالة           : {status_display}"
        )
    return (
        f"Leave Balance for {emp['name']} ({emp['employee_id']})\n"
        f"Department: {emp['department']}\n\n"
        f"  Annual entitlement : {emp['annual_leave']} days\n"
        f"  Taken so far       : {emp['leaves_taken']} days\n"
        f"  Remaining          : {emp['leaves_remaining']} days\n"
        f"  Status             : {emp['status']}"
    )


# ── Date parsing ──────────────────────────────────────────────────────────────

def parse_date_range(text: str):
    from dateutil import parser as dateparser
    from datetime import datetime, timedelta

    text = _normalize_date_text(text)
    lower = text.lower()
    if " to " not in lower:
        raise ValueError("No 'to' separator found.")

    parts = lower.split(" to ", 1)
    default_dt = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start = dateparser.parse(parts[0].strip(), default=default_dt)
    end   = dateparser.parse(parts[1].strip(), default=default_dt)

    if end.date() < start.date():
        raise ValueError("End date is before start date.")

    # Count only working days: Sunday(6) through Thursday(0-3); skip Friday(4) & Saturday(5)
    days = 0
    cursor = start.date()
    while cursor <= end.date():
        if cursor.weekday() not in (4, 5):  # 4=Friday, 5=Saturday
            days += 1
        cursor += timedelta(days=1)

    if days == 0:
        raise ValueError("NO_WORKING_DAYS")

    return start.strftime("%d %B %Y"), end.strftime("%d %B %Y"), days


# ── Intent detection ──────────────────────────────────────────────────────────

def detect_intent(text: str) -> str:
    if _detect_lang_switch(text) is not None:
        return "lang_switch"
    lower = text.lower()
    if any(p in lower for p in CHECKIN_PHRASES):
        return "checkin"
    if any(p in lower for p in CHECKOUT_PHRASES):
        return "checkout"
    if any(p in lower for p in LEAVE_REQUEST_PHRASES):
        return "leave_request"
    if any(p in lower for p in LEAVE_QUERY_PHRASES):
        return "leave_query"
    return "rag"


# ── State-machine handler ─────────────────────────────────────────────────────

async def handle_state_machine(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    telegram_id: str,
) -> None:
    state = context.user_data.get("state")
    text  = update.message.text.strip()
    lang  = context.user_data.get("lang", _detect_lang(text))

    # Load user_record so _keyboard_for can decide whether to show the menu
    _users_data  = load_users()
    user_record  = _users_data["users"].get(telegram_id)

    if state == STATE_AWAIT_REGISTRATION:
        emp_id = text.strip().upper()
        registry = load_users().get("employee_registry", {})
        entry = registry.get(emp_id)
        if entry is None:
            await update.message.reply_text(
                _s("reg_not_found", lang, emp_id=text)
            )
            return

        # Block duplicate registrations
        users_data = load_users()
        already_registered = [
            tid for tid, rec in users_data["users"].items()
            if rec.get("employee_id") == emp_id
        ]
        if already_registered:
            await update.message.reply_text(
                _s("reg_already_taken", lang, emp_id=emp_id)
            )
            return

        emp_for_create = {
            "employee_id": emp_id,
            "name": entry["name"],
            "department": entry["department"],
        }
        role = create_user(telegram_id, emp_for_create)
        context.user_data["state"] = None
        context.user_data["lang"] = lang
        mgmt_note = _s("reg_management_note", lang) if role == "management" else ""
        # Reload user_record after registration so the correct keyboard is shown
        new_user_record = load_users()["users"].get(telegram_id)
        await update.message.reply_text(
            _s("reg_success", lang,
               name=entry["name"], emp_id=emp_id,
               department=entry["department"])
            + mgmt_note,
            reply_markup=_keyboard_for(new_user_record, lang),
        )
        return

    if state == STATE_AWAIT_DATES:
        try:
            start_str, end_str, days = parse_date_range(text)
        except ValueError as e:
            if "NO_WORKING_DAYS" in str(e):
                await update.message.reply_text(_s("leave_no_working_days", lang), reply_markup=build_cancel_keyboard(lang))
            else:
                logger.warning(f"Date parse failed for input '{text}': {e}")
                await update.message.reply_text(_s("leave_date_error", lang), reply_markup=build_cancel_keyboard(lang))
            return
        except Exception as e:
            logger.warning(f"Date parse failed for input '{text}': {e}")
            await update.message.reply_text(_s("leave_date_error", lang), reply_markup=build_cancel_keyboard(lang))
            return

        emp_id = context.user_data.get("pending_emp_id")
        emp = leave_handler.get_employee_data(emp_id) if emp_id else None

        context.user_data["pending_start"] = start_str
        context.user_data["pending_end"]   = end_str
        context.user_data["pending_days"]  = days
        context.user_data["state"] = STATE_AWAIT_CONFIRM

        balance_line = (
            _s("leave_balance_line", lang, days=emp["leaves_remaining"])
            if emp else ""
        )
        await update.message.reply_text(
            _s("leave_confirm_prompt", lang,
               days=days, start=start_str, end=end_str,
               balance=balance_line),
            reply_markup=build_confirm_inline(lang),
        )
        return

    if state == STATE_AWAIT_CONFIRM:
        answer = text.strip()
        answer_up = answer.upper()

        NO_TOKENS  = {"NO", "CANCEL", "لأ", "لا", "إلغاء", "الغاء", "إلغاء"}
        YES_TOKENS = {"YES", "Y", "نعم", "آه", "اه", "أيوه", "ايوه", "تمام", "موافق", "اوك", "أوك"}

        if answer_up in {t.upper() for t in NO_TOKENS}:
            context.user_data["state"] = None
            await update.message.reply_text(
                _s("leave_cancelled", lang),
                reply_markup=_keyboard_for(user_record, lang),
            )
            return

        if answer_up not in {t.upper() for t in YES_TOKENS}:
            await update.message.reply_text(_s("leave_confirm_invalid", lang))
            return

        emp_id    = context.user_data.get("pending_emp_id")
        start_str = context.user_data.get("pending_start", "")
        end_str   = context.user_data.get("pending_end", "")
        days      = context.user_data.get("pending_days", 0)
        emp       = leave_handler.get_employee_data(emp_id) if emp_id else None

        context.user_data["state"] = None

        if emp is None:
            await update.message.reply_text(
                _s("leave_emp_data_error", lang),
                reply_markup=_keyboard_for(user_record, lang),
            )
            return

        req_id = leave_handler.save_pending_request(emp, telegram_id, start_str, end_str, days)
        email_ok = leave_handler.send_leave_request_email(emp, start_str, end_str, days, req_id)

        if email_ok:
            await update.message.reply_text(
                _s("leave_submitted", lang,
                   req_id=req_id, name=emp["name"], emp_id=emp["employee_id"],
                   start=start_str, end=end_str, days=days),
                reply_markup=_keyboard_for(user_record, lang),
            )
        else:
            await update.message.reply_text(
                _s("leave_email_failed", lang, req_id=req_id),
                reply_markup=_keyboard_for(user_record, lang),
            )

    if state in (STATE_AWAIT_CHECKIN_LOCATION, STATE_AWAIT_CHECKOUT_LOCATION, STATE_AWAIT_LOCATION_UPDATE):
        # User typed text instead of sharing location — remind them to use the button
        await update.message.reply_text(
            _s("location_required", lang),
            reply_markup=build_location_keyboard(lang),
        )

    if state == STATE_AWAIT_WORKORDER_CLIENT:
        matches = workorder_handler.fuzzy_match_clients(text)
        if not matches:
            await update.message.reply_text(
                _s("workorder_no_match", lang, name=text),
                reply_markup=build_cancel_keyboard(lang),
            )
            return

        # Build inline keyboard: each button shows name + truncated address
        buttons = []
        for client in matches:
            short_addr = (client["address"][:45] + "…") if len(client["address"]) > 45 else client["address"]
            label = f"{client['name']}  |  {short_addr}"
            buttons.append([InlineKeyboardButton(label, callback_data=f"wo_client:{client['row']}")])
        buttons.append([InlineKeyboardButton("❌ None of these", callback_data="wo_cancel")])

        await update.message.reply_text(
            _s("workorder_select_client", lang),
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if state == STATE_AWAIT_CLIENTREPORT_NAME:
        matches = workorder_handler.fuzzy_match_clients(text)
        if not matches:
            await update.message.reply_text(
                f"No clients found matching '{text}'. Please try a different name.",
                reply_markup=build_cancel_keyboard(lang),
            )
            return

        buttons = []
        for client in matches:
            short_addr = (client["address"][:45] + "…") if len(client["address"]) > 45 else client["address"]
            label = f"{client['name']}  |  {short_addr}"
            buttons.append([InlineKeyboardButton(label, callback_data=f"cr_client:{client['row']}")])
        buttons.append([InlineKeyboardButton("❌ None of these", callback_data="cr_cancel")])

        await update.message.reply_text(
            "Select the client to generate a report for:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if state == STATE_AWAIT_WORKORDER_PHOTO:
        # Employee typed text when we're waiting for a photo
        await update.message.reply_text(
            _s("workorder_photo_only", lang),
            reply_markup=build_cancel_keyboard(lang),
        )


# ── Location handler ──────────────────────────────────────────────────────────

async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle a shared location — completes pending check-in or check-out."""
    telegram_id = str(update.message.from_user.id)
    lang = context.user_data.get("lang", "en")

    try:
        users_data = load_users()
    except Exception as e:
        logger.error(f"Failed to load users.json in handle_location: {e}")
        return

    user_record = users_data["users"].get(telegram_id)
    if user_record is None or not user_record.get("active", False):
        return  # silently ignore unauthenticated location shares

    loc = update.message.location
    loc_dict = {"latitude": loc.latitude, "longitude": loc.longitude}
    state = context.user_data.get("state")

    if state == STATE_AWAIT_CHECKIN_LOCATION:
        pending = context.user_data.get("pending_checkin", {})
        emp_id     = pending.get("emp_id")
        name       = pending.get("name", "")
        department = pending.get("department", "")
        context.user_data["state"] = None
        context.user_data.pop("pending_checkin", None)

        if not emp_id:
            await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))
            return

        ok, result = attendance_handler.record_checkin(emp_id, name, department, location=loc_dict)
        if ok:
            await update.message.reply_text(
                _s("checkin_ok", lang, name=name, emp_id=emp_id, time=result),
                reply_markup=_keyboard_for(user_record, lang),
            )
        else:
            error_code, extra = result
            if error_code == "ALREADY_CHECKED_IN":
                await update.message.reply_text(
                    _s("already_checked_in", lang, time=extra),
                    reply_markup=_keyboard_for(user_record, lang),
                )
            else:
                await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))

    elif state == STATE_AWAIT_CHECKOUT_LOCATION:
        pending = context.user_data.get("pending_checkout", {})
        emp_id = pending.get("emp_id")
        name   = pending.get("name", user_record.get("name", ""))
        context.user_data["state"] = None
        context.user_data.pop("pending_checkout", None)

        if not emp_id:
            await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))
            return

        ok, result = attendance_handler.record_checkout(emp_id, location=loc_dict)
        if ok:
            time_str, hours = result
            duration_line = _s("checkout_duration", lang, hours=hours) if hours is not None else ""
            await update.message.reply_text(
                _s("checkout_ok", lang, name=name, emp_id=emp_id,
                   time=time_str, duration=duration_line),
                reply_markup=_keyboard_for(user_record, lang),
            )
        else:
            error_code, extra = result
            if error_code == "ALREADY_CHECKED_OUT":
                await update.message.reply_text(
                    _s("already_checked_out", lang, time=extra),
                    reply_markup=_keyboard_for(user_record, lang),
                )
            elif error_code == "NOT_CHECKED_IN":
                await update.message.reply_text(_s("not_checked_in", lang), reply_markup=_keyboard_for(user_record, lang))
            else:
                await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))

    elif state == STATE_AWAIT_LOCATION_UPDATE:
        emp_id = user_record.get("employee_id", "")
        name   = user_record.get("name", "")

        if not emp_id:
            context.user_data["state"] = None
            await update.message.reply_text(_s("no_emp_id", lang), reply_markup=_keyboard_for(user_record, lang))
            return

        ok, result = attendance_handler.record_location_update(emp_id, loc_dict)
        if ok:
            # Keep state active — employee can share more locations until they cancel or check out
            await update.message.reply_text(
                _s("location_update_ok", lang, time=result),
                reply_markup=build_location_keyboard(lang),
            )
        else:
            error_code, extra = result
            context.user_data["state"] = None
            if error_code == "ALREADY_CHECKED_OUT":
                await update.message.reply_text(
                    _s("already_checked_out", lang, time=extra),
                    reply_markup=_keyboard_for(user_record, lang),
                )
            else:
                await update.message.reply_text(_s("not_checked_in", lang), reply_markup=_keyboard_for(user_record, lang))


# ── Work order photo handler ─────────────────────────────────────────────────

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle incoming photos.
    If the user is in STATE_AWAIT_WORKORDER_PHOTO: process the work order.
    Otherwise: prompt them to use the Work Order button first.
    """
    from io import BytesIO
    from datetime import datetime, timezone

    telegram_id = str(update.message.from_user.id)
    lang = context.user_data.get("lang", "en")

    try:
        users_data = load_users()
    except Exception as e:
        logger.error(f"Failed to load users.json in handle_photo: {e}")
        return

    user_record = users_data["users"].get(telegram_id)
    if user_record is None or not user_record.get("active", False):
        return  # silently ignore unauthenticated uploads

    state = context.user_data.get("state")

    if state != STATE_AWAIT_WORKORDER_PHOTO:
        await update.message.reply_text(
            _s("workorder_photo_hint", lang),
            reply_markup=_keyboard_for(user_record, lang),
        )
        return

    client = context.user_data.get("pending_workorder_client")
    if not client:
        context.user_data["state"] = None
        await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    # Download the highest-resolution version of the photo
    try:
        photo_file = await update.message.photo[-1].get_file()
        image_bytes = bytes(await photo_file.download_as_bytearray())
    except Exception as e:
        logger.exception(f"Photo download failed for {telegram_id}: {e}")
        await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    # Gather employee data (fall back to user_record if not in Excel)
    emp_id = user_record.get("employee_id", "")
    emp = leave_handler.get_employee_data(emp_id) if emp_id else None
    if emp is None:
        emp = {"name": user_record.get("name", ""), "employee_id": emp_id or "Unknown"}

    # Reset state before any await that could interleave
    context.user_data["state"] = None
    context.user_data.pop("pending_workorder_client", None)

    now      = datetime.now(timezone.utc)
    filename = f"workorder_{now.strftime('%Y%m%d_%H%M%S')}.jpg"
    req_id   = workorder_handler.save_pending_workorder(emp, client, telegram_id, image_bytes)

    # Email HR
    email_ok = workorder_handler.send_workorder_email(emp, client, image_bytes, filename, req_id)

    if email_ok:
        await update.message.reply_text(
            _s("workorder_submitted", lang,
               req_id=req_id, client=client["name"], name=emp["name"]),
            reply_markup=_keyboard_for(user_record, lang),
        )
    else:
        await update.message.reply_text(
            _s("workorder_email_failed", lang, req_id=req_id),
            reply_markup=_keyboard_for(user_record, lang),
        )

    # Notify all active Management users in Telegram with the photo + department ticket buttons
    now_str  = now.strftime("%Y-%m-%d %H:%M UTC")
    caption  = _s("workorder_mgmt_notify", "en",
                  req_id=req_id, client=client["name"], address=client["address"],
                  emp_name=emp["name"], emp_id=emp.get("employee_id", ""),
                  time=now_str)
    mgmt_kbd = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💰 Financial Ticket",  callback_data=f"wo_ticket:financial:{req_id}"),
            InlineKeyboardButton("🔧 Technical Ticket",  callback_data=f"wo_ticket:technical:{req_id}"),
        ],
        [
            InlineKeyboardButton("🔨 Maintenance Ticket", callback_data=f"wo_ticket:maintenance:{req_id}"),
            InlineKeyboardButton("💾 Store Only",         callback_data=f"wo_store_only:{req_id}"),
        ],
        [
            InlineKeyboardButton("🗑 Dismiss",            callback_data=f"wo_dismiss:{req_id}"),
        ],
    ])

    for mgmt_tid, mgmt_rec in users_data["users"].items():
        if mgmt_rec.get("role") in MANAGEMENT_ROLES and mgmt_rec.get("active", False):
            try:
                await context.bot.send_photo(
                    chat_id=mgmt_tid,
                    photo=BytesIO(image_bytes),
                    caption=caption,
                    reply_markup=mgmt_kbd,
                )
            except Exception as e:
                logger.warning(f"Failed to send work order notification to Management {mgmt_tid}: {e}")


# ── Leave query intent ────────────────────────────────────────────────────────

async def handle_leave_query_intent(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_record: dict,
) -> None:
    lang = context.user_data.get("lang", "en")

    if _require_management(user_record):
        mentioned = _extract_emp_id(update.message.text)
        if mentioned:
            emp = leave_handler.get_employee_data(mentioned)
            if emp is None:
                await update.message.reply_text(
                    _s("reg_not_found", lang, emp_id=mentioned),
                    reply_markup=_keyboard_for(user_record, lang),
                )
            else:
                await update.message.reply_text(
                    format_leave_info(emp, lang),
                    reply_markup=_keyboard_for(user_record, lang),
                )
            return

    emp_id = user_record.get("employee_id", "")
    if not emp_id:
        await update.message.reply_text(_s("no_emp_id", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    emp = leave_handler.get_employee_data(emp_id)
    if emp is None:
        await update.message.reply_text(_s("leave_data_error", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    await update.message.reply_text(format_leave_info(emp, lang), reply_markup=_keyboard_for(user_record, lang))


# ── Leave request intent ──────────────────────────────────────────────────────

async def handle_leave_request_intent(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_record: dict,
) -> None:
    lang = context.user_data.get("lang", "en")
    emp_id = user_record.get("employee_id", "")
    if not emp_id:
        await update.message.reply_text(_s("no_emp_id", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    emp = leave_handler.get_employee_data(emp_id)
    if emp is None:
        await update.message.reply_text(_s("leave_data_error", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    # Persist language into state machine turns
    context.user_data["lang"] = lang
    context.user_data["pending_emp_id"] = emp["employee_id"]
    context.user_data["state"] = STATE_AWAIT_DATES
    await update.message.reply_text(
        f"{format_leave_info(emp, lang)}\n\n" + _s("leave_ask_dates", lang),
        reply_markup=build_cancel_keyboard(lang),
    )


# ── Attendance intent helpers ─────────────────────────────────────────────────

def _get_emp_info(user_record: dict) -> tuple[str, str, str] | None:
    """Return (employee_id, name, department) from user_record, or None if missing."""
    emp_id = user_record.get("employee_id", "")
    name   = user_record.get("name", "")
    if not emp_id:
        return None
    users_data = load_users()
    registry   = users_data.get("employee_registry", {})
    entry      = registry.get(emp_id, {})
    department = entry.get("department", "Unknown")
    return emp_id, name, department


async def handle_workorder_intent(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_record: dict,
) -> None:
    """Entry point for the work-order submission flow."""
    lang = context.user_data.get("lang", "en")
    emp_id = user_record.get("employee_id", "")
    if not emp_id:
        await update.message.reply_text(_s("no_emp_id", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    context.user_data["state"] = STATE_AWAIT_WORKORDER_CLIENT
    await update.message.reply_text(
        _s("workorder_ask_client", lang),
        reply_markup=build_cancel_keyboard(lang),
    )


async def handle_checkin_intent(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_record: dict,
) -> None:
    lang = context.user_data.get("lang", "en")
    info = _get_emp_info(user_record)
    if info is None:
        await update.message.reply_text(_s("no_emp_id", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    emp_id, name, department = info
    context.user_data["pending_checkin"] = {"emp_id": emp_id, "name": name, "department": department}
    context.user_data["state"] = STATE_AWAIT_CHECKIN_LOCATION
    await update.message.reply_text(
        _s("location_ask_checkin", lang),
        reply_markup=build_location_keyboard(lang),
    )


async def handle_checkout_intent(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_record: dict,
) -> None:
    lang = context.user_data.get("lang", "en")
    info = _get_emp_info(user_record)
    if info is None:
        await update.message.reply_text(_s("no_emp_id", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    emp_id, name, _ = info
    context.user_data["pending_checkout"] = {"emp_id": emp_id, "name": name}
    context.user_data["state"] = STATE_AWAIT_CHECKOUT_LOCATION
    await update.message.reply_text(
        _s("location_ask_checkout", lang),
        reply_markup=build_location_keyboard(lang),
    )


async def handle_checkin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/checkin — Record your attendance for today."""
    telegram_id = str(update.message.from_user.id)
    users_data  = load_users()
    user_record = users_data["users"].get(telegram_id)
    lang        = context.user_data.get("lang", "en")

    if user_record is None:
        await update.message.reply_text(_s("not_registered_start", lang))
        return
    if not user_record.get("active", False):
        await update.message.reply_text(_s("access_disabled", lang))
        return

    await handle_checkin_intent(update, context, user_record)


async def handle_checkout_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/checkout — Record your departure for today."""
    telegram_id = str(update.message.from_user.id)
    users_data  = load_users()
    user_record = users_data["users"].get(telegram_id)
    lang        = context.user_data.get("lang", "en")

    if user_record is None:
        await update.message.reply_text(_s("not_registered_start", lang))
        return
    if not user_record.get("active", False):
        await update.message.reply_text(_s("access_disabled", lang))
        return

    await handle_checkout_intent(update, context, user_record)


# ── HR commands ───────────────────────────────────────────────────────────────

def _require_management(user_record: dict | None) -> bool:
    """Return True if user has a Management-level role."""
    return user_record is not None and user_record.get("role") in MANAGEMENT_ROLES


async def handle_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/balance [EMP-ID] — HR only: look up any employee's leave balance."""
    telegram_id = str(update.message.from_user.id)
    users_data = load_users()
    user_record = users_data["users"].get(telegram_id)

    if not _require_management(user_record):
        await update.message.reply_text("This command is for Management staff only.")
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /balance <EMP-ID>\nExample: /balance EMP-1001"
        )
        return

    emp_id = context.args[0].strip().upper()
    emp = leave_handler.get_employee_data(emp_id)
    if emp is None:
        await update.message.reply_text(f"Employee ID '{emp_id}' was not found.")
        return

    lang = context.user_data.get("lang", "en")
    await update.message.reply_text(format_leave_info(emp, lang))


async def handle_addemployee(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/addemployee <EMP-ID> <Full Name> <Department> — HR only: add a new employee."""
    telegram_id = str(update.message.from_user.id)
    users_data = load_users()
    user_record = users_data["users"].get(telegram_id)

    if not _require_management(user_record):
        await update.message.reply_text("This command is for Management staff only.")
        return

    if not context.args or len(context.args) < 3:
        await update.message.reply_text(
            "Usage: /addemployee <EMP-ID> <Full Name> <Department>\n"
            "Example: /addemployee EMP-1101 Ahmed Hassan Engineering\n\n"
            "The last word is the department; everything in between is the name."
        )
        return

    import re as _re
    emp_id = context.args[0].strip().upper()

    if not _re.fullmatch(r'EMP-\d+', emp_id):
        await update.message.reply_text(
            f"Invalid Employee ID format: '{emp_id}'\n\n"
            "The ID must start with EMP- followed by numbers (e.g. EMP-1103).\n\n"
            "Correct usage:\n"
            "  /addemployee <EMP-ID> <Full Name> <Department>\n"
            "  Example: /addemployee EMP-1103 Ahmed Hassan Engineering"
        )
        return

    department = context.args[-1].strip()
    name = " ".join(context.args[1:-1]).strip()

    if not name:
        await update.message.reply_text(
            "Could not parse the employee name. Please use:\n"
            "/addemployee <EMP-ID> <Full Name> <Department>\n"
            "Example: /addemployee EMP-1103 Ahmed Hassan Engineering"
        )
        return

    users_data = load_users()
    registry = users_data.get("employee_registry", {})
    if emp_id in registry:
        await update.message.reply_text(
            f"Employee ID '{emp_id}' already exists in the system."
        )
        return

    ok = leave_handler.add_employee_to_excel(emp_id, name, department)
    if not ok:
        await update.message.reply_text(
            f"Failed to add '{emp_id}' to the database. The ID may already exist in the Excel file."
        )
        return

    role = _DEPT_ROLE_MAP.get(department.strip().upper(), "general")
    users_data["employee_registry"][emp_id] = {
        "name": name,
        "department": department,
        "role": role,
    }
    tmp = USERS_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(users_data, f, indent=2, ensure_ascii=False)
    tmp.replace(USERS_FILE)

    # Create the per-employee attendance file immediately
    attendance_handler.ensure_employee_file(emp_id, name, department)

    await update.message.reply_text(
        f"Employee added successfully.\n\n"
        f"  ID         : {emp_id}\n"
        f"  Name       : {name}\n"
        f"  Department : {department}\n"
        f"  Role       : {role}\n\n"
        "They can now register by messaging the bot and sending /start."
    )


async def handle_removeemployee(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/removeemployee <EMP-ID> — HR only: remove an employee from the system."""
    telegram_id = str(update.message.from_user.id)
    users_data = load_users()
    user_record = users_data["users"].get(telegram_id)

    if not _require_management(user_record):
        await update.message.reply_text("This command is for Management staff only.")
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /removeemployee <EMP-ID>\n"
            "Example: /removeemployee EMP-1103"
        )
        return

    import re as _re
    emp_id = context.args[0].strip().upper()
    if not _re.fullmatch(r'EMP-\d+', emp_id):
        await update.message.reply_text(
            f"Invalid Employee ID format: '{emp_id}'\n"
            "Must be EMP- followed by numbers (e.g. EMP-1103)."
        )
        return

    registry = users_data.get("employee_registry", {})
    if emp_id not in registry:
        await update.message.reply_text(f"Employee ID '{emp_id}' was not found in the system.")
        return

    emp_name = registry[emp_id].get("name", emp_id)

    excel_ok = leave_handler.remove_employee_from_excel(emp_id)

    del users_data["employee_registry"][emp_id]

    to_remove = [tid for tid, rec in users_data["users"].items()
                 if rec.get("employee_id") == emp_id]
    for tid in to_remove:
        del users_data["users"][tid]

    tmp = USERS_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(users_data, f, indent=2, ensure_ascii=False)
    tmp.replace(USERS_FILE)

    # Delete the per-employee attendance file
    att_path = attendance_handler.ATTENDANCE_DIR / f"{emp_id}.xlsx"
    if att_path.exists():
        att_path.unlink()

    excel_note = "" if excel_ok else "\n\nWarning: could not remove from Excel (file may be open)."
    unregistered = f"\n  Telegram registrations removed: {len(to_remove)}" if to_remove else ""
    await update.message.reply_text(
        f"Employee removed successfully.\n\n"
        f"  ID   : {emp_id}\n"
        f"  Name : {emp_name}"
        f"{unregistered}"
        f"{excel_note}"
    )


async def handle_dailyreport(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """/dailyreport — HR only: show today's check-in / check-out summary."""
    telegram_id = str(update.message.from_user.id)
    users_data = load_users()
    user_record = users_data["users"].get(telegram_id)

    if not _require_management(user_record):
        await update.message.reply_text("This command is for Management staff only.")
        return

    report = attendance_handler.get_daily_report()

    from datetime import datetime as _dt
    try:
        date_label = _dt.strptime(report["date"], "%Y-%m-%d").strftime("%d %B %Y")
    except Exception:
        date_label = report["date"]

    lines = [
        f"Attendance Report — {date_label}",
        f"Generated at: {report['generated_at']}",
        f"Total registered employees: {report['total_employees']}",
        "",
    ]

    # ── Checked in and out ────────────────────────────────────────────────
    co_list = report["checked_in_and_out"]
    lines.append(f"Checked In & Out ({len(co_list)}):")
    if co_list:
        for e in co_list:
            hours_str = f"  ({e['hours']}h)" if e["hours"] is not None else ""
            lines.append(
                f"  {e['emp_id']:<12} {e['name']:<25} "
                f"{e['check_in']} - {e['check_out']}{hours_str}"
            )
    else:
        lines.append("  None")

    lines.append("")

    # ── Still in (checked in, no check-out yet) ───────────────────────────
    si_list = report["still_in"]
    lines.append(f"Currently In — awaiting check-out ({len(si_list)}):")
    if si_list:
        for e in si_list:
            lines.append(
                f"  {e['emp_id']:<12} {e['name']:<25} in since {e['check_in']}"
            )
    else:
        lines.append("  None")

    lines.append("")

    # ── Not checked in ────────────────────────────────────────────────────
    ni_list = report["not_checked_in"]
    lines.append(f"Not Checked In ({len(ni_list)}):")
    if ni_list:
        for e in ni_list:
            lines.append(f"  {e['emp_id']:<12} {e['name']}")
    else:
        lines.append("  None")

    # Send in chunks to respect Telegram's 4096-char message limit
    full_text = "\n".join(lines)
    chunk_size = 4000
    for i in range(0, len(full_text), chunk_size):
        await update.message.reply_text(full_text[i:i + chunk_size])


async def handle_pending(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """List all pending leave requests. HR/admin only."""
    telegram_id = str(update.message.from_user.id)
    users_data = load_users()
    user_record = users_data["users"].get(telegram_id)

    if not _require_management(user_record):
        await update.message.reply_text("This command is for Management staff only.")
        return

    pending = leave_handler.get_pending_requests()
    if not pending:
        await update.message.reply_text("No pending leave requests.")
        return

    lines = [f"Pending leave requests ({len(pending)}):"]
    for r in pending:
        lines.append(
            f"\n#{r['id']} — {r['employee_name']} ({r['employee_id']})\n"
            f"  {r['start_date']} to {r['end_date']} ({r['days']} days)\n"
            f"  Dept: {r['department']}"
        )
    lines.append("\nTo approve: /approve <id>")
    lines.append("To reject:  /reject <id> <reason>")
    await update.message.reply_text("\n".join(lines))


async def handle_pendingorders(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """/pendingorders — list work orders awaiting management action. Management/admin only."""
    telegram_id = str(update.message.from_user.id)
    users_data  = load_users()
    user_record = users_data["users"].get(telegram_id)

    if not _require_management(user_record):
        await update.message.reply_text("This command is for Management staff only.")
        return

    pending = workorder_handler.get_all_pending_workorders()
    if not pending:
        await update.message.reply_text("✅ No pending work orders — all have been actioned.")
        return

    lines = [f"📸 Pending Work Orders ({len(pending)}):"]
    for r in pending:
        ts = r.get("timestamp", "")[:16].replace("T", " ")
        lines.append(
            f"\n{r['req_id']}\n"
            f"  Employee : {r['employee_name']} ({r['employee_id']})\n"
            f"  Client   : {r['client_name']}\n"
            f"  Address  : {r['client_address']}\n"
            f"  Received : {ts} UTC"
        )
    lines.append(
        "\nOpen the bot and handle each work order by submitting a new /workorder, "
        "or reply to the original notification."
    )
    await update.message.reply_text("\n".join(lines))


async def handle_clientreport_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/clientreport [name] — email a client's full ticket + work order history. Management/admin only."""
    telegram_id = str(update.message.from_user.id)
    users_data  = load_users()
    user_record = users_data["users"].get(telegram_id)

    if not _require_management(user_record):
        await update.message.reply_text("This command is for Management staff only.")
        return

    lang       = context.user_data.get("lang", "en")
    name_input = " ".join(context.args).strip() if context.args else ""

    if name_input:
        matches = workorder_handler.fuzzy_match_clients(name_input)
        if not matches:
            await update.message.reply_text(
                f"No clients found matching '{name_input}'.\n"
                "Try again: /clientreport <client name>"
            )
            return

        buttons = []
        for client in matches:
            short_addr = (client["address"][:45] + "…") if len(client["address"]) > 45 else client["address"]
            label = f"{client['name']}  |  {short_addr}"
            buttons.append([InlineKeyboardButton(label, callback_data=f"cr_client:{client['row']}")])
        buttons.append([InlineKeyboardButton("❌ None of these", callback_data="cr_cancel")])

        await update.message.reply_text(
            "Select the client to generate a report for:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    else:
        context.user_data["state"] = STATE_AWAIT_CLIENTREPORT_NAME
        await update.message.reply_text(
            "Enter the client name to look up:",
            reply_markup=build_cancel_keyboard(lang),
        )


async def handle_approve(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/approve <id>  — approve a leave request. HR/admin only."""
    telegram_id = str(update.message.from_user.id)
    users_data = load_users()
    user_record = users_data["users"].get(telegram_id)

    if not _require_management(user_record):
        await update.message.reply_text("This command is for Management staff only.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /approve <request_id>")
        return

    req_id = context.args[0].lstrip("#")
    req = leave_handler.approve_request(req_id)

    if req is None:
        await update.message.reply_text(
            f"Request #{req_id} not found or already resolved."
        )
        return

    leave_handler.update_excel_leaves_taken(req["employee_id"], req["days"])

    try:
        await context.bot.send_message(
            chat_id=int(req["telegram_id"]),
            text=(
                f"Your leave request #{req['id']} has been APPROVED.\n\n"
                f"  From : {req['start_date']}\n"
                f"  To   : {req['end_date']}\n"
                f"  Days : {req['days']}\n\n"
                "Enjoy your time off!"
            ),
        )
    except Exception as e:
        logger.warning(f"Could not notify employee {req['telegram_id']}: {e}")

    await update.message.reply_text(
        f"Request #{req_id} approved.\n"
        f"Employee: {req['employee_name']} ({req['employee_id']})\n"
        f"Excel updated: +{req['days']} days added to leaves taken."
    )


async def handle_reject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/reject <id> [reason]  — reject a leave request. HR/admin only."""
    telegram_id = str(update.message.from_user.id)
    users_data = load_users()
    user_record = users_data["users"].get(telegram_id)

    if not _require_management(user_record):
        await update.message.reply_text("This command is for Management staff only.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /reject <request_id> [reason]")
        return

    req_id = context.args[0].lstrip("#")
    reason = " ".join(context.args[1:]) if len(context.args) > 1 else "No reason provided."
    req = leave_handler.reject_request(req_id, reason)

    if req is None:
        await update.message.reply_text(
            f"Request #{req_id} not found or already resolved."
        )
        return

    try:
        await context.bot.send_message(
            chat_id=int(req["telegram_id"]),
            text=(
                f"Your leave request #{req['id']} has been REJECTED.\n\n"
                f"  From   : {req['start_date']}\n"
                f"  To     : {req['end_date']}\n"
                f"  Days   : {req['days']}\n"
                f"  Reason : {reason}\n\n"
                "Please contact HR if you have questions."
            ),
        )
    except Exception as e:
        logger.warning(f"Could not notify employee {req['telegram_id']}: {e}")

    await update.message.reply_text(
        f"Request #{req_id} rejected.\n"
        f"Employee: {req['employee_name']} ({req['employee_id']})\n"
        f"Reason: {reason}"
    )


# ── Telegram handlers ─────────────────────────────────────────────────────────

async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = str(update.message.from_user.id)
    lang = context.user_data.get("lang", "en")
    users_data = load_users()
    user_record = users_data["users"].get(telegram_id)

    if user_record is None:
        context.user_data["state"] = STATE_AWAIT_REGISTRATION
        await update.message.reply_text(_s("welcome_new", lang))
        return

    is_management = _require_management(user_record)
    msg = _s("start_hello", lang, name=user_record["name"])
    if is_management:
        msg += _s("start_management_commands", lang)
    await update.message.reply_text(msg, reply_markup=_keyboard_for(user_record, lang))


async def _dispatch_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    telegram_id: str,
    user_record: dict,
    lang: str,
) -> None:
    """Core intent-dispatch logic, shared by handle_message and handle_voice."""

    if text.upper() in {"CANCEL", "إلغاء", "الغاء"} and context.user_data.get("state"):
        context.user_data["state"] = None
        await update.message.reply_text(_s("cancelled", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    if len(text) < 3:
        await update.message.reply_text(_s("short_message", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    role = user_record["role"]

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action=ChatAction.TYPING
    )

    if context.user_data.get("state"):
        try:
            await handle_state_machine(update, context, telegram_id)
        except Exception as e:
            logger.exception(f"State machine error for user {telegram_id}: {e}")
            context.user_data["state"] = None
            await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    intent = detect_intent(text)

    if intent == "lang_switch":
        target = _detect_lang_switch(text)
        context.user_data["lang"] = target
        key = "lang_switched_ar" if target == "ar" else "lang_switched_en"
        await update.message.reply_text(_s(key, target), reply_markup=_keyboard_for(user_record, target))
        return

    if intent == "checkin":
        try:
            await handle_checkin_intent(update, context, user_record)
        except Exception as e:
            logger.exception(f"Check-in error for user {telegram_id}: {e}")
            await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    if intent == "checkout":
        try:
            await handle_checkout_intent(update, context, user_record)
        except Exception as e:
            logger.exception(f"Check-out error for user {telegram_id}: {e}")
            await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    if intent == "leave_query":
        try:
            await handle_leave_query_intent(update, context, user_record)
        except Exception as e:
            logger.exception(f"Leave query error for user {telegram_id}: {e}")
            await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    if intent == "leave_request":
        try:
            await handle_leave_request_intent(update, context, user_record)
        except Exception as e:
            logger.exception(f"Leave request error for user {telegram_id}: {e}")
            await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))
        return

    try:
        result = query_engine.query(text, role, reply_lang=lang)
        reply = format_rag_reply(result)
        await update.message.reply_text(reply, reply_markup=_keyboard_for(user_record, lang))
    except Exception as e:
        logger.exception(f"RAG error for user {telegram_id}: {e}")
        await update.message.reply_text(_s("error_try_again", lang), reply_markup=_keyboard_for(user_record, lang))


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = str(update.message.from_user.id)
    text = update.message.text.strip()

    try:
        users_data = load_users()
    except Exception as e:
        logger.error(f"Failed to load users.json: {e}")
        await update.message.reply_text(_s("system_error", "en"))
        return

    user_record = users_data["users"].get(telegram_id)

    # Detect and persist language from actual typed text only.
    # Button labels (e.g. "🌐 العربية") contain Arabic/English but must NOT
    # override the stored language — that would break the language-toggle button.
    if text not in _ALL_BUTTON_ACTIONS:
        detected = _detect_lang(text)
        if detected == "ar" or "lang" not in context.user_data:
            context.user_data["lang"] = detected
    if "lang" not in context.user_data:
        context.user_data["lang"] = "en"
    lang = context.user_data["lang"]

    # Registration flow for new users
    if context.user_data.get("state") == STATE_AWAIT_REGISTRATION:
        try:
            await handle_state_machine(update, context, telegram_id)
        except Exception as e:
            logger.exception(f"Registration error for {telegram_id}: {e}")
            context.user_data["state"] = None
            await update.message.reply_text(_s("error_try_again", lang))
        return

    if user_record is None:
        context.user_data["state"] = STATE_AWAIT_REGISTRATION
        await update.message.reply_text(_s("welcome_new", lang))
        return

    if not user_record.get("active", False):
        await update.message.reply_text(_s("access_disabled", lang))
        return

    # ── Button press interception ─────────────────────────────────────────────
    action = _ALL_BUTTON_ACTIONS.get(text)

    # Cancel button — always works, even mid-flow
    # Check both the action key AND the raw text to handle the case where
    # "confirm_no" shares the same label as "cancel" and overwrites it in
    # _ALL_BUTTON_ACTIONS.
    if action == "cancel" or text in _CANCEL_LABELS:
        context.user_data["state"] = None
        await update.message.reply_text(
            _s("cancelled", lang),
            reply_markup=_keyboard_for(user_record, lang),
        )
        return

    # Language toggle — always works
    if action == "lang_toggle":
        new_lang = "ar" if lang == "en" else "en"
        context.user_data["lang"] = new_lang
        key = "lang_switched_ar" if new_lang == "ar" else "lang_switched_en"
        await update.message.reply_text(
            _s(key, new_lang),
            reply_markup=_keyboard_for(user_record, new_lang),
        )
        return

    # Other menu buttons — only when not inside a multi-step flow
    if action and not context.user_data.get("state"):
        if action == "checkin":
            await handle_checkin_intent(update, context, user_record)
        elif action == "checkout":
            await handle_checkout_intent(update, context, user_record)
        elif action == "leave_balance":
            await handle_leave_query_intent(update, context, user_record)
        elif action == "leave_request":
            await handle_leave_request_intent(update, context, user_record)
        elif action == "update_location":
            context.user_data["state"] = STATE_AWAIT_LOCATION_UPDATE
            await update.message.reply_text(
                _s("location_ask_update", lang),
                reply_markup=build_location_keyboard(lang),
            )
        elif action == "workorder":
            await handle_workorder_intent(update, context, user_record)
        elif action in ("tickets", "my_tickets"):
            await handle_tickets_intent(update, context, user_record)
        return

    await _dispatch_text(update, context, text, telegram_id, user_record, lang)


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Transcribe a voice message then route it through the normal dispatch pipeline."""
    telegram_id = str(update.message.from_user.id)
    lang = context.user_data.get("lang", "en")

    try:
        users_data = load_users()
    except Exception as e:
        logger.error(f"Failed to load users.json in handle_voice: {e}")
        await update.message.reply_text(_s("system_error", lang))
        return

    user_record = users_data["users"].get(telegram_id)

    if user_record is None:
        context.user_data["state"] = STATE_AWAIT_REGISTRATION
        await update.message.reply_text(_s("welcome_new", lang))
        return

    if not user_record.get("active", False):
        await update.message.reply_text(_s("access_disabled", lang))
        return

    if not voice_handler.WHISPER_AVAILABLE:
        await update.message.reply_text(_s("voice_error_whisper", lang))
        return

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action=ChatAction.TYPING
    )

    # Download the OGG voice file to a temp path
    try:
        voice_file = await update.message.voice.get_file()
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        await voice_file.download_to_drive(tmp_path)
    except Exception as e:
        logger.exception(f"Voice download failed for {telegram_id}: {e}")
        await update.message.reply_text(_s("voice_error_general", lang))
        return

    # Transcribe — pass language hint when Arabic is set (improves accuracy);
    # auto-detect (no hint) when English so speaking Arabic auto-switches the session.
    lang_hint = "ar" if lang == "ar" else None
    try:
        transcribed, detected_lang = voice_handler.transcribe_voice(tmp_path, language=lang_hint)
    except Exception as e:
        logger.exception(f"Transcription failed for {telegram_id}: {e}")
        await update.message.reply_text(_s("voice_error_general", lang))
        return
    finally:
        tmp_path.unlink(missing_ok=True)

    if not transcribed:
        await update.message.reply_text(_s("voice_error_general", lang))
        return

    # When no hint was used, auto-update stored language from Whisper's detection
    # (allows speaking Arabic to auto-switch from English mode).
    # When hint was used, the user explicitly chose that language — keep it.
    if lang_hint is None:
        context.user_data["lang"] = detected_lang
        lang = detected_lang

    # Show the transcription to the user
    await update.message.reply_text(_s("voice_transcribed", lang, text=transcribed))

    # Inject transcribed text so state machine can read it, then dispatch
    update.message._unfreeze()
    update.message.text = transcribed
    update.message._freeze()

    await _dispatch_text(update, context, transcribed, telegram_id, user_record, lang)


TICKETS_PAGE_SIZE = 5

_TYPE_FILTER_LABELS = {
    "all":         "All",
    "financial":   "💰 Financial",
    "technical":   "🔧 Technical",
    "maintenance": "🔨 Maintenance",
}


def _build_ticket_list_message(
    open_tickets: list,
    type_filter: str,
    page: int,
    lang: str,
    my_dept: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """
    Build the paginated ticket list message text and inline keyboard.
    If my_dept is set, shows 'My Tickets' header for dept users.
    """
    total = len(open_tickets)
    if total == 0:
        header_key = "my_tickets_header" if my_dept else "tickets_header"
        text = _s(header_key, lang, count=0) + "\n\n" + _s("ticket_no_open", lang)
        return text, InlineKeyboardMarkup([])

    total_pages = max(1, (total + TICKETS_PAGE_SIZE - 1) // TICKETS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    page_tickets = open_tickets[page * TICKETS_PAGE_SIZE : (page + 1) * TICKETS_PAGE_SIZE]

    header_key = "my_tickets_header" if my_dept else "tickets_header"
    lines = [_s(header_key, lang, count=total), ""]
    for t in page_tickets:
        ttype = ticket_handler.TICKET_TYPE_LABELS.get(t["ticket_type"], t["ticket_type"])
        emoji, status_label = ticket_handler.STATUS_LABELS.get(t["status"], ("❓", t["status"]))
        lines.append(f"{t['ticket_id']} | {t['client_name']} | {ttype} | {emoji} {status_label}")
    text = "\n".join(lines)

    buttons: list[list[InlineKeyboardButton]] = []

    # Filter buttons (management only — not needed for dept users who already see their own)
    if not my_dept:
        filter_row = []
        for fkey, flabel in _TYPE_FILTER_LABELS.items():
            label = f"[{flabel}]" if fkey == type_filter else flabel
            filter_row.append(InlineKeyboardButton(label, callback_data=f"tickets_view:{fkey}:0"))
        buttons.append(filter_row)

    # Per-ticket buttons (one per row)
    for t in page_tickets:
        emoji, _ = ticket_handler.STATUS_LABELS.get(t["status"], ("❓", ""))
        ttype_short = {"financial": "💰", "technical": "🔧", "maintenance": "🔨"}.get(t["ticket_type"], "")
        btn_label = f"{ttype_short} {t['ticket_id']} | {t['client_name'][:20]}"
        buttons.append([InlineKeyboardButton(btn_label,
                                             callback_data=f"ticket_detail:{t['ticket_id']}:{type_filter}:{page}")])

    # Pagination
    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("← Prev", callback_data=f"tickets_view:{type_filter}:{page-1}"))
    nav_row.append(InlineKeyboardButton(f"{page+1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("Next →", callback_data=f"tickets_view:{type_filter}:{page+1}"))
    buttons.append(nav_row)

    return text, InlineKeyboardMarkup(buttons)


async def handle_tickets_intent(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_record: dict,
) -> None:
    """Show the ticket list — management sees all, dept users see their own."""
    lang = context.user_data.get("lang", "en")
    role = user_record.get("role", "general")

    if role in MANAGEMENT_ROLES:
        open_tickets = ticket_handler.get_open_tickets()
        text, kbd = _build_ticket_list_message(open_tickets, "all", 0, lang)
    elif role in DEPT_ROLES:
        open_tickets = ticket_handler.get_open_tickets(type_filter=role)
        text, kbd = _build_ticket_list_message(open_tickets, role, 0, lang, my_dept=role)
    else:
        await update.message.reply_text("Tickets are not available for your role.")
        return

    await update.message.reply_text(text, reply_markup=kbd)


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline keyboard callbacks (leave confirmation YES / NO)."""
    query = update.callback_query
    await query.answer()

    telegram_id = str(query.from_user.id)
    lang = context.user_data.get("lang", "en")
    user_record = load_users()["users"].get(telegram_id)

    if query.data == "noop":
        return  # page number button — do nothing

    if query.data == "leave_confirm:no":
        context.user_data["state"] = None
        # Remove the inline keyboard from the prompt message
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            _s("leave_cancelled", lang),
            reply_markup=_keyboard_for(user_record, lang),
        )
        return

    if query.data == "leave_confirm:yes":
        emp_id    = context.user_data.get("pending_emp_id")
        start_str = context.user_data.get("pending_start", "")
        end_str   = context.user_data.get("pending_end", "")
        days      = context.user_data.get("pending_days", 0)
        emp       = leave_handler.get_employee_data(emp_id) if emp_id else None

        context.user_data["state"] = None
        await query.edit_message_reply_markup(reply_markup=None)

        if emp is None:
            await query.message.reply_text(
                _s("leave_emp_data_error", lang),
                reply_markup=_keyboard_for(user_record, lang),
            )
            return

        req_id   = leave_handler.save_pending_request(emp, telegram_id, start_str, end_str, days)
        email_ok = leave_handler.send_leave_request_email(emp, start_str, end_str, days, req_id)

        if email_ok:
            await query.message.reply_text(
                _s("leave_submitted", lang,
                   req_id=req_id, name=emp["name"], emp_id=emp["employee_id"],
                   start=start_str, end=end_str, days=days),
                reply_markup=_keyboard_for(user_record, lang),
            )
        else:
            await query.message.reply_text(
                _s("leave_email_failed", lang, req_id=req_id),
                reply_markup=_keyboard_for(user_record, lang),
            )

    # ── Work order callbacks ───────────────────────────────────────────────────

    if query.data.startswith("wo_client:"):
        # Employee tapped a client match — confirm and ask for photo
        try:
            row = int(query.data.split(":", 1)[1])
        except (ValueError, IndexError):
            await query.message.reply_text(_s("error_try_again", lang))
            return

        clients = workorder_handler.get_all_clients()
        client  = next((c for c in clients if c["row"] == row), None)
        if client is None:
            await query.message.reply_text(_s("error_try_again", lang))
            return

        await query.edit_message_reply_markup(reply_markup=None)
        context.user_data["pending_workorder_client"] = client
        context.user_data["state"] = STATE_AWAIT_WORKORDER_PHOTO

        await query.message.reply_text(
            (
                f"✅ Client confirmed:\n\n"
                f"  Name    : {client['name']}\n"
                f"  Address : {client['address']}\n"
                + (f"  Maps    : {client['maps_url']}\n" if client.get("maps_url") else "")
                + f"\n{_s('workorder_ask_photo', lang)}"
            ),
            reply_markup=build_cancel_keyboard(lang),
        )
        return

    if query.data == "wo_cancel":
        context.user_data["state"] = None
        context.user_data.pop("pending_workorder_client", None)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            _s("cancelled", lang),
            reply_markup=_keyboard_for(user_record, lang),
        )
        return

    # ── Client report callbacks ────────────────────────────────────────────────

    if query.data.startswith("cr_client:"):
        try:
            row = int(query.data.split(":", 1)[1])
        except (ValueError, IndexError):
            await query.message.reply_text(_s("error_try_again", lang))
            return

        clients = workorder_handler.get_all_clients()
        client  = next((c for c in clients if c["row"] == row), None)
        if client is None:
            await query.message.reply_text(_s("error_try_again", lang))
            return

        context.user_data["state"] = None
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(f"⏳ Generating report for {client['name']} and sending email…")

        requester_name = user_record.get("name", "Management") if user_record else "Management"
        ok = workorder_handler.send_client_report_email(client, requester_name)

        if ok:
            await query.message.reply_text(
                f"✅ Client history report for *{client['name']}* sent to the management email.",
                parse_mode="Markdown",
                reply_markup=_keyboard_for(user_record, lang),
            )
        else:
            await query.message.reply_text(
                "❌ Failed to send the report email. Check the email configuration.",
                reply_markup=_keyboard_for(user_record, lang),
            )
        return

    if query.data == "cr_cancel":
        context.user_data["state"] = None
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            _s("cancelled", lang),
            reply_markup=_keyboard_for(user_record, lang),
        )
        return

    if query.data.startswith("wo_ticket:"):
        # Management forwarding a work order to a department — creates a ticket
        parts = query.data.split(":", 2)
        if len(parts) < 3:
            await query.message.reply_text(_s("error_try_again", lang))
            return
        ticket_type = parts[1]   # "financial" | "technical" | "maintenance"
        req_id      = parts[2]

        record = workorder_handler.get_pending_workorder(req_id)
        if record is None or record.get("status") not in ("pending",):
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text(_s("workorder_already_done", lang))
            return

        # 1. Store the work order image permanently
        ok, result = workorder_handler.store_workorder(req_id)
        if not ok:
            await query.message.reply_text(f"Could not store work order: {result}")
            return

        # 2. Create the ticket
        mgmt_name  = user_record.get("name", "Management") if user_record else "Management"
        ticket_id  = ticket_handler.create_ticket(
            req_id, record["client_name"], ticket_type, mgmt_name
        )

        await query.edit_message_reply_markup(reply_markup=None)
        dept_label = ticket_handler.TICKET_TYPE_LABELS.get(ticket_type, ticket_type.title())
        await query.message.reply_text(
            _s("ticket_created", lang,
               ticket_id=ticket_id,
               client=record["client_name"],
               dept=dept_label)
        )

        # 3. Notify all active dept-role users with the photo + state-update buttons
        # `result` is the stored image path returned by store_workorder()
        from io import BytesIO
        from pathlib import Path as _Path
        stored_path = _Path(result)
        try:
            image_bytes_notify = stored_path.read_bytes() if stored_path.exists() else None
        except Exception:
            image_bytes_notify = None

        dept_caption = _s("ticket_dept_notify", "en",
                          dept=dept_label, ticket_id=ticket_id,
                          client=record["client_name"],
                          address=record.get("client_address", ""),
                          req_id=req_id,
                          emp_name=record.get("employee_name", ""))

        # Build state-update buttons based on ticket type
        if ticket_type == "financial":
            dept_kbd = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Confirm / Close", callback_data=f"ticket_update:{ticket_id}:confirmed"),
            ]])
        elif ticket_type == "technical":
            dept_kbd = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Confirm / Close", callback_data=f"ticket_update:{ticket_id}:confirmed"),
            ]])
        else:  # maintenance
            dept_kbd = InlineKeyboardMarkup([[
                InlineKeyboardButton("🔧 Device In Maintenance",
                                     callback_data=f"ticket_update:{ticket_id}:device_in_maintenance"),
            ]])

        all_users = load_users()["users"]
        for dept_tid, dept_rec in all_users.items():
            if dept_rec.get("role") == ticket_type and dept_rec.get("active", False):
                try:
                    if image_bytes_notify:
                        await context.bot.send_photo(
                            chat_id=dept_tid,
                            photo=BytesIO(image_bytes_notify),
                            caption=dept_caption,
                            reply_markup=dept_kbd,
                        )
                    else:
                        await context.bot.send_message(
                            chat_id=dept_tid,
                            text=dept_caption,
                            reply_markup=dept_kbd,
                        )
                except Exception as e:
                    logger.warning(f"Failed to notify dept user {dept_tid}: {e}")
        return

    if query.data.startswith("wo_store_only:"):
        req_id = query.data.split(":", 1)[1]
        record = workorder_handler.get_pending_workorder(req_id)
        if record is None or record.get("status") not in ("pending",):
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text(_s("workorder_already_done", lang))
            return

        ok, result = workorder_handler.store_workorder(req_id)
        await query.edit_message_reply_markup(reply_markup=None)
        if ok:
            await query.message.reply_text(
                f"✅ Work order {req_id} stored for {record['client_name']} — no ticket created."
            )
        else:
            await query.message.reply_text(f"❌ Failed to store work order: {result}")
        return

    if query.data.startswith("wo_dismiss:"):
        req_id = query.data.split(":", 1)[1]
        record = workorder_handler.get_pending_workorder(req_id)
        if record is None or record.get("status") not in ("pending",):
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text(_s("workorder_already_done", lang))
            return

        workorder_handler.dismiss_workorder(req_id)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            _s("workorder_dismissed", lang, req_id=req_id)
        )
        return

    if query.data.startswith("ticket_update:"):
        # Department user updating a ticket's status
        parts = query.data.split(":", 2)
        if len(parts) < 3:
            await query.message.reply_text(_s("error_try_again", lang))
            return
        ticket_id  = parts[1]
        new_status = parts[2]

        ticket = ticket_handler.get_ticket(ticket_id)
        if ticket is None:
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text(_s("ticket_already_done", lang))
            return

        updater_name = user_record.get("name", "Unknown") if user_record else "Unknown"
        ok = ticket_handler.update_ticket_status(ticket_id, new_status, updater_name)
        if not ok:
            await query.message.reply_text(_s("ticket_already_done", lang))
            return

        await query.edit_message_reply_markup(reply_markup=None)
        status_display = ticket_handler.status_display(new_status)
        await query.message.reply_text(
            _s("ticket_updated", lang, ticket_id=ticket_id, status=status_display)
        )

        # If ticket reached a terminal state, store it in the client's history
        updated_ticket = ticket_handler.get_ticket(ticket_id)
        if updated_ticket:
            terminal_set = ticket_handler._TERMINAL_STATES.get(updated_ticket["ticket_type"], set())
            if updated_ticket["status"] in terminal_set:
                ticket_handler.store_ticket_history(updated_ticket)

        # If maintenance ticket is now in maintenance, add the next-step buttons
        if new_status == "device_in_maintenance":
            next_kbd = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Device Maintained",
                                     callback_data=f"ticket_update:{ticket_id}:device_maintained"),
                InlineKeyboardButton("❌ Reject",
                                     callback_data=f"ticket_update:{ticket_id}:rejected"),
            ]])
            await query.message.reply_text(
                f"Ticket {ticket_id}: device is in maintenance. Update when done:",
                reply_markup=next_kbd,
            )

        return

    if query.data.startswith("ticket_cancel:"):
        # Management only — dept users cannot cancel tickets
        role = user_record.get("role", "general") if user_record else "general"
        if role not in MANAGEMENT_ROLES:
            await query.answer("Only management can cancel tickets.", show_alert=True)
            return

        ticket_id = query.data.split(":", 1)[1]
        ticket = ticket_handler.get_ticket(ticket_id)
        if ticket is None:
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text(_s("ticket_already_done", lang))
            return

        ok = ticket_handler.cancel_ticket(ticket_id)
        await query.edit_message_reply_markup(reply_markup=None)
        if ok:
            cancelled_ticket = ticket_handler.get_ticket(ticket_id)
            if cancelled_ticket:
                ticket_handler.store_ticket_history(cancelled_ticket)
            await query.message.reply_text(_s("ticket_cancelled", lang, ticket_id=ticket_id))
        else:
            await query.message.reply_text(_s("ticket_already_done", lang))
        return

    if query.data.startswith("ticket_detail:"):
        # Show full ticket detail with Cancel button
        parts = query.data.split(":", 3)
        ticket_id   = parts[1]
        back_filter = parts[2] if len(parts) > 2 else "all"
        back_page   = int(parts[3]) if len(parts) > 3 else 0

        ticket = ticket_handler.get_ticket(ticket_id)
        if ticket is None:
            await query.message.reply_text(_s("error_try_again", lang))
            return

        type_label   = ticket_handler.TICKET_TYPE_LABELS.get(ticket["ticket_type"], ticket["ticket_type"].title())
        status_disp  = ticket_handler.status_display(ticket["status"])
        created_dt   = ticket["created_at"][:16].replace("T", " ")
        detail_text  = (
            f"🔵 {ticket_id}\n\n"
            f"  Client   : {ticket['client_name']}\n"
            f"  Type     : {type_label}\n"
            f"  Status   : {status_disp}\n"
            f"  Work Order: {ticket['req_id']}\n"
            f"  Created  : {created_dt} by {ticket['created_by_name']}\n"
        )
        if len(ticket["history"]) > 1:
            detail_text += "\n  History:\n"
            for h in ticket["history"]:
                detail_text += f"    {h['at'][:16].replace('T',' ')} — {ticket_handler.status_display(h['status'])} (by {h['by']})\n"

        terminal = ticket_handler._TERMINAL_STATES.get(ticket["ticket_type"], set())
        is_open  = ticket["status"] not in terminal
        role     = user_record.get("role", "general") if user_record else "general"
        back_btn = InlineKeyboardButton("🔙 Back", callback_data=f"tickets_view:{back_filter}:{back_page}")

        kbd_rows: list[list[InlineKeyboardButton]] = []
        if role in MANAGEMENT_ROLES and is_open:
            # Management: Cancel + Back
            kbd_rows.append([
                InlineKeyboardButton("🗑 Cancel Ticket", callback_data=f"ticket_cancel:{ticket_id}"),
                back_btn,
            ])
        elif role in DEPT_ROLES and is_open and ticket["ticket_type"] == role:
            # Dept users: show actionable next-status buttons + Back (no Cancel)
            _STATUS_BTN_LABELS = {
                "confirmed":             "✅ Confirm",
                "device_in_maintenance": "🔧 Device In Maintenance",
                "device_maintained":     "✅ Device Maintained",
                "rejected":              "❌ Reject",
            }
            next_statuses = ticket_handler.valid_next_statuses(ticket)
            action_row = [
                InlineKeyboardButton(
                    _STATUS_BTN_LABELS.get(s, s),
                    callback_data=f"ticket_update:{ticket_id}:{s}",
                )
                for s in next_statuses
            ]
            if action_row:
                kbd_rows.append(action_row)
            kbd_rows.append([back_btn])
        else:
            kbd_rows.append([back_btn])

        await query.edit_message_text(detail_text, reply_markup=InlineKeyboardMarkup(kbd_rows))
        return

    if query.data.startswith("tickets_view:"):
        parts       = query.data.split(":", 2)
        type_filter = parts[1] if len(parts) > 1 else "all"
        page        = int(parts[2]) if len(parts) > 2 else 0

        role = user_record.get("role", "general") if user_record else "general"
        if role in DEPT_ROLES:
            # Dept users always stay scoped to their own ticket type
            open_tickets = ticket_handler.get_open_tickets(type_filter=role)
            text, kbd = _build_ticket_list_message(open_tickets, role, page, lang, my_dept=role)
        else:
            open_tickets = ticket_handler.get_open_tickets(type_filter if type_filter != "all" else None)
            text, kbd = _build_ticket_list_message(open_tickets, type_filter, page, lang)
        await query.edit_message_text(text, reply_markup=kbd)
        return


async def handle_workorder_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/workorder — Start the work order submission flow."""
    telegram_id = str(update.message.from_user.id)
    users_data  = load_users()
    user_record = users_data["users"].get(telegram_id)
    lang        = context.user_data.get("lang", "en")

    if user_record is None:
        await update.message.reply_text(_s("not_registered_start", lang))
        return
    if not user_record.get("active", False):
        await update.message.reply_text(_s("access_disabled", lang))
        return

    await handle_workorder_intent(update, context, user_record)


async def handle_tickets_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/tickets — View all tickets (management only)."""
    telegram_id = str(update.message.from_user.id)
    users_data  = load_users()
    user_record = users_data["users"].get(telegram_id)
    lang        = context.user_data.get("lang", "en")

    if user_record is None:
        await update.message.reply_text(_s("not_registered_start", lang))
        return
    if not user_record.get("active", False):
        await update.message.reply_text(_s("access_disabled", lang))
        return

    await handle_tickets_intent(update, context, user_record)


def main():
    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", handle_start))
    app.add_handler(CommandHandler("checkin", handle_checkin_command))
    app.add_handler(CommandHandler("checkout", handle_checkout_command))
    app.add_handler(CommandHandler("workorder", handle_workorder_command))
    app.add_handler(CommandHandler("tickets", handle_tickets_command))
    app.add_handler(CommandHandler("pending", handle_pending))
    app.add_handler(CommandHandler("pendingorders", handle_pendingorders))
    app.add_handler(CommandHandler("clientreport", handle_clientreport_command))
    app.add_handler(CommandHandler("approve", handle_approve))
    app.add_handler(CommandHandler("reject", handle_reject))
    app.add_handler(CommandHandler("balance", handle_balance))
    app.add_handler(CommandHandler("addemployee", handle_addemployee))
    app.add_handler(CommandHandler("removeemployee", handle_removeemployee))
    app.add_handler(CommandHandler("dailyreport", handle_dailyreport))
    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))

    # Sync attendance files with the employee registry at startup.
    # This catches any employees added/removed by direct edits to users.json.
    try:
        registry = load_users().get("employee_registry", {})
        created, removed = attendance_handler.sync_attendance_files(registry)
        if created or removed:
            logger.info(f"Attendance sync at startup: created={created}, removed={removed}")
    except Exception as e:
        logger.warning(f"Attendance sync at startup failed: {e}")

    logger.info("Bot starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
