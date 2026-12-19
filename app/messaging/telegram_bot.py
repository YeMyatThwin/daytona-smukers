"""Telegram Bot API integration (F2 & F5): enrolment, check-in buttons, caregiver notices, voice ASR, volunteer tasks."""
from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from sqlmodel import Session, select

from app.ai.asr import transcribe_and_classify_voice_reply
from app.config import get_settings
from app.db import get_session
from app.messaging.templates import (
    format_volunteer_accepted_message,
    format_volunteer_offer_message,
    get_safety_footer,
)
from app.models import Alert, Block, Caregiver, Resident, Task, Volunteer
from app.router.escalation import (
    EscalationTickResult,
    accept_task,
    close_task,
    mark_task_arrived,
    record_resident_reply,
)

# Rate guard matching Telegram's ~30 msg/s bulk sending ceiling
MAX_BULK_RATE_PER_SEC = 25.0


def build_checkin_keyboard(alert_id: int, language: str = "en"):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    labels = {
        "en": ("I'm OK", "I need help"),
        "zh": ("我没事", "我需要帮助"),
        "ms": ("Saya OK", "Saya perlukan bantuan"),
        "ta": ("நான் நலமாக உள்ளேன்", "எனக்கு உதவி தேவை"),
    }
    ok_label, help_label = labels.get(language, labels["en"])
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(ok_label, callback_data=f"alert:{alert_id}:ok"),
                InlineKeyboardButton(help_label, callback_data=f"alert:{alert_id}:help"),
            ]
        ]
    )


def build_volunteer_offer_keyboard(task_id: int):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Accept task", callback_data=f"task:{task_id}:accept")]]
    )


def build_volunteer_progress_keyboard(task_id: int):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Arrived", callback_data=f"task:{task_id}:arrive")],
            [
                InlineKeyboardButton("Outcome: OK", callback_data=f"task:{task_id}:close:ok"),
                InlineKeyboardButton("Brought to cool place", callback_data=f"task:{task_id}:close:brought_to_cool_place"),
            ],
            [InlineKeyboardButton("Called 995", callback_data=f"task:{task_id}:close:called_995")],
        ]
    )


async def send_telegram_alert(
    chat_id: str,
    alert_id: int,
    text: str,
    language: str = "en",
    voice_note_path: Path | None = None,
    with_buttons: bool = True,
) -> bool:
    """Send a Telegram alert + optional check-in buttons & voice note. Returns False on failure."""
    settings = get_settings()
    if not settings.is_telegram_configured() or not chat_id:
        return False
    from telegram import Bot

    bot = Bot(token=settings.telegram_bot_token)
    try:
        kwargs = {"chat_id": chat_id, "text": text}
        if with_buttons:
            kwargs["reply_markup"] = build_checkin_keyboard(alert_id, language=language)
        await bot.send_message(**kwargs)
        if voice_note_path and voice_note_path.exists():
            with voice_note_path.open("rb") as audio_fh:
                await bot.send_voice(chat_id=chat_id, voice=audio_fh)
        await asyncio.sleep(1.0 / MAX_BULK_RATE_PER_SEC)
        return True
    except Exception:
        return False


async def send_telegram_notice(chat_id: str, text: str) -> bool:
    """Send a plain Telegram text notice (caregiver copy, escalation notice, duty officer alert)."""
    settings = get_settings()
    if not settings.is_telegram_configured() or not chat_id:
        return False
    from telegram import Bot

    bot = Bot(token=settings.telegram_bot_token)
    try:
        await bot.send_message(chat_id=chat_id, text=text)
        await asyncio.sleep(1.0 / MAX_BULK_RATE_PER_SEC)
        return True
    except Exception:
        return False


async def send_caregiver_alert(
    session: Session,
    resident: Resident,
    alert: Alert,
    reason: str,
) -> bool:
    """Notify a resident's linked caregiver on Telegram when configured."""
    if not resident.caregiver_id:
        return False
    caregiver = session.get(Caregiver, resident.caregiver_id)
    if not caregiver or not caregiver.telegram_chat_id:
        return False
    block = session.get(Block, alert.block_id)
    block_name = block.name if block else alert.block_id
    footer = get_safety_footer(caregiver.language)
    text = (
        f"Caregiver Update ({reason})\n"
        f"Resident: {resident.display_name} ({block_name})\n"
        f"Forecast WBGT: {alert.forecast_wbgt_c:.1f}°C ({alert.band} heat risk).\n"
        f"Nearest cool place: {alert.route_text}\n\n"
        f"{footer}"
    )
    return await send_telegram_notice(caregiver.telegram_chat_id, text)


async def send_volunteer_offers(session: Session, task: Task, reason: str) -> int:
    settings = get_settings()
    if not settings.is_telegram_configured() or not task.offered_volunteer_ids:
        return 0
    from telegram import Bot

    bot = Bot(token=settings.telegram_bot_token)
    block = session.get(Block, task.block_id)
    block_name = block.name if block else task.block_id
    sent = 0
    for vol_id in task.offered_volunteer_ids.split(","):
        vol = session.get(Volunteer, vol_id)
        if vol and vol.telegram_chat_id:
            try:
                await bot.send_message(
                    chat_id=vol.telegram_chat_id,
                    text=format_volunteer_offer_message(block_name, reason, task.id),
                    reply_markup=build_volunteer_offer_keyboard(task.id),
                )
                sent += 1
            except Exception:
                continue
    return sent


async def dispatch_escalation_notifications(
    session: Session,
    tick_result: EscalationTickResult,
) -> dict[str, int]:
    """Push outbound Telegram messages for reminders, caregiver notices, volunteer tasks, and duty officer alerts."""
    sent = {"reminders": 0, "caregiver_notices": 0, "volunteer_offers": 0, "duty_officer_notices": 0}
    settings = get_settings()
    if not settings.is_telegram_configured():
        return sent

    for alert_id in tick_result.delivery_failed_alert_ids:
        alert = session.get(Alert, alert_id)
        res = session.get(Resident, alert.resident_id) if alert else None
        if alert and res and await send_caregiver_alert(session, res, alert, reason="Telegram delivery failed / bot blocked"):
            sent["caregiver_notices"] += 1

    for alert_id in tick_result.reminded_alert_ids:
        alert = session.get(Alert, alert_id)
        res = session.get(Resident, alert.resident_id) if alert else None
        if not alert or not res:
            continue
        footer = get_safety_footer(alert.language)
        if res.telegram_chat_id:
            reminder_text = (
                f"Reminder for {res.display_name}: please tap a button below to confirm you are safe from the heat.\n\n"
                f"{footer}"
            )
            if await send_telegram_alert(res.telegram_chat_id, alert.id, reminder_text, language=alert.language):
                sent["reminders"] += 1
        if await send_caregiver_alert(session, res, alert, reason="No check-in reply after 30 minutes"):
            sent["caregiver_notices"] += 1

    for task_id in tick_result.dispatched_task_ids:
        task = session.get(Task, task_id)
        if not task:
            continue
        sent["volunteer_offers"] += await send_volunteer_offers(session, task, reason="no_reply_45m")
        alert = session.get(Alert, task.alert_id)
        res = session.get(Resident, task.resident_id)
        if alert and res and await send_caregiver_alert(session, res, alert, reason="Escalated to nearby volunteers (45m)"):
            sent["caregiver_notices"] += 1

    for task_id in tick_result.duty_officer_task_ids:
        task = session.get(Task, task_id)
        if not task:
            continue
        block = session.get(Block, task.block_id)
        res = session.get(Resident, task.resident_id)
        if settings.telegram_duty_officer_chat_id:
            text = (
                f"CC Duty Officer Escalation — Task #{task.id}\n"
                f"No volunteer accepted within 15 minutes.\n"
                f"Block: {block.name if block else task.block_id}\n"
                f"Resident: {res.display_name if res else task.resident_id} ({res.unit_number if res else 'check CC records'})\n"
                "Please phone or visit the resident.\n\n"
                "If this is an emergency, call 995."
            )
            if await send_telegram_notice(settings.telegram_duty_officer_chat_id, text):
                sent["duty_officer_notices"] += 1
        alert = session.get(Alert, task.alert_id)
        if alert and res and await send_caregiver_alert(session, res, alert, reason="CC duty officer alerted (15m unaccepted)"):
            sent["caregiver_notices"] += 1

    return sent


def _handle_start_enrolment(session: Session, chat_id: str, code: str) -> str:
    """Bind a Telegram chat_id to a Resident, Caregiver, or Volunteer via enrolment deep-link code."""
    code = code.strip()
    if not code:
        return (
            "Welcome to Heatwave Alert Router (Marine Parade pilot).\n"
            "Please ask Marine Parade CC staff for your personal enrolment link (/start YOUR_CODE).\n\n"
            "If this is an emergency, call 995."
        )

    resident = session.exec(select(Resident).where(Resident.enrolment_code == code)).first()
    if resident:
        resident.telegram_chat_id = chat_id
        resident.opted_out = False
        session.add(resident)
        session.commit()
        return (
            f"Thank you, {resident.display_name}! You are now enrolled in Marine Parade heat alerts.\n"
            "Send /stop anytime to opt out.\n\n"
            "If this is an emergency, call 995."
        )

    caregiver = session.exec(select(Caregiver).where(Caregiver.enrolment_code == code)).first()
    if caregiver:
        caregiver.telegram_chat_id = chat_id
        session.add(caregiver)
        session.commit()
        return (
            f"Thank you, {caregiver.display_name}! You are linked as a caregiver.\n\n"
            "If this is an emergency, call 995."
        )

    volunteer = session.exec(select(Volunteer).where(Volunteer.enrolment_code == code)).first()
    if volunteer:
        if not volunteer.vetted:
            return "Your volunteer profile is awaiting CC vetting before activation.\n\nIf this is an emergency, call 995."
        volunteer.telegram_chat_id = chat_id
        session.add(volunteer)
        session.commit()
        return (
            f"Welcome, {volunteer.display_name}! You are active as a vetted Marine Parade volunteer.\n\n"
            "If this is an emergency, call 995."
        )

    return "Enrolment code not found. Please check with Marine Parade CC staff.\n\nIf this is an emergency, call 995."


def process_voice_reply_for_chat(
    session: Session,
    chat_id: str,
    audio_path: Path,
    now: datetime | None = None,
) -> dict:
    """Transcribe a resident's voice reply via Qwen ASR and record ok/help on their latest open alert."""
    current = now or datetime.now(timezone.utc)
    resident = session.exec(select(Resident).where(Resident.telegram_chat_id == chat_id)).first()
    if not resident:
        return {"handled": False, "reason": "resident_not_found"}

    alert = session.exec(
        select(Alert)
        .where(Alert.resident_id == resident.resident_id, Alert.status.in_(["sent", "reminded"]))
        .order_by(Alert.sent_at.desc())
    ).first()
    if not alert:
        return {"handled": False, "reason": "no_open_alert"}

    asr_res = transcribe_and_classify_voice_reply(session, audio_path)
    reply_res = record_resident_reply(session, alert, asr_res["intent"], now=current)
    return {
        "handled": True,
        "transcript": asr_res["transcript"],
        "intent": asr_res["intent"],
        "alert_id": alert.id,
        "status": reply_res["status"],
        "task_id": reply_res["task_id"],
    }


def build_telegram_application():
    """Create configured python-telegram-bot Application (polling or webhook)."""
    from telegram import Update
    from telegram.ext import (
        Application,
        CallbackQueryHandler,
        CommandHandler,
        ContextTypes,
        MessageHandler,
        filters,
    )

    settings = get_settings()
    if not settings.is_telegram_configured():
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured in .env")

    app = Application.builder().token(settings.telegram_bot_token).build()

    async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = str(update.effective_chat.id)
        code = context.args[0] if context.args else ""
        with get_session() as s:
            reply_text = _handle_start_enrolment(s, chat_id, code)
        await update.message.reply_text(reply_text)

    async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = str(update.effective_chat.id)
        with get_session() as s:
            res = s.exec(select(Resident).where(Resident.telegram_chat_id == chat_id)).first()
            if res:
                res.opted_out = True
                s.add(res)
                s.commit()
                msg = "You have been opted out of heat alerts. Contact CC staff anytime to re-enrol.\n\nIf this is an emergency, call 995."
            else:
                msg = "No active resident enrolment found for this chat.\n\nIf this is an emergency, call 995."
        await update.message.reply_text(msg)

    async def on_voice_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = str(update.effective_chat.id)
        voice = update.message.voice if update.message else None
        if not voice:
            return
        tg_file = await context.bot.get_file(voice.file_id)
        with tempfile.TemporaryDirectory() as tmp_dir:
            audio_path = Path(tmp_dir) / "reply.ogg"
            await tg_file.download_to_drive(str(audio_path))
            with get_session() as s:
                res = process_voice_reply_for_chat(s, chat_id, audio_path)
                if res.get("handled") and res.get("task_id"):
                    task = s.get(Task, res["task_id"])
                    if task:
                        await send_volunteer_offers(s, task, reason="resident_voice_help")
        if not res.get("handled"):
            await update.message.reply_text("Thank you for your voice message. If you need help right away, call 995.")
        elif res["intent"] == "ok":
            await update.message.reply_text("Thank you! We heard you are OK. Stay cool and hydrated.\n\nIf this is an emergency, call 995.")
        else:
            await update.message.reply_text("We heard you may need help and have alerted nearby CC volunteers and your caregiver.\n\nIf this is an emergency, call 995.")

    async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        await query.answer()
        data = (query.data or "").split(":")
        now = datetime.now(timezone.utc)
        chat_id = str(update.effective_chat.id)

        with get_session() as s:
            if len(data) == 3 and data[0] == "alert":
                alert_id = int(data[1])
                action = data[2]
                alert = s.get(Alert, alert_id)
                if not alert:
                    await query.edit_message_text("Alert not found.\n\nIf this is an emergency, call 995.")
                    return
                result = record_resident_reply(s, alert, action, now=now)
                if action == "ok":
                    await query.edit_message_text("Thank you for checking in! Stay cool and hydrated.\n\nIf this is an emergency, call 995.")
                else:
                    task = s.get(Task, result["task_id"]) if result["task_id"] else None
                    if task:
                        await send_volunteer_offers(s, task, reason="resident_tapped_help")
                    resident = s.get(Resident, alert.resident_id)
                    if resident:
                        await send_caregiver_alert(s, resident, alert, reason="Resident tapped I need help")
                    await query.edit_message_text(
                        "We have notified your caregiver and nearby CC volunteers.\n\nIf this is an emergency, call 995."
                    )
                return

            if len(data) >= 3 and data[0] == "task":
                task_id = int(data[1])
                action = data[2]
                task = s.get(Task, task_id)
                vol = s.exec(select(Volunteer).where(Volunteer.telegram_chat_id == chat_id)).first()
                if not task or not vol:
                    await query.edit_message_text("Task or volunteer profile unavailable.\n\nIf this is an emergency, call 995.")
                    return
                if action == "accept":
                    res = accept_task(s, task, vol.volunteer_id, now=now)
                    if res["accepted"]:
                        blk = s.get(Block, task.block_id)
                        await query.edit_message_text(
                            format_volunteer_accepted_message(
                                task_id=task.id,
                                resident_display_name=res["resident_display_name"],
                                block_name=blk.name if blk else task.block_id,
                                unit_number=res["unit_number"] or "",
                            ),
                            reply_markup=build_volunteer_progress_keyboard(task.id),
                        )
                    else:
                        await query.edit_message_text("Another volunteer has already accepted this task. Thank you!")
                elif action == "arrive":
                    mark_task_arrived(s, task, vol.volunteer_id, now=now)
                    await query.edit_message_text(
                        f"Arrival recorded for Task #{task.id}. Tap outcome below when finished.\n\nIf this is an emergency, call 995.",
                        reply_markup=build_volunteer_progress_keyboard(task.id),
                    )
                elif action == "close" and len(data) == 4:
                    outcome = data[3]
                    close_task(s, task, outcome=outcome, actor=vol.volunteer_id, now=now)
                    await query.edit_message_text(
                        f"Task #{task.id} closed (outcome: {outcome}). Thank you for helping!\n\nIf this is an emergency, call 995."
                    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.VOICE, on_voice_reply))
    return app


if __name__ == "__main__":
    from app.db import init_db
    from app.seed import seed_database

    init_db()
    with get_session() as s:
        seed_database(s)
    print("Starting Heatwave Alert Router Telegram bot (long polling)...")
    build_telegram_application().run_polling()

