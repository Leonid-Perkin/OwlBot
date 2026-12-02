import asyncio
from telethon.tl.types import ChannelParticipantsAdmins
from urllib.parse import quote
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError
import json
import os
import time
import re
from datetime import datetime, timedelta
import requests
from bs4 import BeautifulSoup
from telethon.errors import QueryIdInvalidError

CACHE_DIR = "schedule_cache"
CACHE_TTL = 86400

def chunk_list(lst, size):
    for i in range(0, len(lst), size):
        yield lst[i:i + size]

async def mention_all_users(client, chat_id, bot_id, event=None):
    try:
        participants = await client.get_participants(chat_id)
    except Exception as e:
        if event:
            await event.reply(f"Не удалось получить список участников: {e}")
        else:
            await client.send_message(chat_id, f"Не удалось получить список участников: {e}")
        return

    if not participants:
        if event:
            await event.reply("Не удалось получить список участников.")
        else:
            await client.send_message(chat_id, "Не удалось получить список участников.")
        return

    batch_size = 100
    for batch in chunk_list(participants, batch_size):
        mention_str = ' '.join(f'<a href="tg://user?id={p.id}">{p.first_name or "User"}</a>' 
                            for p in batch if p.id != bot_id)
        if event:
            await event.reply(mention_str, parse_mode='html')
        else:
            await client.send_message(chat_id, mention_str, parse_mode='html')

    if event and hasattr(event, 'answer'):
        try:
            await event.answer("Все пользователи упомянуты!", alert=True)
        except Exception:
            pass
    elif event:
        await event.reply("Все пользователи упомянуты!")
    else:
        await client.send_message(chat_id, "Все пользователи упомянуты!")

def is_cache_valid(cache_filename: str) -> bool:
    if not os.path.exists(cache_filename):
        return False
    return (time.time() - os.path.getmtime(cache_filename)) < CACHE_TTL

def load_from_cache(group: str, date: str) -> dict | None:
    cache_filename = os.path.join(CACHE_DIR, f"{group}_{date}.json")
    if is_cache_valid(cache_filename):
        with open(cache_filename, "r", encoding="utf-8") as f:
            return json.load(f)
    return None

def save_to_cache(group: str, date: str, schedule: list):
    if not os.path.exists(CACHE_DIR):
        os.makedirs(CACHE_DIR)
    cache_filename = os.path.join(CACHE_DIR, f"{group}_{date}.json")
    with open(cache_filename, "w", encoding="utf-8") as f:
        json.dump(schedule, f, ensure_ascii=False, indent=2)

def parse_time_to_minutes(time_str: str) -> int:
    """Преобразует время в формате 'HH:MM' в минуты для сортировки."""
    try:
        start_time = time_str.split(" - ")[0]
        hours, minutes = map(int, start_time.split(":"))
        return hours * 60 + minutes
    except (ValueError, IndexError):
        return float('inf')

async def fetch_schedule_for_date(group: str, date: str, browser) -> list:
    encoded_group = quote(group)
    url = f"https://schedule-of.mirea.ru/?scheduleTitle={encoded_group}&date={date}"

    context = await browser.new_context(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        viewport={"width": 1280, "height": 720},
        extra_http_headers={
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://schedule-of.mirea.ru/"
        }
    )
    page = await context.new_page()

    try:
        await page.goto(url, wait_until="networkidle", timeout=60000)
        await page.wait_for_load_state("domcontentloaded")
        await asyncio.sleep(1)

        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(0.5)

        schedule_blocks = await page.query_selector_all('div.TimeLine_fullcalendarText__fm4tW')
        if not schedule_blocks:
            return []

        schedule = []
        period = "Не указан"

        for i, block in enumerate(schedule_blocks):
            time_subject_elem = await block.query_selector('strong.TimeLine_eventTitle__oq7tU')
            time_subject_text = await time_subject_elem.inner_text() if time_subject_elem else "Нет данных"
            time_subject_text = time_subject_text.strip()

            if "неделя" in time_subject_text.lower() and not any(char in time_subject_text for char in [":", "-"]):
                period = time_subject_text
                continue
            elif "сессия" in time_subject_text.lower() and not any(char in time_subject_text for char in [":", "-"]):
                period = "Сессия"
                continue
            
            time_match = re.match(r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})\s*(.+)", time_subject_text)
            if time_match:
                start_time, end_time, subject = time_match.groups()
                time = f"{start_time} - {end_time}"
                subject = subject.strip()
            else:
                parts = time_subject_text.split(" ", 1)
                if len(parts) == 2 and "-" in parts[0]:
                    time = parts[0].replace(" ", "")
                    subject = parts[1].strip()
                else:
                    time = "Нет времени"
                    subject = time_subject_text if time_subject_text != "Нет данных" else "Нет предмета"
            
            details_block = await block.query_selector('div[style="white-space: nowrap;"]')
            room = await details_block.query_selector('strong') if details_block else None
            room = await room.inner_text() if room else "Нет данных"
            room = room.strip()

            await block.hover()
            await asyncio.sleep(0.2)
            try:
                dialog = await page.wait_for_selector('div[role="dialog"]', timeout=5000)
                extra_info = (await dialog.inner_text()).strip().split("\n") if dialog else []
                await page.mouse.click(0, 0)
            except PlaywrightTimeoutError:
                extra_info = []

            teacher = "Нет данных"
            groups = ["Нет данных о группах"]
            if extra_info:
                for line in extra_info:
                    if "Преподаватель:" in line:
                        teacher = line.replace("Преподаватель:", "").strip()
                        break
                else:
                    for line in extra_info:
                        if line.strip() and not line.startswith(("Группы:", "Аудитория:")):
                            teacher = line.strip()
                            break
                
                groups_section = False
                groups = []
                for line in extra_info:
                    if "Группы:" in line:
                        groups_section = True
                        continue
                    if groups_section and line.strip():
                        stripped = line.strip()
                        if re.match(r"^[А-Яа-яA-Za-z]{4}-\d{2}-\d{2}$", stripped):
                            groups.append(stripped)
                    elif groups_section and not line.strip():
                        break
                if not groups:
                    groups = ["Нет данных о группах"]
            
            schedule.append({
                "period": period,
                "time": time,
                "subject": subject,
                "room": room,
                "teacher": teacher,
                "groups": groups
            })

        schedule.sort(key=lambda x: parse_time_to_minutes(x["time"]))
        return schedule
    except Exception:
        return []
    finally:
        await context.close()

async def get_day_schedule(group: str, date: str, browser=None) -> list:
    cached_schedule = load_from_cache(group, date)
    if cached_schedule is not None:
        return cached_schedule

    if browser is not None:
        schedule = await fetch_schedule_for_date(group, date, browser)
    else:
        async with async_playwright() as p:
            b = await p.chromium.launch(headless=True, args=['--disable-blink-features=AutomationControlled'])
            try:
                schedule = await fetch_schedule_for_date(group, date, b)
            finally:
                await b.close()

    save_to_cache(group, date, schedule)
    return schedule

def calculate_break_time(end_time_prev: str, start_time_next: str) -> str:
    try:
        if " - " not in end_time_prev or " - " not in start_time_next:
            return "Не удалось рассчитать"
        end_prev = end_time_prev.split(' - ')[1]
        start_next = start_time_next.split(' - ')[0]
        end_hour, end_minute = map(int, end_prev.split(':'))
        start_hour, start_minute = map(int, start_next.split(':'))
        end_minutes = end_hour * 60 + end_minute
        start_minutes = start_hour * 60 + start_minute
        break_minutes = start_minutes - end_minutes
        if break_minutes <= 0:
            return "Нет перерыва"
        hours = break_minutes // 60
        minutes = break_minutes % 60
        if hours > 0:
            return f"{hours} ч {minutes} мин"
        return f"{minutes} мин"
    except (ValueError, IndexError):
        return "Не удалось рассчитать"

def format_schedule(schedule, date):
    if not schedule:
        return f"📅 **{date}**\nРасписание отсутствует"
    message = [f"📅 **{date}**", f"📆 **Период:** {schedule[0]['period']}"]
    for i, item in enumerate(schedule, 1):
        entry = [
            "────────────────────",
            f"🔹 **Пара №{i}**",
            f"⏰ **Время:** {item['time']}",
            f"📚 **Предмет:** {item['subject']}",
            f"🏫 **Аудитория:** {item['room']}",
            f"👨‍🏫 **Преподаватель:** {item['teacher']}",
            f"👥 **Группы:** {', '.join(item['groups'])}",
            "────────────────────"
        ]
        message.extend(entry)
        if i < len(schedule):
            break_time = calculate_break_time(item['time'], schedule[i]['time'])
            message.append(f"⏳ Перерыв: {break_time}")
            message.append("────────────────────")
    return "\n".join(message)

async def get_week_schedule(group: str, start_date: str):
    start = datetime.strptime(start_date, "%Y-%m-%d")
    week_schedule = {}
    missing_dates = []

    for i in range(7):
        date = (start + timedelta(days=i)).strftime("%Y-%m-%d")
        cached = load_from_cache(group, date)
        if cached is not None:
            week_schedule[date] = cached
        else:
            missing_dates.append(date)

    if missing_dates:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=['--disable-blink-features=AutomationControlled'])
            try:
                for date in missing_dates:
                    schedule = await get_day_schedule(group, date, browser=browser)
                    week_schedule[date] = schedule
            finally:
                await browser.close()

    return dict(sorted(week_schedule.items()))

HOROSCOPE_URL = "https://horo.mail.ru/prediction/{sign}/today/"
MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4,
    "мая": 5, "июня": 6, "июля": 7, "августа": 8,
    "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}

def _extract_horoscope_date(container):
    """Берёт дату из хлебных крошек «Прогноз на 2 декабря»."""
    breadcrumbs = container.select_one('[data-qa="Breadcrumbs"]')
    text = breadcrumbs.get_text(" ", strip=True) if breadcrumbs else ""
    match = re.search(r"Прогноз на (\d{1,2})\s+([А-Яа-яЁё]+)", text)
    if match:
        day = int(match.group(1))
        month = MONTHS.get(match.group(2).lower())
        if month:
            now = datetime.now()
            year = now.year
            # Учитываем переход через Новый год, если страница открыта 31 декабря или 1 января.
            if month == 1 and now.month == 12:
                year += 1
            elif month == 12 and now.month == 1:
                year -= 1
            return f"{day:02d}.{month:02d}.{year}"
    return datetime.now().strftime("%d.%m.%Y")

def _extract_horoscope_paragraphs(container):
    """Собирает абзацы прогноза из контейнера страницы horo.mail.ru."""
    paragraphs = []
    seen = set()

    # Текст прогноза размечен блоками data-qa="ArticleItem".
    for item in container.select('[data-qa="ArticleItem"]'):
        elements = item.find_all(["p", "li"])
        if not elements:
            elements = [item]
        for element in elements:
            text = element.get_text(" ", strip=True)
            if text and text not in seen:
                seen.add(text)
                paragraphs.append(text)

    if paragraphs:
        return paragraphs

    # Запасной вариант на случай изменения атрибутов вёрстки.
    for element in container.find_all("p"):
        text = element.get_text(" ", strip=True)
        if len(text) >= 80 and text not in seen:
            seen.add(text)
            paragraphs.append(text)
    return paragraphs

def fetch_horoscope(sign):
    """Загружает ежедневный гороскоп с horo.mail.ru."""
    url = HOROSCOPE_URL.format(sign=quote(sign))
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }
    try:
        response = requests.get(
            url,
            headers=headers,
            timeout=15
        )
        response.raise_for_status()
        response.encoding = response.apparent_encoding
        soup = BeautifulSoup(response.text, "html.parser")

        container = (
            soup.select_one('[data-qa="PredictionContent"]')
            or soup.select_one('main[data-qa="Main"]')
            or soup.select_one("main")
        )
        if not container:
            return "❌ Не удалось найти гороскоп."

        title = container.select_one("h1") or soup.select_one("h1")
        if title and "ороскоп" not in title.get_text(" ", strip=True):
            return "❌ Не удалось найти гороскоп."

        paragraphs = _extract_horoscope_paragraphs(container)
        if not paragraphs:
            return "❌ Текст гороскопа пуст."

        date_text = _extract_horoscope_date(container)
        return "\n\n".join([f"📅 **{date_text}**", *paragraphs])
    except requests.exceptions.RequestException as e:
        return f"❌ Ошибка при запросе: {e}"
    except Exception as e:
        return f"❌ Ошибка при обработке гороскопа: {e}"

async def is_user_admin(chat_id, user_id, client):
    try:
        admins = await client.get_participants(chat_id, filter=ChannelParticipantsAdmins)
        return any(admin.id == user_id for admin in admins)
    except Exception:
        try:
            permissions = await client.get_permissions(chat_id, user_id)
            return getattr(permissions, 'is_admin', False)
        except Exception:
            return False