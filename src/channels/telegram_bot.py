import asyncio
import functools
import io
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Callable

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from src.config import Config, get_config
from src.engines import create_engine, create_engine_by_name
from src.engines.base import BaseAIEngine
from src.engines.cli_runner import CliRunnerEngine
from src import git_guard
from src.utils import path_guard, text_helpers


def auth_required(func: Callable):
    """
    Decorator that enforces strict user ID authorization.
    Silently ignores requests from unauthorized Telegram IDs.
    """
    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        if not update.effective_user:
            return
        user_id = update.effective_user.id
        config: Config = context.bot_data["config"]

        if not config.is_user_authorized(user_id):
            # Strict Zero-Trust: Silent drop to prevent discovery
            print(f"[SECURITY] Unauthorized access attempt blocked from Telegram ID: {user_id}")
            return

        return await func(update, context, *args, **kwargs)

    return wrapper


async def _keep_typing(context: ContextTypes.DEFAULT_TYPE, chat_id: int, stop_event: asyncio.Event):
    """Continuously renews the typing action every 4 seconds until task finishes."""
    while not stop_event.is_set():
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=4.0)
        except asyncio.TimeoutError:
            continue


async def _reply_safe(update: Update, text: str, as_code: bool = False, lang: str = ""):
    """
    Sends long text responses split across multiple Telegram messages.
    Falls back gracefully to plain text if Markdown parsing fails.
    """
    if as_code:
        # Wrap content in code block chunks
        chunks = text_helpers.split_message(text, max_length=3800)
        for chunk in chunks:
            formatted = text_helpers.format_code_block(chunk, language=lang)
            try:
                await update.effective_message.reply_text(formatted, parse_mode="Markdown")
            except BadRequest:
                # Fallback to plain text on Markdown parse error
                await update.effective_message.reply_text(chunk)
    else:
        chunks = text_helpers.split_message(text, max_length=3900)
        for chunk in chunks:
            try:
                await update.effective_message.reply_text(chunk)
            except Exception as e:
                print(f"[ERROR] Failed to send message: {e}")


def _build_engine_keyboard(current_engine: str) -> InlineKeyboardMarkup:
    """Builds interactive inline buttons for engine switching."""
    c_lower = (current_engine or "").lower()
    gemini_mark = "🟢 " if "gemini" in c_lower else ""
    nvidia_mark = "⚡ " if "nvidia" in c_lower else ""
    claude_mark = "🧠 " if "claude" in c_lower else ""

    keyboard = [
        [
            InlineKeyboardButton(f"{gemini_mark}Google Gemini", callback_data="engine:gemini-direct"),
            InlineKeyboardButton(f"{nvidia_mark}NVIDIA NIM", callback_data="engine:nvidia"),
        ],
        [
            InlineKeyboardButton(f"{claude_mark}Claude Code", callback_data="engine:claude"),
        ],
    ]
    return InlineKeyboardMarkup(keyboard)


@auth_required
async def cmd_engine(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """View or switch the active AI engine."""
    config: Config = context.bot_data["config"]
    current_name = context.bot_data.get("active_engine_name", config.ai_engine)

    if context.args:
        target = context.args[0].lower().strip()
        try:
            new_engine = create_engine_by_name(target, config)
            context.bot_data["engine"] = new_engine
            context.bot_data["active_engine_name"] = target
            await update.effective_message.reply_text(
                f"✅ *AI Motoru Değiştirildi!*\n\n"
                f"Yeni Aktif Motor: `{target}`\n"
                f"Tüm `/ai`, `/ask` ve `/do` komutları artık bu motoru kullanacak.",
                parse_mode="Markdown",
            )
        except Exception as e:
            await update.effective_message.reply_text(f"❌ Motor değiştirilemedi: {e}")
        return

    # If no argument, show interactive inline keyboard
    keyboard = _build_engine_keyboard(current_name)
    await update.effective_message.reply_text(
        f"🤖 *AI Motoru Seçimi*\n\n"
        f"Şu anki aktif motor: `{current_name}`\n\n"
        "Aşağıdaki butonlara dokunarak istediğin yapay zeka motoruna anında geçebilirsin:",
        reply_markup=keyboard,
        parse_mode="Markdown",
    )


async def cb_engine_select(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Callback query handler for inline engine buttons."""
    query = update.callback_query
    if not query:
        return
    await query.answer()

    config: Config = context.bot_data["config"]
    user_id = query.from_user.id
    if not config.is_user_authorized(user_id):
        return

    data = query.data or ""
    if not data.startswith("engine:"):
        return

    target_engine = data.split(":", 1)[1]
    try:
        new_engine = create_engine_by_name(target_engine, config)
        context.bot_data["engine"] = new_engine
        context.bot_data["active_engine_name"] = target_engine

        keyboard = _build_engine_keyboard(target_engine)
        await query.edit_message_text(
            f"✅ *AI Motoru Başarıyla Değiştirildi!*\n\n"
            f"🎯 Yeni Aktif Motor: `{target_engine}`\n"
            f"Tüm `/ai`, `/ask` ve `/do` komutları artık bu motoru kullanacak.\n\n"
            "İstediğin zaman motoru tekrar değiştirebilirsin:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
    except Exception as e:
        await query.edit_message_text(f"❌ Motor değiştirilemedi: {e}")


# =====================================================================
# COMMAND HANDLERS
# =====================================================================

@auth_required
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows system status and command reference."""
    config: Config = context.bot_data["config"]
    active_engine = context.bot_data.get("active_engine_name", config.ai_engine)
    msg = (
        "🌉 *RemoteDevBridge Online*\n\n"
        f"🤖 *Active Engine:* `{active_engine}` (Değiştirmek için: `/engine`)\n"
        f"🖥️ *IDE Command:* `{config.ide_command}`\n"
        f"📁 *Configured Projects:* {len(config.projects)}\n\n"
        "*Available Commands:*\n"
        "• `/engine [ad]` - AI motorunu butonla veya yazarak değiştir\n"
        "• `/ai <soru>` - Genel serbest AI danışmanı\n"
        "• `/projects` - List all configured projects\n"
        "• `/status <proj>` - Check git branch & clean status\n"
        "• `/diff <proj>` - View unstaged/staged code changes\n"
        "• `/push <proj> [msg]` - Stage, commit & push current branch\n"
        "• `/ask [proj] <q>` - Read-only code analysis or general Q\n"
        "• `/do <proj> <inst>` - Auto-branch & execute code edit\n"
        "• `/ls <proj> [sub]` - Browse project files securely\n"
        "• `/file <proj> <path>` - Read or download file content\n"
        "• `/open <proj> [path]` - Launch on desktop editor\n"
    )
    await update.effective_message.reply_text(msg, parse_mode="Markdown")


@auth_required
async def cmd_projects(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Lists all configured projects from projects.json."""
    config: Config = context.bot_data["config"]
    if not config.projects:
        await update.effective_message.reply_text(
            "⚠️ No projects found in `projects.json`.\n"
            "Please configure your project aliases and paths."
        )
        return

    lines = ["📁 *Configured Projects:*\n"]
    for alias, proj in config.projects.items():
        exists_mark = "✅" if proj.path.exists() else "❌ (Path not found)"
        desc = f" - _{proj.description}_" if proj.description else ""
        lines.append(f"• `{alias}`: {exists_mark}{desc}\n  Path: `{proj.path}`")

    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


def _build_project_keyboard(cmd: str, config: Config, include_general: bool = False) -> InlineKeyboardMarkup:
    """Builds inline project selection buttons for interactive command wizard."""
    buttons = []
    if include_general:
        buttons.append([InlineKeyboardButton("💡 Projesiz Genel Soru Sor", callback_data=f"wiz:{cmd}:__general__")])

    row = []
    for alias in config.projects.keys():
        row.append(InlineKeyboardButton(f"📁 {alias}", callback_data=f"wiz:{cmd}:{alias}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    buttons.append([InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")])
    return InlineKeyboardMarkup(buttons)


async def _prompt_project_selection(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    cmd: str,
    title: str,
    include_general: bool = False,
):
    """Prompts user to pick a project using inline buttons."""
    config: Config = context.bot_data["config"]
    if not config.projects and not include_general:
        await update.effective_message.reply_text(
            "⚠️ `projects.json` içinde tanımlı proje bulunamadı.",
            parse_mode="Markdown",
        )
        return

    keyboard = _build_project_keyboard(cmd, config, include_general=include_general)
    await update.effective_message.reply_text(
        f"{title}\n\n👇 Lütfen aşağıdan bir proje seçin:",
        reply_markup=keyboard,
        parse_mode="Markdown",
    )


async def _exec_status(update: Update, context: ContextTypes.DEFAULT_TYPE, alias: str):
    config: Config = context.bot_data["config"]
    proj = config.get_project(alias)
    if not proj:
        await update.effective_message.reply_text(f"❌ Unknown project alias: `{alias}`. Use `/projects`.", parse_mode="Markdown")
        return

    status_text = await git_guard.get_status_short(proj.path)
    branch = await git_guard.get_current_branch(proj.path)
    header = f"📊 *Git Status:* `{alias}` (Branch: `{branch}`)\n"
    await _reply_safe(update, f"{header}\n{status_text}", as_code=True)


async def _exec_diff(update: Update, context: ContextTypes.DEFAULT_TYPE, alias: str):
    config: Config = context.bot_data["config"]
    proj = config.get_project(alias)
    if not proj:
        await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
        return

    diff_text = await git_guard.get_diff(proj.path)
    await _reply_safe(update, diff_text, as_code=True, lang="diff")


async def _exec_push(update: Update, context: ContextTypes.DEFAULT_TYPE, alias: str, commit_msg: str | None = None):
    config: Config = context.bot_data["config"]
    proj = config.get_project(alias)
    if not proj:
        await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
        return

    lock = git_guard.lock_manager.get_lock(alias)
    if lock.locked():
        info = git_guard.lock_manager.get_active_info(alias)
        started_str = info[0].strftime("%H:%M:%S") if info else "earlier"
        await update.effective_message.reply_text(
            f"⚠️ Project `{alias}` is currently busy with another operation (Started: {started_str}). Please wait.",
            parse_mode="Markdown"
        )
        return

    async with lock:
        git_guard.lock_manager.mark_started(alias, "/push")
        stop_typing = asyncio.Event()
        typing_task = asyncio.create_task(_keep_typing(context, update.effective_chat.id, stop_typing))
        try:
            success, msg = await git_guard.stage_commit_and_push(
                proj.path,
                commit_message=commit_msg,
                author_name=config.git_author_name,
                author_email=config.git_author_email,
            )
            prefix = "🚀 *Git Push Success!*\n\n" if success else "❌ *Git Push Failed!*\n\n"
            await update.effective_message.reply_text(f"{prefix}{msg}", parse_mode="Markdown")
        finally:
            stop_typing.set()
            await typing_task
            git_guard.lock_manager.mark_finished(alias)


async def _exec_ai(update: Update, context: ContextTypes.DEFAULT_TYPE, question: str):
    engine: BaseAIEngine = context.bot_data["engine"]
    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(_keep_typing(context, update.effective_chat.id, stop_typing))
    try:
        await update.effective_message.reply_text("💡 Genel AI Danışmanı yanıtlıyor...")
        response = await engine.ask_general(question)
        await _reply_safe(update, response)
    finally:
        stop_typing.set()
        await typing_task


async def _exec_ask(update: Update, context: ContextTypes.DEFAULT_TYPE, alias: str, question: str):
    config: Config = context.bot_data["config"]
    engine: BaseAIEngine = context.bot_data["engine"]
    proj = config.get_project(alias)
    if not proj:
        await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
        return

    lock = git_guard.lock_manager.get_lock(alias)
    if lock.locked():
        info = git_guard.lock_manager.get_active_info(alias)
        started_str = info[0].strftime("%H:%M:%S") if info else "earlier"
        await update.effective_message.reply_text(
            f"⚠️ `{alias}` projesinde işlem sürüyor (Başlangıç: {started_str}). Lütfen bekleyin.",
            parse_mode="Markdown"
        )
        return

    async with lock:
        git_guard.lock_manager.mark_started(alias, "/ask")
        stop_typing = asyncio.Event()
        typing_task = asyncio.create_task(_keep_typing(context, update.effective_chat.id, stop_typing))
        try:
            await update.effective_message.reply_text(f"🔍 `{alias}` projesi analiz ediliyor...")
            response = await engine.ask(question, proj.path)
            await _reply_safe(update, response)
        finally:
            stop_typing.set()
            await typing_task
            git_guard.lock_manager.mark_finished(alias)


async def _exec_do(update: Update, context: ContextTypes.DEFAULT_TYPE, alias: str, instruction: str):
    config: Config = context.bot_data["config"]
    engine: BaseAIEngine = context.bot_data["engine"]
    active_engine = context.bot_data.get("active_engine_name", config.ai_engine)
    proj = config.get_project(alias)
    if not proj:
        await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
        return

    lock = git_guard.lock_manager.get_lock(alias)
    if lock.locked():
        info = git_guard.lock_manager.get_active_info(alias)
        started_str = info[0].strftime("%H:%M:%S") if info else "earlier"
        await update.effective_message.reply_text(
            f"⚠️ Project `{alias}` is busy (Started: {started_str}). Please wait.",
            parse_mode="Markdown"
        )
        return

    async with lock:
        git_guard.lock_manager.mark_started(alias, "/do")
        stop_typing = asyncio.Event()
        typing_task = asyncio.create_task(_keep_typing(context, update.effective_chat.id, stop_typing))

        try:
            is_clean, _ = await git_guard.check_clean_working_tree(proj.path)
            if not is_clean:
                await update.effective_message.reply_text(
                    f"⚠️ *Working tree is dirty in `{alias}`!*\n\n"
                    "Uncommitted local changes exist on your PC. To protect your work, execution was aborted.\n"
                    "Use `/status` or `/diff` to inspect.",
                    parse_mode="Markdown"
                )
                return

            branch_ok, branch_result = await git_guard.create_mobile_branch(proj.path)
            if not branch_ok:
                await update.effective_message.reply_text(f"❌ Git safety error:\n{branch_result}")
                return

            await update.effective_message.reply_text(
                f"🌿 Created branch `{branch_result}`.\n"
                f"⏳ Executing instruction with `{active_engine}`...",
                parse_mode="Markdown"
            )

            output = await engine.execute(instruction, proj.path)
            await _reply_safe(update, output)

            diff_summary = await git_guard.get_diff(proj.path, stat_only=True)
            summary_msg = (
                f"\n\n📊 *Changes Summary on `{branch_result}`:*\n"
                f"```text\n{diff_summary}\n```\n\n"
                f"💡 Next steps: Use `/diff {alias}` to view full code differences or `/push {alias} [message]` to push to GitHub!"
            )
            await _reply_safe(update, summary_msg)

        finally:
            stop_typing.set()
            await typing_task
            git_guard.lock_manager.mark_finished(alias)


async def _exec_resume(update: Update, context: ContextTypes.DEFAULT_TYPE, alias: str, message: str):
    """Continues the most recent Claude Code conversation in the project folder (--continue)."""
    config: Config = context.bot_data["config"]
    proj = config.get_project(alias)
    if not proj:
        await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
        return

    lock = git_guard.lock_manager.get_lock(alias)
    if lock.locked():
        info = git_guard.lock_manager.get_active_info(alias)
        started_str = info[0].strftime("%H:%M:%S") if info else "earlier"
        await update.effective_message.reply_text(
            f"⚠️ `{alias}` projesinde işlem sürüyor (Başlangıç: {started_str}). Lütfen bekleyin.",
            parse_mode="Markdown",
        )
        return

    async with lock:
        git_guard.lock_manager.mark_started(alias, "/resume")
        stop_typing = asyncio.Event()
        typing_task = asyncio.create_task(_keep_typing(context, update.effective_chat.id, stop_typing))
        try:
            await update.effective_message.reply_text(
                f"🔄 *`{alias}`* klasöründeki son Claude Code oturumuna devam ediliyor...",
                parse_mode="Markdown",
            )
            claude_runner = CliRunnerEngine(config, engine_override="claude")
            output = await claude_runner.continue_claude(message, proj.path)
            await _reply_safe(update, output)
        finally:
            stop_typing.set()
            await typing_task
            git_guard.lock_manager.mark_finished(alias)


async def _exec_ls(update: Update, context: ContextTypes.DEFAULT_TYPE, alias: str, sub_path: str = ""):
    config: Config = context.bot_data["config"]
    proj = config.get_project(alias)
    if not proj:
        await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
        return

    try:
        dirs, files, is_truncated = path_guard.list_directory_entries(proj.path, sub_path)
    except path_guard.SecurityPathError as e:
        await update.effective_message.reply_text(f"🛡️ Security Block: {str(e)}")
        return

    lines = [f"📂 *Directory:* `{alias}` / `{sub_path or '.'}`\n"]
    if dirs:
        lines.append("*Directories:*")
        for d in dirs:
            lines.append(f" 📁 `{d}`")
    if files:
        lines.append("\n*Files:*")
        for f in files:
            lines.append(f" 📄 `{f}`")

    if not dirs and not files:
        lines.append("_(Directory is empty)_")

    if is_truncated:
        lines.append("\n⚠️ _[Output truncated: too many items]_")

    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


async def _exec_file(update: Update, context: ContextTypes.DEFAULT_TYPE, alias: str, file_rel_path: str):
    config: Config = context.bot_data["config"]
    proj = config.get_project(alias)
    if not proj:
        await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
        return

    try:
        target_file = path_guard.resolve_safe_path(proj.path, file_rel_path)
    except path_guard.SecurityPathError as e:
        await update.effective_message.reply_text(f"🛡️ Security Block: {str(e)}")
        return

    if not target_file.is_file():
        await update.effective_message.reply_text(f"❌ Path is not a file or does not exist: `{file_rel_path}`", parse_mode="Markdown")
        return

    file_size = target_file.stat().st_size
    if file_size > path_guard.MAX_INLINE_FILE_SIZE:
        await update.effective_message.reply_text(f"📦 Sending large file ({file_size // 1024} KB) as document...")
        with open(target_file, "rb") as f:
            await update.effective_message.reply_document(document=f, filename=target_file.name)
        return

    try:
        content = target_file.read_text(encoding="utf-8")
        ext = target_file.suffix.lstrip(".")
        await _reply_safe(update, content, as_code=True, lang=ext)
    except UnicodeDecodeError:
        with open(target_file, "rb") as f:
            await update.effective_message.reply_document(document=f, filename=target_file.name)


async def _exec_open(update: Update, context: ContextTypes.DEFAULT_TYPE, alias: str, rel_path: str = ""):
    config: Config = context.bot_data["config"]
    proj = config.get_project(alias)
    if not proj:
        await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
        return

    try:
        target_path = path_guard.resolve_safe_path(proj.path, rel_path)
    except path_guard.SecurityPathError as e:
        await update.effective_message.reply_text(f"🛡️ Security Block: {str(e)}")
        return

    ide_cmd = config.ide_command
    try:
        subprocess.Popen([ide_cmd, str(target_path)], shell=(os.name == "nt"))
        await update.effective_message.reply_text(
            f"🖥️ *Desktop IDE Launched!*\n\n"
            f"Command: `{ide_cmd}`\n"
            f"Target: `{target_path}`",
            parse_mode="Markdown"
        )
    except Exception as e:
        await update.effective_message.reply_text(f"❌ Failed to launch IDE `{ide_cmd}`:\n{str(e)}")


@auth_required
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows git status of the project."""
    context.user_data.pop("pending", None)
    if not context.args:
        await _prompt_project_selection(update, context, "status", "📊 *Git Durumu (`/status`)*")
        return

    await _exec_status(update, context, context.args[0].lower())


@auth_required
async def cmd_diff(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows git diff of changes in the project."""
    context.user_data.pop("pending", None)
    if not context.args:
        await _prompt_project_selection(update, context, "diff", "🔍 *Kod Değişiklikleri (`/diff`)*")
        return

    await _exec_diff(update, context, context.args[0].lower())


@auth_required
async def cmd_push(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Stages all changes, creates a commit and pushes current branch to origin."""
    context.user_data.pop("pending", None)
    if not context.args:
        await _prompt_project_selection(update, context, "push", "🚀 *Git Commit & Push (`/push`)*")
        return

    alias = context.args[0].lower()
    commit_msg = " ".join(context.args[1:]).strip() if len(context.args) > 1 else None
    await _exec_push(update, context, alias, commit_msg)


@auth_required
async def cmd_ai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Answers general technical, coding, or architecture questions directly without any project context."""
    context.user_data.pop("pending", None)
    if not context.args:
        context.user_data["pending"] = {"cmd": "ai"}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")]])
        await update.effective_message.reply_text(
            "💡 *Genel AI Danışmanı*\n\n"
            "Sorunuzu şimdi normal bir mesaj olarak yazıp gönderin:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
        return

    question = " ".join(context.args).strip()
    await _exec_ai(update, context, question)


@auth_required
async def cmd_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Executes read-only code analysis if first argument matches a configured project.
    Otherwise, gracefully falls back to answering as a general AI advisory question.
    """
    context.user_data.pop("pending", None)
    if not context.args:
        await _prompt_project_selection(
            update,
            context,
            "ask",
            "🔍 *Kod Analizi / Soru Sor (`/ask`)*",
            include_general=True,
        )
        return

    config: Config = context.bot_data["config"]
    first_arg = context.args[0].lower()
    proj = config.get_project(first_arg)

    if proj:
        if len(context.args) < 2:
            context.user_data["pending"] = {"cmd": "ask", "project": first_arg}
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")]])
            await update.effective_message.reply_text(
                f"🔍 *`{first_arg}`* projesi seçildi.\n\n"
                "Bu proje hakkında ne sormak istiyorsunuz? Şimdi yazıp gönderin:",
                reply_markup=keyboard,
                parse_mode="Markdown",
            )
            return

        question = " ".join(context.args[1:]).strip()
        await _exec_ask(update, context, first_arg, question)
    else:
        full_question = " ".join(context.args).strip()
        await _exec_ai(update, context, full_question)


@auth_required
async def cmd_do(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Safely executes code modifications on a new mobile branch."""
    context.user_data.pop("pending", None)
    if not context.args:
        await _prompt_project_selection(update, context, "do", "🛠️ *AI Kod Düzenleme (`/do`)*")
        return

    alias = context.args[0].lower()
    if len(context.args) < 2:
        config: Config = context.bot_data["config"]
        if not config.get_project(alias):
            await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
            return
        context.user_data["pending"] = {"cmd": "do", "project": alias}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")]])
        await update.effective_message.reply_text(
            f"🛠️ *`{alias}`* projesi seçildi.\n\n"
            "Yapılmasını istediğiniz kod değişikliğini şimdi yazıp gönderin:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
        return

    instruction = " ".join(context.args[1:]).strip()
    await _exec_do(update, context, alias, instruction)


@auth_required
async def cmd_ls(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Safely lists files and folders inside project directory."""
    context.user_data.pop("pending", None)
    if not context.args:
        await _prompt_project_selection(update, context, "ls", "📂 *Dosya Gezgini (`/ls`)*")
        return

    alias = context.args[0].lower()
    sub_path = context.args[1] if len(context.args) > 1 else ""
    await _exec_ls(update, context, alias, sub_path)


@auth_required
async def cmd_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Safely reads or downloads a file from the project directory."""
    context.user_data.pop("pending", None)
    if not context.args:
        await _prompt_project_selection(update, context, "file", "📄 *Dosya Okuma / İndirme (`/file`)*")
        return

    alias = context.args[0].lower()
    if len(context.args) < 2:
        config: Config = context.bot_data["config"]
        if not config.get_project(alias):
            await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
            return
        context.user_data["pending"] = {"cmd": "file", "project": alias}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")]])
        await update.effective_message.reply_text(
            f"📄 *`{alias}`* projesi seçildi.\n\n"
            "Okumak/indirmek istediğiniz dosya yolunu yazın (örn: `main.py` veya `src/config.py`):",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
        return

    await _exec_file(update, context, alias, context.args[1])


@auth_required
async def cmd_open(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Launches the project or file in the desktop editor (e.g. VS Code, Antigravity)."""
    context.user_data.pop("pending", None)
    if not context.args:
        await _prompt_project_selection(update, context, "open", "🖥️ *Masaüstü IDE Başlatıcı (`/open`)*")
        return

    alias = context.args[0].lower()
    rel_path = context.args[1] if len(context.args) > 1 else ""
    await _exec_open(update, context, alias, rel_path)


@auth_required
async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Continues the most recent Claude Code session in a project directory (--continue)."""
    context.user_data.pop("pending", None)
    if not context.args:
        await _prompt_project_selection(
            update,
            context,
            "resume",
            "🔄 *Claude Code Oturumuna Devam Et (`/resume`)*",
        )
        return

    alias = context.args[0].lower()
    if len(context.args) < 2:
        config: Config = context.bot_data["config"]
        if not config.get_project(alias):
            await update.effective_message.reply_text(f"❌ Unknown project: `{alias}`", parse_mode="Markdown")
            return
        context.user_data["pending"] = {"cmd": "resume", "project": alias}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")]])
        await update.effective_message.reply_text(
            f"🔄 *`{alias}`* projesi seçildi.\n\n"
            "Yarım kalan Claude Code oturumuna yanıtınızı veya devam talimatınızı yazıp gönderin:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
        return

    message = " ".join(context.args[1:]).strip()
    await _exec_resume(update, context, alias, message)


@auth_required
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancels any pending interactive command."""
    pending = context.user_data.pop("pending", None)
    if pending:
        await update.effective_message.reply_text("❌ Bekleyen işlem iptal edildi.")
    else:
        await update.effective_message.reply_text("ℹ️ Şu anda bekleyen bir işlem yok.")


async def cb_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles inline button callbacks for the interactive command wizard."""
    query = update.callback_query
    if not query:
        return
    await query.answer()

    config: Config = context.bot_data["config"]
    if not config.is_user_authorized(query.from_user.id):
        return

    data = query.data or ""
    if data == "wiz:cancel":
        context.user_data.pop("pending", None)
        await query.edit_message_text("❌ İşlem iptal edildi.")
        return

    if data.startswith("wiz:push_default:"):
        alias = data.split(":", 2)[2]
        context.user_data.pop("pending", None)
        await query.edit_message_text(f"🚀 `{alias}` varsayılan commit mesajıyla push ediliyor...", parse_mode="Markdown")
        await _exec_push(update, context, alias, None)
        return

    parts = data.split(":", 2)
    if len(parts) != 3:
        return
    _, cmd, alias = parts

    if alias == "__general__" and cmd == "ask":
        context.user_data["pending"] = {"cmd": "ai"}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")]])
        await query.edit_message_text(
            "💡 *Genel AI Danışmanı*\n\n"
            "Sorunuzu şimdi normal bir mesaj olarak yazıp gönderin:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
        return

    # Single-step commands (execute immediately on project click)
    if cmd == "status":
        await query.edit_message_text(f"📊 `{alias}` durumu getiriliyor...", parse_mode="Markdown")
        await _exec_status(update, context, alias)
    elif cmd == "diff":
        await query.edit_message_text(f"🔍 `{alias}` değişiklikleri getiriliyor...", parse_mode="Markdown")
        await _exec_diff(update, context, alias)
    elif cmd == "ls":
        await query.edit_message_text(f"📂 `{alias}` dosyaları listeleniyor...", parse_mode="Markdown")
        await _exec_ls(update, context, alias, "")
    elif cmd == "open":
        await query.edit_message_text(f"🖥️ `{alias}` IDE'de açılıyor...", parse_mode="Markdown")
        await _exec_open(update, context, alias, "")

    # Two-step commands (ask for text input after project selection)
    elif cmd == "ask":
        context.user_data["pending"] = {"cmd": "ask", "project": alias}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")]])
        await query.edit_message_text(
            f"🔍 *`{alias}`* projesi seçildi.\n\n"
            "Bu proje hakkında ne sormak istiyorsunuz? Şimdi yazıp gönderin:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
    elif cmd == "do":
        context.user_data["pending"] = {"cmd": "do", "project": alias}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")]])
        await query.edit_message_text(
            f"🛠️ *`{alias}`* projesi seçildi.\n\n"
            "Yapılmasını istediğiniz kod değişikliğini şimdi yazıp gönderin:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
    elif cmd == "file":
        context.user_data["pending"] = {"cmd": "file", "project": alias}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")]])
        await query.edit_message_text(
            f"📄 *`{alias}`* projesi seçildi.\n\n"
            "Okumak/indirmek istediğiniz dosya yolunu yazın (örn: `main.py` veya `src/config.py`):",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
    elif cmd == "push":
        context.user_data["pending"] = {"cmd": "push", "project": alias}
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🚀 Varsayılan Mesajla Push Et", callback_data=f"wiz:push_default:{alias}")],
            [InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")],
        ])
        await query.edit_message_text(
            f"🚀 *`{alias}`* projesi seçildi.\n\n"
            "Özel bir commit mesajı yazıp gönderebilir veya aşağıdaki butona basarak varsayılan mesajla push edebilirsiniz:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
    elif cmd == "resume":
        context.user_data["pending"] = {"cmd": "resume", "project": alias}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("❌ İptal", callback_data="wiz:cancel")]])
        await query.edit_message_text(
            f"🔄 *`{alias}`* projesi seçildi.\n\n"
            "Yarım kalan Claude Code oturumuna yanıtınızı veya devam talimatınızı yazıp gönderin:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )


@auth_required
async def handle_pending_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Captures plain text replies when a command is waiting for user input."""
    pending = context.user_data.pop("pending", None)
    if not pending:
        return

    text = (update.effective_message.text or "").strip()
    if not text:
        return

    cmd = pending.get("cmd")
    alias = pending.get("project")

    if cmd == "ai":
        await _exec_ai(update, context, text)
    elif cmd == "ask" and alias:
        await _exec_ask(update, context, alias, text)
    elif cmd == "do" and alias:
        await _exec_do(update, context, alias, text)
    elif cmd == "file" and alias:
        await _exec_file(update, context, alias, text)
    elif cmd == "push" and alias:
        await _exec_push(update, context, alias, text)
    elif cmd == "resume" and alias:
        await _exec_resume(update, context, alias, text)


async def post_init(application: Application):
    """Automatically registers bot commands for Telegram's mobile autocomplete menu."""
    commands = [
        BotCommand("start", "Bot durumu ve yardım menüsü"),
        BotCommand("engine", "[ad] AI motorunu butonla veya yazarak değiştir"),
        BotCommand("ai", "<soru> Genel AI danışmanı (algoritmalar, mimari, serbest soru)"),
        BotCommand("projects", "Tanımlı projeleri listele"),
        BotCommand("status", "<proje> Git dalı ve temizlik durumu"),
        BotCommand("diff", "<proje> Yapılan değişiklikleri göster"),
        BotCommand("push", "<proje> [mesaj] Değişiklikleri commit ve push et"),
        BotCommand("ask", "[proje] <soru> Kod analizi veya genel soru"),
        BotCommand("do", "<proje> <talimat> Dal açarak AI ile kod yazdır"),
        BotCommand("resume", "<proje> <yanıt> Yarım kalan Claude Code oturumuna devam et"),
        BotCommand("ls", "<proje> [klasör] Dosya ve klasörleri listele"),
        BotCommand("file", "<proje> <yol> Dosya içeriğini oku veya indir"),
        BotCommand("open", "<proje> [yol] Masaüstü IDE ile projeyi aç"),
        BotCommand("cancel", "Bekleyen işlemi iptal et"),
    ]
    await application.bot.set_my_commands(commands)


def setup_application(config: Config) -> Application:
    """Configures and returns the python-telegram-bot Application."""
    app = ApplicationBuilder().token(config.telegram_token).post_init(post_init).build()

    # Create AI engine instance
    engine = create_engine(config)

    # Attach shared state
    app.bot_data["config"] = config
    app.bot_data["engine"] = engine
    app.bot_data["active_engine_name"] = config.ai_engine

    # Register command handlers
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("engine", cmd_engine))
    app.add_handler(CallbackQueryHandler(cb_engine_select, pattern=r"^engine:"))
    app.add_handler(CallbackQueryHandler(cb_wizard, pattern=r"^wiz:"))
    app.add_handler(CommandHandler("ai", cmd_ai))
    app.add_handler(CommandHandler("projects", cmd_projects))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("diff", cmd_diff))
    app.add_handler(CommandHandler("push", cmd_push))
    app.add_handler(CommandHandler("ask", cmd_ask))
    app.add_handler(CommandHandler("do", cmd_do))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("ls", cmd_ls))
    app.add_handler(CommandHandler("file", cmd_file))
    app.add_handler(CommandHandler("open", cmd_open))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pending_text))

    return app
