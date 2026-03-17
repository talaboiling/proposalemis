"""
main.py – Proposal Bot
======================
Roles
  admin    – manage roles, view everything, debug
  reviewer – preliminary check (accept / reject)
  expert   – score proposals on 6 criteria (once per proposal)
  user     – submit proposals

Flow
  user    → submits → NEW
  reviewer → accepts → EXPERTISE | rejects → REJECTED
  all experts score → SUMMARY computed → APPROVED / REJECTED
"""

import json
import logging
import os
import tempfile
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from google_sheets import (
    SheetsClient,
    STATUS_NEW,
    STATUS_REVIEW,
    STATUS_EXPERTISE,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_PENDING,
)
from local_storage import ensure_storage, save_file, list_files

# ─── Env & logging ───────────────────────────────────────────────────────────

load_dotenv()
logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "")
CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "creds/credentials.json")
ROLES_FILE = "roles.json"

SCORE_THRESHOLD = 3.5

# ─── Conversation states ──────────────────────────────────────────────────────
(
    S_FULL_NAME, S_POSITION, S_TITLE, S_RISKS, S_RESULTS,
    S_DEADLINES, S_EXPENSES, S_FILES,
) = range(8)

# Expert scoring states  (criterion index stored in context)
S_SCORING = 100

# ─── Criteria ────────────────────────────────────────────────────────────────
CRITERIA = [
    ("актуальность",    "Актуальность"),
    ("реализуемость",   "Реализуемость"),
    ("эффект",          "Экономический эффект"),
    ("инновационность", "Инновационность"),
    ("риски",           "Управление рисками"),
    ("качество",        "Качество описания"),
]

# ─── Roles helpers ────────────────────────────────────────────────────────────

def load_roles() -> dict:
    if not Path(ROLES_FILE).exists():
        return {"admins": [], "reviewers": [], "experts": []}
    with open(ROLES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)

def save_roles(roles: dict):
    with open(ROLES_FILE, "w", encoding="utf-8") as f:
        json.dump(roles, f, ensure_ascii=False, indent=2)

def _match(user_id: int, username: str, entry) -> bool:
    if isinstance(entry, int):
        return entry == user_id
    if isinstance(entry, str):
        uname = (username or "").lstrip("@").lower()
        return entry.lstrip("@").lower() == uname
    return False

def has_role(user_id: int, username: str, role: str) -> bool:
    roles = load_roles()
    return any(_match(user_id, username, e) for e in roles.get(role, []))

def is_admin(uid, uname):    return has_role(uid, uname, "admins")
def is_reviewer(uid, uname): return has_role(uid, uname, "reviewers")
def is_expert(uid, uname):   return has_role(uid, uname, "experts")

def get_user_roles(uid, uname) -> list[str]:
    out = []
    if is_admin(uid, uname):    out.append("admin")
    if is_reviewer(uid, uname): out.append("reviewer")
    if is_expert(uid, uname):   out.append("expert")
    if not out:                  out.append("user")
    return out

# ─── Sheets singleton ─────────────────────────────────────────────────────────

_sheets: SheetsClient | None = None

def sheets() -> SheetsClient:
    global _sheets
    if _sheets is None:
        _sheets = SheetsClient(CREDENTIALS_FILE, SPREADSHEET_ID)
    return _sheets

# ─── Keyboards ───────────────────────────────────────────────────────────────

def main_menu_kb(uid, uname) -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton("📝 Подать предложение", callback_data="new_proposal")]]
    if is_reviewer(uid, uname) or is_admin(uid, uname):
        buttons.append([InlineKeyboardButton("🔍 Заявки на проверку", callback_data="review_list")])
    if is_expert(uid, uname) or is_admin(uid, uname):
        buttons.append([InlineKeyboardButton("🎓 Заявки на экспертизу", callback_data="expert_list")])
    if is_admin(uid, uname):
        buttons.append([InlineKeyboardButton("⚙️ Управление ролями", callback_data="admin_roles")])
    return InlineKeyboardMarkup(buttons)

def score_kb(proposal_id: str, criterion_key: str, step: int) -> InlineKeyboardMarkup:
    buttons = [[
        InlineKeyboardButton(str(i), callback_data=f"score|{proposal_id}|{criterion_key}|{step}|{i}")
        for i in range(1, 6)
    ]]
    return InlineKeyboardMarkup(buttons)

def cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отмена", callback_data="cancel")]])

# ─── /start ──────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid  = update.effective_user.id
    uname = update.effective_user.username or ""
    roles = get_user_roles(uid, uname)
    role_str = ", ".join(roles)
    await update.message.reply_text(
        f"👋 Привет! Ваши роли: *{role_str}*\n\nВыберите действие:",
        parse_mode="Markdown",
        reply_markup=main_menu_kb(uid, uname),
    )

# ─── /debug_sheet ────────────────────────────────────────────────────────────

async def cmd_debug_sheet(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    uname = update.effective_user.username or ""
    if not is_admin(uid, uname):
        await update.message.reply_text("⛔ Нет доступа.")
        return
    info = sheets().debug_info()
    await update.message.reply_text(f"```\n{info}\n```", parse_mode="Markdown")

# ─── /addrole & /removerole (admin CLI) ───────────────────────────────────────

async def cmd_addrole(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    uname = update.effective_user.username or ""
    if not is_admin(uid, uname):
        await update.message.reply_text("⛔ Нет доступа.")
        return
    # /addrole <role> <id_or_username>
    if not ctx.args or len(ctx.args) < 2:
        await update.message.reply_text("Использование: /addrole <admin|reviewer|expert> <id или username>")
        return
    role, target = ctx.args[0].lower(), ctx.args[1]
    if role not in ("admins", "reviewers", "experts", "admin", "reviewer", "expert"):
        await update.message.reply_text("Роль: admin, reviewer или expert")
        return
    role_key = role if role.endswith("s") else role + "s"
    try:
        target = int(target)
    except ValueError:
        pass
    roles = load_roles()
    if target not in roles[role_key]:
        roles[role_key].append(target)
        save_roles(roles)
    await update.message.reply_text(f"✅ {target} добавлен в {role_key}")

async def cmd_removerole(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    uname = update.effective_user.username or ""
    if not is_admin(uid, uname):
        await update.message.reply_text("⛔ Нет доступа.")
        return
    if not ctx.args or len(ctx.args) < 2:
        await update.message.reply_text("Использование: /removerole <role> <id или username>")
        return
    role, target = ctx.args[0].lower(), ctx.args[1]
    role_key = role if role.endswith("s") else role + "s"
    try:
        target = int(target)
    except ValueError:
        pass
    roles = load_roles()
    if target in roles.get(role_key, []):
        roles[role_key].remove(target)
        save_roles(roles)
    await update.message.reply_text(f"✅ {target} удалён из {role_key}")

# ─── NEW PROPOSAL conversation ────────────────────────────────────────────────

async def cb_new_proposal(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    ctx.user_data.clear()
    await query.edit_message_text(
        "📝 *Новое предложение*\n\nШаг 1/7 – Введите ваше *ФИО*:",
        parse_mode="Markdown",
        reply_markup=cancel_kb(),
    )
    return S_FULL_NAME

async def s_full_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["full_name"] = update.message.text.strip()
    await update.message.reply_text("Шаг 2/7 – *Должность*:", parse_mode="Markdown", reply_markup=cancel_kb())
    return S_POSITION

async def s_position(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["position"] = update.message.text.strip()
    await update.message.reply_text("Шаг 3/7 – *Название предложения*:", parse_mode="Markdown", reply_markup=cancel_kb())
    return S_TITLE

async def s_title(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["title"] = update.message.text.strip()
    await update.message.reply_text("Шаг 4/7 – *Риски*:", parse_mode="Markdown", reply_markup=cancel_kb())
    return S_RISKS

async def s_risks(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["risks"] = update.message.text.strip()
    await update.message.reply_text("Шаг 5/7 – *Ожидаемые результаты*:", parse_mode="Markdown", reply_markup=cancel_kb())
    return S_RESULTS

async def s_results(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["results"] = update.message.text.strip()
    await update.message.reply_text("Шаг 6/7 – *Сроки реализации*:", parse_mode="Markdown", reply_markup=cancel_kb())
    return S_DEADLINES

async def s_deadlines(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["deadlines"] = update.message.text.strip()
    await update.message.reply_text(
        "Шаг 7/7 – *Расходы* (или напишите «нет»):",
        parse_mode="Markdown",
        reply_markup=cancel_kb(),
    )
    return S_EXPENSES

async def s_expenses(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["expenses"] = update.message.text.strip()
    await update.message.reply_text(
        "📎 Загрузите файлы (документы, изображения) — по одному.\n"
        "Когда закончите, нажмите /done или напишите «готово».\n"
        "Файлы не обязательны.",
        reply_markup=cancel_kb(),
    )
    return S_FILES

async def s_files(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Receive files one by one. /done or 'готово' finalises."""
    text = (update.message.text or "").strip().lower()
    if text in ("готово", "/done", "done"):
        return await _finalize_proposal(update, ctx)

    uid = update.effective_user.id
    file_obj = (
        update.message.document
        or (update.message.photo[-1] if update.message.photo else None)
    )
    if file_obj is None:
        await update.message.reply_text(
            "Отправьте файл или напишите «готово» для завершения."
        )
        return S_FILES

    tg_file = await file_obj.get_file()
    data = await tg_file.download_as_bytearray()

    # Determine filename
    if update.message.document:
        filename = update.message.document.file_name or f"doc_{file_obj.file_unique_id}"
    else:
        filename = f"photo_{file_obj.file_unique_id}.jpg"

    # Temporary proposal ID (will be confirmed after sheet write)
    tmp_id = ctx.user_data.get("tmp_id", f"tmp_{uid}")
    ctx.user_data["tmp_id"] = tmp_id

    save_file(tmp_id, filename, bytes(data))
    ctx.user_data.setdefault("files", []).append(filename)
    await update.message.reply_text(f"✅ Файл «{filename}» сохранён. Отправьте ещё или напишите «готово».")
    return S_FILES

async def _finalize_proposal(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid   = update.effective_user.id
    uname = update.effective_user.username or ""
    data  = ctx.user_data

    proposal = {
        "user_id":   uid,
        "username":  uname,
        "full_name": data.get("full_name", ""),
        "position":  data.get("position", ""),
        "title":     data.get("title", ""),
        "risks":     data.get("risks", ""),
        "results":   data.get("results", ""),
        "deadlines": data.get("deadlines", ""),
        "expenses":  data.get("expenses", ""),
    }

    proposal_id = sheets().add_proposal(proposal)

    # Rename temp files folder if it was created
    tmp_id = data.get("tmp_id")
    if tmp_id and tmp_id != proposal_id:
        import shutil
        from local_storage import proposal_dir, LOCAL_STORAGE
        src = os.path.join(LOCAL_STORAGE, tmp_id)
        dst = os.path.join(LOCAL_STORAGE, proposal_id)
        if os.path.isdir(src):
            shutil.move(src, dst)

    # Notify reviewers
    roles = load_roles()
    for entry in roles.get("reviewers", []):
        if isinstance(entry, int):
            try:
                await ctx.bot.send_message(
                    entry,
                    f"🔔 Новая заявка #{proposal_id}\n"
                    f"*{proposal['title']}*\nАвтор: {proposal['full_name']}",
                    parse_mode="Markdown",
                )
            except Exception as e:
                logger.warning(f"Cannot notify reviewer {entry}: {e}")

    ctx.user_data.clear()
    await update.message.reply_text(
        f"✅ Заявка *#{proposal_id}* отправлена на предварительную проверку!\n\n"
        f"Мы уведомим вас об изменении статуса.",
        parse_mode="Markdown",
        reply_markup=main_menu_kb(uid, uname),
    )
    return ConversationHandler.END

async def cancel_proposal(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query:
        await query.answer()
        await query.edit_message_text("❌ Отменено.")
    else:
        await update.message.reply_text("❌ Отменено.")
    ctx.user_data.clear()
    return ConversationHandler.END

# ─── REVIEWER list & actions ─────────────────────────────────────────────────

async def cb_review_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = update.effective_user.id
    uname = update.effective_user.username or ""
    if not is_reviewer(uid, uname) and not is_admin(uid, uname):
        await query.edit_message_text("⛔ Нет доступа.")
        return

    proposals = sheets().get_proposals_by_status(STATUS_NEW)
    if not proposals:
        await query.edit_message_text("📭 Нет новых заявок.", reply_markup=back_kb())
        return

    buttons = []
    for p in proposals:
        label = f"#{p['ID']} – {p['Название предложения'][:30]}"
        buttons.append([InlineKeyboardButton(label, callback_data=f"rv_view|{p['ID']}")])
    buttons.append([InlineKeyboardButton("🔙 Назад", callback_data="back_main")])
    await query.edit_message_text("🔍 Заявки на проверку:", reply_markup=InlineKeyboardMarkup(buttons))

async def cb_rv_view(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, proposal_id = query.data.split("|", 1)
    p = sheets().get_proposal(proposal_id)
    if not p:
        await query.edit_message_text("Заявка не найдена.")
        return

    text = (
        f"📄 *Заявка #{p['ID']}*\n"
        f"*ФИО:* {p['ФИО']}\n"
        f"*Должность:* {p['Должность']}\n"
        f"*Название:* {p['Название предложения']}\n"
        f"*Риски:* {p['Риски']}\n"
        f"*Результаты:* {p['Результаты']}\n"
        f"*Сроки:* {p['Сроки']}\n"
        f"*Расходы:* {p['Расходы']}\n"
        f"*Статус:* {p['Статус']}"
    )
    buttons = [
        [InlineKeyboardButton("✅ Принять → Экспертиза", callback_data=f"rv_accept|{proposal_id}")],
        [InlineKeyboardButton("❌ Отклонить",            callback_data=f"rv_reject|{proposal_id}")],
        [InlineKeyboardButton("🔙 Назад",               callback_data="review_list")],
    ]
    await query.edit_message_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(buttons))

async def cb_rv_accept(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, proposal_id = query.data.split("|", 1)
    sheets().update_proposal_status(proposal_id, STATUS_EXPERTISE)

    # Notify experts
    roles = load_roles()
    p = sheets().get_proposal(proposal_id)
    for entry in roles.get("experts", []):
        if isinstance(entry, int):
            try:
                await ctx.bot.send_message(
                    entry,
                    f"🎓 Заявка #{proposal_id} готова к экспертизе.\n"
                    f"*{p['Название предложения']}*",
                    parse_mode="Markdown",
                )
            except Exception as e:
                logger.warning(f"Cannot notify expert {entry}: {e}")

    await query.edit_message_text(f"✅ Заявка #{proposal_id} направлена на экспертизу.", reply_markup=back_kb())

async def cb_rv_reject(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, proposal_id = query.data.split("|", 1)
    sheets().update_proposal_status(proposal_id, STATUS_REJECTED, "Отклонено ревьюером")
    await query.edit_message_text(f"❌ Заявка #{proposal_id} отклонена.", reply_markup=back_kb())

# ─── EXPERT list & scoring ────────────────────────────────────────────────────

async def cb_expert_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = update.effective_user.id
    uname = update.effective_user.username or ""
    if not is_expert(uid, uname) and not is_admin(uid, uname):
        await query.edit_message_text("⛔ Нет доступа.")
        return

    proposals = sheets().get_proposals_by_status(STATUS_EXPERTISE)
    if not proposals:
        await query.edit_message_text("📭 Нет заявок на экспертизе.", reply_markup=back_kb())
        return

    buttons = []
    for p in proposals:
        already = sheets().has_expert_scored(p["ID"], uid)
        mark = " ✓" if already else ""
        label = f"#{p['ID']} – {p['Название предложения'][:28]}{mark}"
        buttons.append([InlineKeyboardButton(label, callback_data=f"exp_view|{p['ID']}")])
    buttons.append([InlineKeyboardButton("🔙 Назад", callback_data="back_main")])
    await query.edit_message_text("🎓 Заявки на экспертизе:", reply_markup=InlineKeyboardMarkup(buttons))

async def cb_exp_view(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, proposal_id = query.data.split("|", 1)
    uid = update.effective_user.id
    p = sheets().get_proposal(proposal_id)
    if not p:
        await query.edit_message_text("Заявка не найдена.")
        return

    text = (
        f"🎓 *Заявка #{p['ID']}*\n"
        f"*Название:* {p['Название предложения']}\n"
        f"*ФИО:* {p['ФИО']}\n"
        f"*Риски:* {p['Риски']}\n"
        f"*Результаты:* {p['Результаты']}\n"
        f"*Сроки:* {p['Сроки']}"
    )
    if sheets().has_expert_scored(proposal_id, uid):
        await query.edit_message_text(
            text + "\n\n✅ *Вы уже оценили эту заявку.*",
            parse_mode="Markdown",
            reply_markup=back_kb("expert_list"),
        )
        return

    buttons = [
        [InlineKeyboardButton("⭐ Оценить", callback_data=f"exp_start|{proposal_id}")],
        [InlineKeyboardButton("🔙 Назад",   callback_data="expert_list")],
    ]
    await query.edit_message_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(buttons))

async def cb_exp_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, proposal_id = query.data.split("|", 1)
    uid = update.effective_user.id

    if sheets().has_expert_scored(proposal_id, uid):
        await query.edit_message_text("✅ Вы уже оценили эту заявку.", reply_markup=back_kb("expert_list"))
        return

    ctx.user_data["scoring_proposal"] = proposal_id
    ctx.user_data["scoring_step"] = 0
    ctx.user_data["scores"] = {}
    await _send_criterion(query, ctx, proposal_id, 0)

async def _send_criterion(query_or_update, ctx, proposal_id: str, step: int):
    key, label = CRITERIA[step]
    text = f"🎓 Критерий {step+1}/{len(CRITERIA)}: *{label}*\nОцените от 1 до 5:"
    kb = score_kb(proposal_id, key, step)
    if hasattr(query_or_update, "edit_message_text"):
        await query_or_update.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
    else:
        await query_or_update.message.reply_text(text, parse_mode="Markdown", reply_markup=kb)

async def cb_score(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    # score|<proposal_id>|<criterion_key>|<step>|<value>
    parts = query.data.split("|")
    proposal_id, key, step, value = parts[1], parts[2], int(parts[3]), int(parts[4])

    ctx.user_data.setdefault("scores", {})[key] = value
    next_step = step + 1

    if next_step < len(CRITERIA):
        ctx.user_data["scoring_step"] = next_step
        await _send_criterion(query, ctx, proposal_id, next_step)
    else:
        # All criteria scored – save
        uid   = update.effective_user.id
        uname = update.effective_user.username or ""
        scores = ctx.user_data.get("scores", {})
        avg = sheets().add_score(proposal_id, uid, uname, scores)

        scores_list = "\n".join(
            f"  {label}: {scores.get(k, '?')}" for k, label in CRITERIA
        )
        await query.edit_message_text(
            f"✅ Оценка сохранена!\n\n{scores_list}\n\n*Средний балл: {avg}*",
            parse_mode="Markdown",
            reply_markup=back_kb("expert_list"),
        )

        # Check if all experts have scored
        await _check_commission(ctx, proposal_id)

async def _check_commission(ctx: ContextTypes.DEFAULT_TYPE, proposal_id: str):
    roles = load_roles()
    all_experts = roles.get("experts", [])
    total_experts = len(all_experts)
    if total_experts == 0:
        return

    scored = sheets().get_scores_for_proposal(proposal_id)
    if len(scored) < total_experts:
        return  # Not all experts done yet

    # Calculate average across all expert averages
    avgs = []
    for s in scored:
        try:
            avgs.append(float(s.get("Средний балл", 0)))
        except (ValueError, TypeError):
            pass
    if not avgs:
        return

    grand_avg = round(sum(avgs) / len(avgs), 2)
    decision = STATUS_APPROVED if grand_avg >= SCORE_THRESHOLD else STATUS_REJECTED

    sheets().update_proposal_status(proposal_id, decision)
    p = sheets().get_proposal(proposal_id)
    sheets().add_summary(
        proposal_id,
        p.get("Название предложения", ""),
        p.get("ФИО", ""),
        total_experts,
        grand_avg,
        decision,
    )

    decision_emoji = "✅" if decision == STATUS_APPROVED else "❌"
    msg = (
        f"{decision_emoji} *Итог по заявке #{proposal_id}*\n"
        f"Средний балл: *{grand_avg}* (порог {SCORE_THRESHOLD})\n"
        f"Решение: *{decision}*"
    )

    # Notify admins
    for entry in roles.get("admins", []):
        if isinstance(entry, int):
            try:
                await ctx.bot.send_message(entry, msg, parse_mode="Markdown")
            except Exception:
                pass

    logger.info(f"Commission result for {proposal_id}: {decision} ({grand_avg})")

# ─── Admin roles panel ────────────────────────────────────────────────────────

async def cb_admin_roles(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = update.effective_user.id
    uname = update.effective_user.username or ""
    if not is_admin(uid, uname):
        await query.edit_message_text("⛔ Нет доступа.")
        return
    roles = load_roles()
    text = (
        "⚙️ *Управление ролями*\n\n"
        f"Admins: {roles['admins']}\n"
        f"Reviewers: {roles['reviewers']}\n"
        f"Experts: {roles['experts']}\n\n"
        "Используйте команды:\n"
        "/addrole <role> <id>\n"
        "/removerole <role> <id>"
    )
    await query.edit_message_text(text, parse_mode="Markdown", reply_markup=back_kb())

# ─── Shared helpers ───────────────────────────────────────────────────────────

def back_kb(target="back_main") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Назад", callback_data=target)]])

async def cb_back_main(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = update.effective_user.id
    uname = update.effective_user.username or ""
    await query.edit_message_text(
        "Главное меню:", reply_markup=main_menu_kb(uid, uname)
    )

# ─── Entrypoint ──────────────────────────────────────────────────────────────

def main():
    ensure_storage()
    sheets().setup_sheets()

    app = Application.builder().token(BOT_TOKEN).build()

    # Proposal submission conversation
    conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_new_proposal, pattern="^new_proposal$")],
        states={
            S_FULL_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, s_full_name)],
            S_POSITION:  [MessageHandler(filters.TEXT & ~filters.COMMAND, s_position)],
            S_TITLE:     [MessageHandler(filters.TEXT & ~filters.COMMAND, s_title)],
            S_RISKS:     [MessageHandler(filters.TEXT & ~filters.COMMAND, s_risks)],
            S_RESULTS:   [MessageHandler(filters.TEXT & ~filters.COMMAND, s_results)],
            S_DEADLINES: [MessageHandler(filters.TEXT & ~filters.COMMAND, s_deadlines)],
            S_EXPENSES:  [MessageHandler(filters.TEXT & ~filters.COMMAND, s_expenses)],
            S_FILES: [
                MessageHandler(filters.Document.ALL | filters.PHOTO, s_files),
                MessageHandler(filters.TEXT & ~filters.COMMAND, s_files),
                CommandHandler("done", s_files),
            ],
        },
        fallbacks=[
            CallbackQueryHandler(cancel_proposal, pattern="^cancel$"),
            CommandHandler("cancel", cancel_proposal),
        ],
        per_message=False,
    )
    app.add_handler(conv)

    # Commands
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("debug_sheet", cmd_debug_sheet))
    app.add_handler(CommandHandler("addrole", cmd_addrole))
    app.add_handler(CommandHandler("removerole", cmd_removerole))

    # Callback buttons
    app.add_handler(CallbackQueryHandler(cb_review_list,  pattern="^review_list$"))
    app.add_handler(CallbackQueryHandler(cb_rv_view,      pattern=r"^rv_view\|"))
    app.add_handler(CallbackQueryHandler(cb_rv_accept,    pattern=r"^rv_accept\|"))
    app.add_handler(CallbackQueryHandler(cb_rv_reject,    pattern=r"^rv_reject\|"))
    app.add_handler(CallbackQueryHandler(cb_expert_list,  pattern="^expert_list$"))
    app.add_handler(CallbackQueryHandler(cb_exp_view,     pattern=r"^exp_view\|"))
    app.add_handler(CallbackQueryHandler(cb_exp_start,    pattern=r"^exp_start\|"))
    app.add_handler(CallbackQueryHandler(cb_score,        pattern=r"^score\|"))
    app.add_handler(CallbackQueryHandler(cb_admin_roles,  pattern="^admin_roles$"))
    app.add_handler(CallbackQueryHandler(cb_back_main,    pattern="^back_main$"))

    logger.info("Starting bot")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()