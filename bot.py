import asyncio
import html
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import Message
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from instagrapi import Client


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("instatop-bot")


@dataclass
class Config:
    telegram_token: str
    channel_id: int
    ig_username: str
    ig_password: str
    hashtags: list[str]
    max_items: int
    session_path: str

    @staticmethod
    def from_env() -> "Config":
        telegram_token = os.getenv("BOT_TOKEN", "").strip()
        channel_id_raw = os.getenv("CHANNEL_ID", "").strip()
        ig_username = os.getenv("IG_USERNAME", "").strip()
        ig_password = os.getenv("IG_PASSWORD", "").strip()
        hashtags_raw = os.getenv("IG_HASHTAGS", "reels,viral,trending").strip()
        max_items = int(os.getenv("MAX_ITEMS", "5"))
        session_path = os.getenv("IG_SESSION_PATH", "ig_session.json").strip()

        if not telegram_token:
            raise ValueError("BOT_TOKEN is required")
        if not channel_id_raw:
            raise ValueError("CHANNEL_ID is required")
        if not ig_username:
            raise ValueError("IG_USERNAME is required")
        if not ig_password:
            raise ValueError("IG_PASSWORD is required")

        hashtags = [item.strip().lstrip("#") for item in hashtags_raw.split(",") if item.strip()]
        if not hashtags:
            raise ValueError("IG_HASHTAGS must include at least one hashtag")

        return Config(
            telegram_token=telegram_token,
            channel_id=int(channel_id_raw),
            ig_username=ig_username,
            ig_password=ig_password,
            hashtags=hashtags,
            max_items=max_items,
            session_path=session_path,
        )


class InstagramReelsParser:
    def __init__(self, username: str, password: str, session_path: str) -> None:
        self.username = username
        self.password = password
        self.session_path = Path(session_path)
        self.client = Client()
        self._is_logged_in = False

    def _login(self) -> None:
        if self._is_logged_in:
            return

        if self.session_path.exists():
            self.client.load_settings(str(self.session_path))
            try:
                self.client.login(self.username, self.password)
                logger.info("Instagram login via saved session successful")
                self._is_logged_in = True
                return
            except Exception:
                logger.warning("Saved session failed, trying full login")

        self.client.login(self.username, self.password)
        self.client.dump_settings(str(self.session_path))
        self._is_logged_in = True
        logger.info("Instagram login successful, session saved")

    def fetch_top_reels(self, hashtags: list[str], limit: int) -> list[dict[str, Any]]:
        self._login()

        unique: dict[int, dict[str, Any]] = {}
        for hashtag in hashtags:
            medias = self.client.hashtag_medias_top(hashtag, amount=limit * 3)
            for media in medias:
                if getattr(media, "product_type", None) != "clips":
                    continue
                unique[media.pk] = {
                    "pk": media.pk,
                    "username": media.user.username if media.user else "unknown",
                    "caption": (media.caption_text or "").strip(),
                    "likes": media.like_count or 0,
                    "comments": media.comment_count or 0,
                    "views": media.play_count or media.view_count or 0,
                    "url": f"https://www.instagram.com/reel/{media.code}/",
                }

        items = list(unique.values())
        items.sort(key=lambda x: (x["views"], x["likes"], x["comments"]), reverse=True)
        return items[:limit]


class InStatopBot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.bot = Bot(
            token=config.telegram_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self.dispatcher = Dispatcher()
        self.scheduler = AsyncIOScheduler(timezone="UTC")
        self.parser = InstagramReelsParser(
            username=config.ig_username,
            password=config.ig_password,
            session_path=config.session_path,
        )

        self.dispatcher.message.register(self.handle_start, Command("start"))
        self.dispatcher.message.register(self.handle_now, Command("now"))

    async def handle_start(self, message: Message) -> None:
        await message.answer(
            "Привет! Я отправляю топовые Reels каждый час.\n"
            "Команда /now — собрать подборку прямо сейчас."
        )

    async def handle_now(self, message: Message) -> None:
        await message.answer("Собираю топ Reels, подожди 10-60 секунд...")
        text = await self.build_digest_text()
        await message.answer(text, disable_web_page_preview=True)

    async def build_digest_text(self) -> str:
        items = await asyncio.to_thread(
            self.parser.fetch_top_reels,
            self.config.hashtags,
            self.config.max_items,
        )

        if not items:
            return "Не нашёл Reels по заданным хештегам. Проверь IG_HASHTAGS."

        lines = [
            f"🔥 <b>Топ Reels</b> — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
            f"Хештеги: {', '.join('#' + tag for tag in self.config.hashtags)}",
            "",
        ]

        for idx, item in enumerate(items, start=1):
            caption = html.escape(item["caption"] or "Без описания")
            if len(caption) > 120:
                caption = caption[:120] + "..."

            lines.append(
                f"{idx}) <b>@{html.escape(item['username'])}</b>\n"
                f"▶️ {item['views']} | ❤️ {item['likes']} | 💬 {item['comments']}\n"
                f"📝 {caption}\n"
                f"🔗 {item['url']}\n"
            )

        return "\n".join(lines)

    async def send_hourly_digest(self) -> None:
        logger.info("Running hourly digest job")
        try:
            text = await self.build_digest_text()
            await self.bot.send_message(
                chat_id=self.config.channel_id,
                text=text,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("Failed to send hourly digest")

    async def start(self) -> None:
        self.scheduler.add_job(
            self.send_hourly_digest,
            trigger="interval",
            hours=1,
            next_run_time=datetime.now(timezone.utc),
        )
        self.scheduler.start()
        logger.info("Bot started")
        await self.dispatcher.start_polling(self.bot)


def main() -> None:
    cfg = Config.from_env()
    app = InStatopBot(cfg)
    asyncio.run(app.start())


if __name__ == "__main__":
    main()
