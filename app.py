import json
import os
import re
import ssl
import smtplib
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


APP_TITLE = "FocusFlash"
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "focusflash.db"
ENV_PATH = BASE_DIR / ".env"
GEMINI_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "topic": {"type": "string"},
        "summary": {"type": "string"},
        "resources": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "title": {"type": "string"},
                    "query": {"type": "string"},
                },
                "required": ["type", "title", "query"],
            },
        },
    },
    "required": ["topic", "summary", "resources"],
}

GEMINI_TOPICS_SCHEMA = {
    "type": "object",
    "properties": {
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["name", "reason"],
            },
        },
        "summary": {"type": "string"},
    },
    "required": ["topics", "summary"],
}


def load_local_env():
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_local_env()

ANKI_CONNECT_URL = os.environ.get("ANKI_CONNECT_URL", "http://127.0.0.1:8765")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_FALLBACK_MODELS = ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]
GEMINI_ALLOW_INSECURE_SSL = os.environ.get("GEMINI_ALLOW_INSECURE_SSL", "true").lower() == "true"
HOST = os.environ.get("FOCUSFLASH_HOST", "127.0.0.1")
PORT = int(os.environ.get("FOCUSFLASH_PORT", "8000"))


def save_env_value(key, value):
    lines = []
    found = False
    if ENV_PATH.exists():
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        if line.strip().startswith(f"{key}="):
            lines[index] = f"{key}={value}"
            found = True
            break
    if not found:
        lines.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    os.environ[key] = value
    if key == "GEMINI_API_KEY":
        global GEMINI_API_KEY
        GEMINI_API_KEY = value
    if key == "GEMINI_MODEL":
        global GEMINI_MODEL
        GEMINI_MODEL = value


def today_iso():
    return date.today().isoformat()


def now_iso():
    return datetime.now().replace(microsecond=0).isoformat()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.executescript(
            """
            create table if not exists users (
                id integer primary key,
                email text not null,
                display_name text not null default 'Student',
                username_changes integer not null default 0,
                coins integer not null default 0,
                avatar_color text not null default '#35c2ff',
                avatar_frame text not null default 'spark',
                created_at text not null,
                last_active_date text
            );

            create table if not exists deck_goals (
                deck_name text primary key,
                done_by_date text
            );

            create table if not exists cards (
                card_id integer primary key,
                deck_name text not null,
                front text not null,
                back text not null,
                tags text not null default '',
                ease_label text,
                last_seen_at text,
                local_status text not null default 'fresh'
            );

            create table if not exists reviews (
                id integer primary key autoincrement,
                user_id integer not null,
                card_id integer not null,
                deck_name text not null,
                ease integer not null,
                ease_label text not null,
                reviewed_at text not null
            );

            create table if not exists daily_activity (
                user_id integer not null,
                activity_date text not null,
                count integer not null default 0,
                primary key (user_id, activity_date)
            );

            create table if not exists hard_topics (
                topic_key text primary key,
                title text not null,
                card_ids text not null,
                hard_count integer not null,
                recommendations text not null,
                updated_at text not null
            );

            create table if not exists reminder_log (
                user_id integer not null,
                reminder_type text not null,
                sent_date text not null,
                primary key (user_id, reminder_type, sent_date)
            );

            create table if not exists card_hints (
                card_id integer primary key,
                hint text not null,
                updated_at text not null
            );
            """
        )
        ensure_column(conn, "users", "username_changes", "integer not null default 0")
        ensure_column(conn, "users", "selected_deck", "text")
        ensure_column(conn, "reviews", "anki_synced", "integer not null default 0")
        conn.execute("delete from card_hints where hint like 'Hint unavailable%'")
        user = conn.execute("select id from users limit 1").fetchone()
        if not user:
            conn.execute(
                "insert into users (email, display_name, created_at) values (?, ?, ?)",
                ("", "Student", now_iso()),
            )


def ensure_column(conn, table, column, definition):
    columns = [row["name"] for row in conn.execute(f"pragma table_info({table})").fetchall()]
    if column not in columns:
        conn.execute(f"alter table {table} add column {column} {definition}")


def anki(action, params=None):
    payload = json.dumps({"action": action, "version": 6, "params": params or {}}).encode()
    req = urllib.request.Request(
        ANKI_CONNECT_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError("Could not reach AnkiConnect. Open Anki and enable the AnkiConnect add-on.") from exc
    if data.get("error"):
        raise RuntimeError(str(data["error"]))
    return data.get("result")


def strip_html(value):
    text = value or ""
    text = re.sub(r"(?is)<style[^>]*>.*?</style>", "", text)
    text = re.sub(r"(?is)<script[^>]*>.*?</script>", "", text)
    out = []
    in_tag = False
    for char in text:
        if char == "<":
            in_tag = True
        elif char == ">":
            in_tag = False
            out.append(" ")
        elif not in_tag:
            out.append(char)
    return " ".join("".join(out).split())


def clean_card_html(value, is_back=False):
    text = value or ""
    text = re.sub(r"(?is)<style[^>]*>.*?</style>", "", text)
    text = re.sub(r"(?is)<script[^>]*>.*?</script>", "", text)

    if is_back:
        parts = re.split(r"(?is)<hr[^>]*id=[\"']?answer[\"']?[^>]*>", text)
        if len(parts) > 1:
            text = parts[-1]
        else:
            parts = re.split(r"(?is)<hr[^>]*>", text)
            if len(parts) > 1:
                text = parts[-1]

    patterns = [
        r"(?is)<div[^>]*>\s*.*?stem\s*up\s+limited.*?</div>",
        r"(?is)<p[^>]*>\s*.*?stem\s*up\s+limited.*?</p>",
        r"(?is)(?:[©]|&copy;)?\s*(?:property\s+of\s+)?stem\s*up(?:\s+limited)?.*$",
        r"(?is)stemup.*$",
    ]
    for pattern in patterns:
        text = re.sub(pattern, "", text).strip()
    return text


def display_card_text(value, is_back=False):
    return escape(strip_html(clean_card_html(value, is_back)))


def extract_front_back(card_info):
    fields = card_info.get("fields", {})
    names = list(fields.keys())
    front = fields.get("Front", {}).get("value") if "Front" in fields else ""
    back = fields.get("Back", {}).get("value") if "Back" in fields else ""
    if not front and names:
        front = fields[names[0]].get("value", "")
    if not back and len(names) > 1:
        back = fields[names[1]].get("value", "")
    if not back:
        answer = card_info.get("answer", "")
        question = card_info.get("question", "")
        back = answer.replace(question, "")
    return front or card_info.get("question", ""), back or card_info.get("answer", "")


def sync_deck(deck_name):
    card_ids = anki("findCards", {"query": f'deck:"{deck_name}"'})
    if not card_ids:
        return 0
    imported = 0
    chunk_size = 100
    with db() as conn:
        for start in range(0, len(card_ids), chunk_size):
            chunk = card_ids[start : start + chunk_size]
            for item in anki("cardsInfo", {"cards": chunk}):
                front, back = extract_front_back(item)
                conn.execute(
                    """
                    insert into cards (card_id, deck_name, front, back, tags, last_seen_at)
                    values (?, ?, ?, ?, ?, ?)
                    on conflict(card_id) do update set
                        deck_name=excluded.deck_name,
                        front=excluded.front,
                        back=excluded.back,
                        tags=excluded.tags,
                        last_seen_at=excluded.last_seen_at
                    """,
                    (
                        int(item["cardId"]),
                        item.get("deckName", deck_name),
                        front,
                        back,
                        " ".join(item.get("tags", [])),
                        now_iso(),
                    ),
                )
                imported += 1
    return imported


def answer_card(card_id, ease):
    anki("answerCards", {"answers": [{"cardId": int(card_id), "ease": int(ease)}]})


def row_to_card(row):
    return {
        "card_id": row["card_id"],
        "deck_name": row["deck_name"],
        "front": display_card_text(row["front"], is_back=False),
        "back": display_card_text(row["back"], is_back=True),
        "tags": row["tags"],
        "ease_label": row["ease_label"],
        "local_status": row["local_status"],
    }


def get_user(conn):
    return conn.execute("select * from users order by id limit 1").fetchone()


def current_streak(conn, user_id):
    rows = conn.execute(
        "select activity_date from daily_activity where user_id=? and count > 0 order by activity_date desc",
        (user_id,),
    ).fetchall()
    dates = {date.fromisoformat(row["activity_date"]) for row in rows}
    cursor = date.today()
    streak = 0
    if cursor not in dates:
        cursor -= timedelta(days=1)
    while cursor in dates:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def recent_hard_streak(conn, user_id):
    rows = conn.execute(
        "select ease from reviews where user_id=? order by reviewed_at desc limit 5",
        (user_id,),
    ).fetchall()
    streak = 0
    for row in rows:
        if int(row["ease"]) == 2:
            streak += 1
        else:
            break
    return streak


def next_card(deck_name=None):
    with db() as conn:
        user = get_user(conn)
        hard_run = recent_hard_streak(conn, user["id"])
        params = []
        deck_clause = ""
        if deck_name:
            deck_clause = "and deck_name=?"
            params.append(deck_name)

        if hard_run >= 4:
            row = conn.execute(
                f"""
                select c.* from cards c
                where c.ease_label in ('Good', 'Easy') {deck_clause}
                order by random()
                limit 1
                """,
                params,
            ).fetchone()
            if row:
                card = row_to_card(row)
                card["rescue_mode"] = True
                card["rescue_message"] = "Quick confidence round: here is one you handled well before."
                return card

        row = conn.execute(
            f"""
            select * from cards
            where 1=1 {deck_clause}
            order by
                case local_status when 'fresh' then 0 else 1 end,
                coalesce(last_seen_at, '') asc,
                random()
            limit 1
            """,
            params,
        ).fetchone()
        if not row:
            return None
        card = row_to_card(row)
        card["rescue_mode"] = False
        return card


def ease_label(ease):
    return {1: "Again", 2: "Hard", 3: "Good", 4: "Easy"}.get(int(ease), "Good")


def sync_pending_reviews():
    try:
        with db() as conn:
            rows = conn.execute("select id, card_id, ease from reviews where anki_synced = 0").fetchall()
        if not rows:
            return
        for row in rows:
            try:
                answer_card(row["card_id"], row["ease"])
                with db() as conn:
                    conn.execute("update reviews set anki_synced = 1 where id = ?", (row["id"],))
            except Exception as exc:
                print(f"Background Anki sync failed for card {row['card_id']}: {exc}")
                break
    except Exception as exc:
        print(f"Error in sync_pending_reviews: {exc}")


def anki_sync_loop():
    while True:
        sync_pending_reviews()
        time.sleep(10)


def trigger_anki_sync():
    threading.Thread(target=sync_pending_reviews, daemon=True).start()


def record_review(card_id, ease):
    label = ease_label(ease)
    with db() as conn:
        user = get_user(conn)
        card = conn.execute("select * from cards where card_id=?", (card_id,)).fetchone()
        if not card:
            raise RuntimeError("Card is not in the local FocusFlash cache. Sync the deck first.")
        conn.execute(
            """
            insert into reviews (user_id, card_id, deck_name, ease, ease_label, reviewed_at, anki_synced)
            values (?, ?, ?, ?, ?, ?, 0)
            """,
            (user["id"], card_id, card["deck_name"], int(ease), label, now_iso()),
        )
        conn.execute(
            """
            insert into daily_activity (user_id, activity_date, count)
            values (?, ?, 1)
            on conflict(user_id, activity_date) do update set count=count+1
            """,
            (user["id"], today_iso()),
        )
        conn.execute(
            """
            update users
            set coins=coins+1, last_active_date=?
            where id=?
            """,
            (today_iso(), user["id"]),
        )
        conn.execute(
            "update cards set ease_label=?, local_status='reviewed', last_seen_at=? where card_id=?",
            (label, now_iso(), card_id),
        )
    trigger_anki_sync()
    return label


def deck_progress(deck_name):
    with db() as conn:
        total = conn.execute("select count(*) as n from cards where deck_name=?", (deck_name,)).fetchone()["n"]
        reviewed = conn.execute(
            "select count(distinct card_id) as n from reviews where deck_name=?",
            (deck_name,),
        ).fetchone()["n"]
        reviews_today = conn.execute(
            "select count(distinct card_id) as n from reviews where deck_name=? and reviewed_at like ?",
            (deck_name, f"{today_iso()}%"),
        ).fetchone()["n"]
        goal = conn.execute("select done_by_date from deck_goals where deck_name=?", (deck_name,)).fetchone()
    days_left = None
    done_by = goal["done_by_date"] if goal else ""
    if done_by:
        days_left = (date.fromisoformat(done_by) - date.today()).days
    remaining = max(total - reviewed, 0)
    if days_left is None:
        cards_today_goal = 0
    else:
        days_available = max(days_left, 1)
        total_needed_today = (remaining + reviews_today + days_available - 1) // days_available
        cards_today_goal = max(total_needed_today - reviews_today, 0)
    return {
        "deck_name": deck_name,
        "total": total,
        "reviewed": reviewed,
        "remaining": remaining,
        "done_by_date": done_by,
        "days_left": days_left,
        "cards_today_goal": cards_today_goal,
    }


def short_deck_name(deck):
    if not deck:
        return "Choose a deck"
    parts = [part.strip() for part in deck.split("::") if part.strip()]
    return parts[-1] if parts else deck


def deck_needs_deadline(deck_name):
    if not deck_name:
        return False
    progress = deck_progress(deck_name)
    return not progress.get("done_by_date")


def get_selected_deck(conn=None):
    own_conn = conn is None
    if own_conn:
        conn = db()
    try:
        user = get_user(conn)
        selected = (user["selected_deck"] or "").strip()
        if selected:
            return selected
        row = conn.execute("select deck_name from cards order by deck_name limit 1").fetchone()
        return row["deck_name"] if row else ""
    finally:
        if own_conn:
            conn.close()


def set_selected_deck(deck_name):
    with db() as conn:
        user = get_user(conn)
        conn.execute("update users set selected_deck=? where id=?", (deck_name.strip(), user["id"]))


def deadline_view(deck_name):
    if not deck_name:
        return {
            "deck_name": "",
            "short_name": "Choose a deck deadline",
            "days_left": None,
            "days_label": "days left",
            "message": "Select a deck and set a deadline to start your countdown.",
            "cards_today_goal": 0,
            "has_deadline": False,
            "needs_deadline": False,
            "done_by_date": "",
            "goal_text": "Choose a deck and set when you want it completed.",
            "progress_pct": 0,
        }
    progress = deck_progress(deck_name)
    has_deadline = bool(progress["done_by_date"])
    countdown = f"{progress['days_left']} days left" if has_deadline else "No date set"
    goal_text = (
        f"{progress['reviewed']}/{progress['total']} cards touched - "
        f"{progress['remaining']} left - {countdown}"
    )
    if not has_deadline:
        goal_text = "Pick a done-by date to start your countdown."
    base = {
        "deck_name": deck_name,
        "short_name": short_deck_name(deck_name),
        "cards_today_goal": progress["cards_today_goal"] if has_deadline else 0,
        "has_deadline": has_deadline,
        "needs_deadline": not has_deadline,
        "done_by_date": progress["done_by_date"],
        "goal_text": goal_text,
        "progress_pct": round((progress["reviewed"] / progress["total"]) * 100) if progress["total"] else 0,
        "progress": progress,
    }
    if not has_deadline:
        return {
            **base,
            "days_left": None,
            "days_label": "days left",
            "message": "Pick a done-by date below to start your countdown.",
        }
    days = max(progress["days_left"] or 0, 0)
    return {
        **base,
        "days_left": days,
        "days_label": "day left" if days == 1 else "days left",
        "message": (
            f"{progress['remaining']} cards left by {progress['done_by_date']}. "
            f"Keep it light: {progress['cards_today_goal']} today."
        ),
    }


def deck_catalog():
    try:
        anki_decks = anki("deckNames") or []
    except Exception:
        anki_decks = []
    with db() as conn:
        local_decks = [
            row["deck_name"]
            for row in conn.execute("select distinct deck_name from cards order by deck_name").fetchall()
        ]
    return sorted(set(anki_decks + local_decks))


def deck_state_payload():
    selected = get_selected_deck()
    deadline = deadline_view(selected)
    return {
        "decks": deck_catalog(),
        "selected_deck": selected,
        "deadline": deadline,
        "needs_deadline_prompt": deadline["needs_deadline"] and bool(selected),
        "min_date": today_iso(),
    }


def topic_key_for(text):
    words = [w.lower().strip(".,:;!?()[]{}") for w in text.split()]
    words = [w for w in words if len(w) > 4]
    return "-".join(words[:5]) or "general"


def gemini_recommendations(cards):
    api_key = GEMINI_API_KEY.strip()
    struggling_cards = [
        {
            "card_id": card["card_id"],
            "front": strip_html(card["front"])[:140],
            "hard_count": card["hard_count"],
        }
        for card in cards
    ]
    fallback = {
        "topic": "Repeated hard cards",
        "summary": "Review the shared vocabulary and concepts across these cards, then retry them in small batches.",
        "resources": [
            {"type": "notes", "title": "Make a one-page error log", "query": "summarize the missed cards into definitions and examples"},
            {"type": "video", "title": "Search YouTube for the exact topic terms", "query": " ".join(strip_html(c["front"])[:80] for c in cards[:3])},
        ],
        "source": "local fallback",
        "struggling_cards": struggling_cards,
    }
    if not api_key:
        fallback["gemini_error"] = "GEMINI_API_KEY is not set. Add it to .env and restart the app."
        return fallback

    card_payload = [
        {"front": strip_html(c["front"]), "back": strip_html(c["back"]), "tags": c["tags"], "hard_count": c["hard_count"]}
        for c in cards
    ]
    topics_prompt = (
        "These are flashcards a student marked Again or Hard in Anki-style review.\n"
        "Work out what school revision topics are being tested.\n"
        "Return JSON only.\n\n"
        f"Flashcards:\n{json.dumps(card_payload, ensure_ascii=False)}"
    )
    try:
        topics_data = gemini_json_request(topics_prompt, json_schema=GEMINI_TOPICS_SCHEMA)
        topics = topics_data.get("topics", [])
        topic_names = [topic.get("name", "").strip() for topic in topics if topic.get("name", "").strip()]
        if not topic_names:
            raise RuntimeError("Gemini did not identify any topics.")

        sources_prompt = (
            "A student is struggling with these revision topics after marking related flashcards "
            "as Again or Hard:\n"
            f"{json.dumps(topic_names, ensure_ascii=False)}\n\n"
            "Recommend helpful revision resources for a UK school student.\n"
            "Include YouTube search terms, Khan Academy topics, BBC Bitesize searches, "
            "Save My Exams searches, Physics & Maths Tutor notes, or short notes prompts.\n"
            "Return JSON only. Include exactly 4 resources."
        )
        data = gemini_json_request(sources_prompt, json_schema=GEMINI_RESPONSE_SCHEMA)
        data.setdefault("resources", fallback["resources"])
        data.setdefault("topic", ", ".join(topic_names))
        data.setdefault(
            "summary",
            topics_data.get("summary", "These topics appeared in cards the student found difficult."),
        )
        data["source"] = f"Gemini ({GEMINI_MODEL})"
        data["struggling_cards"] = struggling_cards
        data["identified_topics"] = topics
        return data
    except urllib.error.HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        fallback["gemini_error"] = f"Gemini HTTP {exc.code}: {details[:260]}"
        return fallback
    except Exception as exc:
        fallback["gemini_error"] = f"Gemini request failed: {exc}"
        return fallback


def gemini_json_request(prompt_text, json_schema=None):
    text, _model = gemini_text_request(prompt_text, temperature=0.2, json_schema=json_schema)
    return json.loads(clean_json_text(text))


def gemini_text_request(prompt_text, temperature=0.2, json_schema=None):
    api_key = GEMINI_API_KEY.strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set.")
    errors = []
    models = []
    for model in [GEMINI_MODEL, *GEMINI_FALLBACK_MODELS]:
        if model and model not in models:
            models.append(model)
    generation_config = {"temperature": temperature}
    if json_schema:
        generation_config["responseMimeType"] = "application/json"
        generation_config["responseSchema"] = json_schema
    for model in models:
        for attempt in range(2):
            payload = {
                "contents": [{"role": "user", "parts": [{"text": prompt_text}]}],
                "generationConfig": generation_config,
            }
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                method="POST",
            )
            try:
                with gemini_urlopen(req, timeout=45) as response:
                    response_payload = json.loads(response.read().decode("utf-8"))
                if response_payload.get("error"):
                    raise RuntimeError(response_payload["error"].get("message", str(response_payload["error"])))
                return extract_gemini_text(response_payload), model
            except urllib.error.HTTPError as exc:
                details = exc.read().decode("utf-8", errors="replace")
                errors.append(f"{model}: HTTP {exc.code} {details[:160]}")
                if exc.code not in (429, 500, 502, 503, 504):
                    break
            except Exception as exc:
                errors.append(f"{model}: {exc}")
            time.sleep(0.8 + attempt)
    raise RuntimeError("; ".join(errors[-4:]) or "Gemini request failed.")


def extract_gemini_text(payload):
    if payload.get("error"):
        raise RuntimeError(payload["error"].get("message", str(payload["error"])))
    candidates = payload.get("candidates", [])
    if candidates:
        candidate = candidates[0]
        finish = candidate.get("finishReason", "")
        if finish in ("SAFETY", "RECITATION", "BLOCKLIST"):
            raise RuntimeError(f"Gemini blocked the response ({finish}).")
        parts = candidate.get("content", {}).get("parts", [])
        text_parts = [part.get("text", "") for part in parts if isinstance(part, dict) and part.get("text")]
        if text_parts:
            return "".join(text_parts)
    if payload.get("output_text"):
        return payload["output_text"]
    if payload.get("response", {}).get("text"):
        return payload["response"]["text"]
    for step in payload.get("steps", []):
        for part in step.get("content", []):
            if isinstance(part, dict) and part.get("text"):
                return part["text"]
    raise RuntimeError("Gemini response did not contain text.")


def clean_json_text(text):
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


def gemini_urlopen(req, timeout=20):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if (
            GEMINI_ALLOW_INSECURE_SSL
            and isinstance(reason, ssl.SSLCertVerificationError)
            and "CERTIFICATE_VERIFY_FAILED" in str(reason)
        ):
            context = ssl._create_unverified_context()
            return urllib.request.urlopen(req, timeout=timeout, context=context)
        raise


def gemini_health_check():
    api_key = GEMINI_API_KEY.strip()
    if not api_key:
        return {"enabled": False, "ok": False, "message": "GEMINI_API_KEY is missing."}
    try:
        text, model = gemini_text_request(
            'Reply with JSON only: {"ok": true}',
            temperature=0,
            json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        )
        json.loads(clean_json_text(text))
        return {"enabled": True, "ok": True, "message": f"Connected with {model}."}
    except Exception as exc:
        return {"enabled": True, "ok": False, "message": str(exc)}


def flashcard_hint(card_id):
    with db() as conn:
        cached = conn.execute("select hint from card_hints where card_id=?", (card_id,)).fetchone()
        if cached:
            return cached["hint"]
        card = conn.execute("select front, back, tags from cards where card_id=?", (card_id,)).fetchone()
        if not card:
            raise RuntimeError("Card not found. Sync the deck first.")
    front = strip_html(clean_card_html(card["front"], is_back=False))
    back = strip_html(clean_card_html(card["back"], is_back=True))
    tags = card["tags"]
    if not GEMINI_API_KEY.strip():
        hint = "Look for the key definition, equation, or unit being tested before revealing the answer."
        with db() as conn:
            conn.execute(
                "insert into card_hints (card_id, hint, updated_at) values (?, ?, ?) on conflict(card_id) do update set hint=excluded.hint, updated_at=excluded.updated_at",
                (card_id, hint, now_iso()),
            )
    else:
        prompt = (
            "Create one short hint for this flashcard. "
            "Do not give away the answer. "
            "Make it encouraging and specific enough to help a focused student think. "
            "Return plain text only, maximum 25 words.\n\n"
            f"Question: {front}\n"
            f"Answer: {back}\n"
            f"Tags: {tags}"
        )
        try:
            hint, _model = gemini_text_request(prompt, temperature=0.35)
            hint = " ".join(strip_html(hint).split())[:220]
            with db() as conn:
                conn.execute(
                    "insert into card_hints (card_id, hint, updated_at) values (?, ?, ?) on conflict(card_id) do update set hint=excluded.hint, updated_at=excluded.updated_at",
                    (card_id, hint, now_iso()),
                )
        except Exception:
            hint = "Look for the key definition, equation, or unit being tested before revealing the answer."
    return hint


def refresh_hard_topics():
    with db() as conn:
        rows = conn.execute(
            """
            select c.card_id, c.front, c.back, c.tags, count(*) as hard_count
            from reviews r
            join cards c on c.card_id=r.card_id
            where r.ease in (1, 2)
            group by c.card_id
            having hard_count >= 1
            order by hard_count desc
            limit 12
            """
        ).fetchall()
        if not rows:
            conn.execute("delete from hard_topics")
            return []
        groups = {}
        for row in rows:
            key = topic_key_for(strip_html(row["front"]) + " " + row["tags"])
            groups.setdefault(key, []).append(dict(row))
        active_keys = set(groups.keys())
        for stale in conn.execute("select topic_key from hard_topics").fetchall():
            if stale["topic_key"] not in active_keys:
                conn.execute("delete from hard_topics where topic_key=?", (stale["topic_key"],))
        saved = []
        for key, cards in groups.items():
            new_count = sum(int(c["hard_count"]) for c in cards)
            existing = conn.execute(
                "select hard_count, recommendations from hard_topics where topic_key=?",
                (key,),
            ).fetchone()
            recommendations = None
            if existing:
                old_recs = json.loads(existing["recommendations"])
                if int(existing["hard_count"]) == new_count and not old_recs.get("gemini_error"):
                    recommendations = old_recs
            if recommendations is None:
                recommendations = gemini_recommendations(cards[:6])
            title = recommendations.get("topic") or key.replace("-", " ").title()
            conn.execute(
                """
                insert into hard_topics (topic_key, title, card_ids, hard_count, recommendations, updated_at)
                values (?, ?, ?, ?, ?, ?)
                on conflict(topic_key) do update set
                    title=excluded.title,
                    card_ids=excluded.card_ids,
                    hard_count=excluded.hard_count,
                    recommendations=excluded.recommendations,
                    updated_at=excluded.updated_at
                """,
                (
                    key,
                    title,
                    json.dumps([c["card_id"] for c in cards]),
                    new_count,
                    json.dumps(recommendations),
                    now_iso(),
                ),
            )
            saved.append(recommendations)
        return saved


def send_email(to_address, subject, body):
    host = os.environ.get("SMTP_HOST", "")
    port = int(os.environ.get("SMTP_PORT", "587"))
    username = os.environ.get("SMTP_USERNAME", "")
    password = os.environ.get("SMTP_PASSWORD", "")
    from_address = os.environ.get("SMTP_FROM", username)
    if not all([host, username, password, from_address, to_address]):
        return False
    msg = EmailMessage()
    msg["From"] = from_address
    msg["To"] = to_address
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(host, port, timeout=15) as smtp:
        smtp.starttls()
        smtp.login(username, password)
        smtp.send_message(msg)
    return True


def reminder_loop():
    while True:
        try:
            with db() as conn:
                user = get_user(conn)
                if user and user["email"]:
                    today = date.today()
                    last_active = date.fromisoformat(user["last_active_date"]) if user["last_active_date"] else None
                    active_today = last_active == today
                    streak = current_streak(conn, user["id"])
                    hour = datetime.now().hour
                    if not active_today and streak > 0 and hour >= 18:
                        send_once(conn, user, "streak_risk", "Your FocusFlash streak needs one card today", "One tiny review keeps your streak alive. Open FocusFlash and do a single card.")
                    if last_active and (today - last_active).days >= 3:
                        send_once(conn, user, "inactive_3_days", "Your flashcards are waiting", "Three quiet days can happen. Start with one easy card and let momentum do the rest.")
        except Exception:
            pass
        time.sleep(60 * 60)


def send_once(conn, user, reminder_type, subject, body):
    sent = conn.execute(
        "select 1 from reminder_log where user_id=? and reminder_type=? and sent_date=?",
        (user["id"], reminder_type, today_iso()),
    ).fetchone()
    if sent:
        return
    if send_email(user["email"], subject, body):
        conn.execute(
            "insert into reminder_log (user_id, reminder_type, sent_date) values (?, ?, ?)",
            (user["id"], reminder_type, today_iso()),
        )


def api_response(handler, status, payload):
    body = json.dumps(payload).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def read_json(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if not length:
        return {}
    return json.loads(handler.rfile.read(length).decode("utf-8"))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/":
                return self.html(INDEX_HTML)
            if parsed.path == "/api/bootstrap":
                return api_response(self, 200, bootstrap())
            if parsed.path == "/api/decks":
                return api_response(self, 200, deck_state_payload())
            if parsed.path == "/api/next-card":
                deck = parse_qs(parsed.query).get("deck", [""])[0]
                return api_response(self, 200, {"card": next_card(deck or None)})
            if parsed.path == "/api/topics":
                return api_response(self, 200, {"topics": list_topics()})
            if parsed.path == "/api/gemini-health":
                return api_response(self, 200, gemini_health_check())
            if parsed.path == "/api/hint":
                card_id = int(parse_qs(parsed.query).get("card_id", ["0"])[0])
                return api_response(self, 200, {"hint": flashcard_hint(card_id)})
            api_response(self, 404, {"error": "Not found"})
        except Exception as exc:
            api_response(self, 500, {"error": str(exc)})

    def do_POST(self):
        parsed = urlparse(self.path)
        data = read_json(self)
        try:
            if parsed.path == "/api/profile":
                return api_response(self, 200, save_profile(data))
            if parsed.path == "/api/sync":
                deck = data.get("deck_name", "").strip()
                if not deck:
                    raise RuntimeError("Choose a deck first.")
                count = sync_deck(deck)
                set_selected_deck(deck)
                payload = bootstrap()
                payload["imported"] = count
                return api_response(self, 200, payload)
            if parsed.path == "/api/goal":
                deck = data.get("deck_name", "").strip()
                done_by = data.get("done_by_date", "").strip()
                if not deck or not done_by:
                    raise RuntimeError("Deck and date are required.")
                with db() as conn:
                    conn.execute(
                        "insert into deck_goals (deck_name, done_by_date) values (?, ?) on conflict(deck_name) do update set done_by_date=excluded.done_by_date",
                        (deck, done_by),
                    )
                set_selected_deck(deck)
                payload = bootstrap()
                payload["needs_deadline_prompt"] = False
                return api_response(self, 200, payload)
            if parsed.path == "/api/select-deck":
                deck = data.get("deck_name", "").strip()
                if not deck:
                    raise RuntimeError("Choose a deck first.")
                set_selected_deck(deck)
                return api_response(self, 200, bootstrap())
            if parsed.path == "/api/review":
                label = record_review(int(data["card_id"]), int(data["ease"]))
                threading.Thread(target=refresh_hard_topics, daemon=True).start()
                return api_response(self, 200, {"ease_label": label, "bootstrap": bootstrap(), "card": next_card(data.get("deck_name"))})
            if parsed.path == "/api/refresh-topics":
                with db() as conn:
                    conn.execute("delete from hard_topics")
                refresh_hard_topics()
                return api_response(self, 200, {"topics": list_topics()})
            if parsed.path == "/api/customise":
                return api_response(self, 200, customise(data))
            if parsed.path == "/api/gemini-settings":
                api_key = data.get("api_key", "").strip()
                model = data.get("model", "").strip() or GEMINI_MODEL
                if api_key:
                    save_env_value("GEMINI_API_KEY", api_key)
                save_env_value("GEMINI_MODEL", model)
                return api_response(self, 200, gemini_health_check())
            api_response(self, 404, {"error": "Not found"})
        except Exception as exc:
            api_response(self, 500, {"error": str(exc)})

    def html(self, content):
        body = content.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def save_profile(data):
    email = data.get("email", "").strip()
    name = data.get("display_name", "Student").strip() or "Student"
    username_cost = 15
    with db() as conn:
        user = get_user(conn)
        if name != user["display_name"]:
            changes = int(user["username_changes"] or 0)
            if changes > 0 and user["coins"] < username_cost:
                raise RuntimeError(f"You need {username_cost} coins to create a new username.")
            cost = username_cost if changes > 0 else 0
            conn.execute(
                "update users set coins=coins-?, email=?, display_name=?, username_changes=username_changes+1 where id=?",
                (cost, email, name, user["id"]),
            )
        else:
            conn.execute("update users set email=? where id=?", (email, user["id"]))
    return bootstrap()


def customise(data):
    color = data.get("avatar_color")
    frame = data.get("avatar_frame")
    cost = 25
    with db() as conn:
        user = get_user(conn)
        if user["coins"] < cost:
            raise RuntimeError("You need 25 coins to unlock a profile customisation.")
        new_color = color or user["avatar_color"]
        new_frame = frame or user["avatar_frame"]
        conn.execute(
            "update users set coins=coins-?, avatar_color=?, avatar_frame=? where id=?",
            (cost, new_color, new_frame, user["id"]),
        )
    return bootstrap()


def list_topics():
    with db() as conn:
        rows = conn.execute("select * from hard_topics order by hard_count desc, updated_at desc").fetchall()
    return [
        {
            "title": row["title"],
            "hard_count": row["hard_count"],
            "recommendations": json.loads(row["recommendations"]),
            "updated_at": row["updated_at"],
        }
        for row in rows
    ]


def bootstrap():
    with db() as conn:
        user = dict(get_user(conn))
        streak = current_streak(conn, user["id"])
        today_count = conn.execute(
            "select count from daily_activity where user_id=? and activity_date=?",
            (user["id"], today_iso()),
        ).fetchone()
        decks = conn.execute("select distinct deck_name from cards order by deck_name").fetchall()
        goals = [deck_progress(row["deck_name"]) for row in decks]
        selected = (user.get("selected_deck") or "").strip()
        if not selected and goals:
            selected = goals[0]["deck_name"]
    user["streak"] = streak
    user["today_count"] = today_count["count"] if today_count else 0
    deadline = deadline_view(selected)
    return {
        "user": user,
        "goals": goals,
        "selected_deck": selected,
        "deadline": deadline,
        "needs_deadline_prompt": deadline["needs_deadline"] and bool(selected),
        "min_date": today_iso(),
        "gemini_enabled": bool(GEMINI_API_KEY.strip()),
        "gemini_model": GEMINI_MODEL,
    }


INDEX_HTML = r"""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>FocusFlash</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #10131a;
      --panel: #191f2b;
      --panel-2: #202837;
      --text: #f7f8fb;
      --muted: #aeb7c8;
      --line: #30394a;
      --blue: #35c2ff;
      --green: #44d67c;
      --yellow: #ffd35c;
      --red: #ff6b6b;
      --pink: #ff83c1;
    }
    * { box-sizing: border-box; min-width: 0; }
    html { height: 100%; }
    body {
      margin: 0;
      min-height: 100%;
      min-height: 100dvh;
      overflow-x: hidden;
      background: radial-gradient(circle at top left, #23405c 0, transparent 36rem), var(--bg);
      color: var(--text);
      font-family: Inter, ui-sans-serif, system-ui, Segoe UI, Arial, sans-serif;
      letter-spacing: 0;
    }
    button, input, select { font: inherit; }
    button {
      border: 0;
      border-radius: 8px;
      padding: .8rem 1rem;
      background: var(--blue);
      color: #071018;
      font-weight: 800;
      cursor: pointer;
    }
    button.secondary { background: var(--panel-2); color: var(--text); border: 1px solid var(--line); }
    button.red { background: var(--red); }
    button.yellow { background: var(--yellow); }
    button.green { background: var(--green); }
    input, select {
      width: 100%;
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: .75rem .85rem;
      background: #111722;
      color: var(--text);
    }
    .app { min-height: 100dvh; padding: clamp(.65rem, 2vw, 1rem); }
    .shell { width: 100%; max-width: min(96rem, 100%); margin: 0 auto; display: grid; gap: 1rem; align-content: start; }
    .page.active { width: 100%; }
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 1rem;
      flex-wrap: wrap;
    }
    .nav-actions {
      display: grid;
      grid-template-columns: repeat(4, minmax(6.5rem, 1fr));
      gap: .5rem;
      max-width: 100%;
    }
    .page { display: none; min-width: 0; }
    .page.active { display: grid; gap: 1rem; }
    .home-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 1rem; }
    .home-hero {
      display: grid;
      grid-template-columns: minmax(17rem, .65fr) minmax(0, 1fr);
      gap: 1rem;
      align-items: stretch;
    }
    .deadline-panel {
      border: 2px solid var(--yellow);
      background: linear-gradient(150deg, rgba(255,211,92,.12), var(--panel));
    }
    .deadline-panel.needs-deadline {
      border-color: var(--yellow);
      box-shadow: 0 0 0 1px rgba(255,211,92,.25);
    }
    .deadline-heading { font-size: 1.1rem; color: var(--yellow); }
    .deadline-controls {
      display: flex;
      gap: .5rem;
      align-items: center;
      flex-wrap: wrap;
    }
    .deck-select-field { flex: 1 1 12rem; min-width: 0; max-width: 100%; }
    .date-field { flex: 0 1 auto; width: auto; min-width: 10rem; }
    .deadline-badge {
      display: inline-block;
      padding: .25rem .6rem;
      border-radius: 999px;
      font-size: .82rem;
      font-weight: 800;
    }
    .deadline-badge.needs { background: rgba(255,211,92,.2); color: var(--yellow); }
    .deadline-badge.set { background: rgba(68,214,124,.2); color: var(--green); }
    .deadline-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: .75rem;
      flex-wrap: wrap;
    }
    .modal-overlay {
      position: fixed;
      inset: 0;
      z-index: 100;
      background: rgba(7,16,24,.72);
      display: grid;
      place-items: center;
      padding: 1rem;
    }
    .modal-overlay[hidden] { display: none; }
    .modal { width: min(28rem, 100%); display: grid; gap: 1rem; }
    .modal-actions { display: flex; gap: .5rem; flex-wrap: wrap; }
    .modal-actions button { flex: 1 1 auto; }
    .countdown-orb {
      min-height: clamp(10rem, 28vw, 17rem);
      border-radius: 8px;
      background: radial-gradient(circle at 50% 35%, rgba(255,211,92,.34), transparent 42%), linear-gradient(150deg, #26344a, #151a25);
      border: 1px solid var(--line);
      display: grid;
      place-items: center;
      text-align: center;
      padding: 1.25rem;
    }
    .countdown-orb strong { display: block; font-size: clamp(3.5rem, 9vw, 7rem); line-height: .9; }
    .home-copy { align-content: center; }
    .nav-card {
      min-height: 11rem;
      display: grid;
      align-content: space-between;
      text-align: left;
      color: var(--text);
      background: linear-gradient(150deg, var(--panel-2), #141a24);
      border: 1px solid var(--line);
    }
    .nav-card strong { display: block; font-size: 1.35rem; color: var(--text); }
    .two-col { display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(18rem, .8fr); gap: 1rem; }
    .panel {
      min-width: 0;
      background: color-mix(in srgb, var(--panel) 92%, transparent);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 1rem;
    }
    .stack { display: grid; gap: 1rem; }
    .brand { display: flex; align-items: center; gap: .75rem; font-weight: 900; font-size: 1.25rem; min-width: 14rem; }
    .avatar {
      width: 3rem;
      height: 3rem;
      border-radius: 50%;
      background: var(--avatar, var(--blue));
      display: grid;
      place-items: center;
      color: #071018;
      font-weight: 900;
      font-size: .95rem;
      box-shadow: 0 0 0 .35rem rgba(255,255,255,.06);
    }
    .metric-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .75rem; }
    .metric { background: var(--panel-2); border: 1px solid var(--line); border-radius: 8px; padding: .8rem; }
    .metric strong { display: block; font-size: 1.6rem; }
    .muted { color: var(--muted); }
    .tiny { font-size: .82rem; }
    #deckTitle, #homeDeckTitle { overflow-wrap: anywhere; }
    .card-stage {
      min-width: 0;
      min-height: 0;
      display: grid;
      grid-template-rows: minmax(12rem, min(52vh, 52dvh)) auto;
      gap: 1rem;
    }
    .study-row {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(16rem, 22rem);
      gap: 1rem;
      min-height: 20rem;
      min-width: 0;
    }
    .deck-controls { display: flex; gap: .5rem; align-items: center; flex-wrap: wrap; }
    .deck-select { min-width: 0; }
    .flashcard {
      width: 100%;
      min-height: 20rem;
      border-radius: 8px;
      border: 1px solid var(--line);
      background: linear-gradient(150deg, #222b3c, #151a25);
      display: grid;
      align-content: center;
      gap: 1.5rem;
      padding: clamp(1rem, 4vw, 3rem);
      cursor: pointer;
      position: relative;
      overflow: hidden;
    }
    .flashcard::after {
      content: "";
      position: absolute;
      inset: auto -20% -35% -20%;
      height: 45%;
      background: linear-gradient(90deg, transparent, rgba(53,194,255,.18), transparent);
      transform: rotate(-4deg);
    }
    .question, .answer {
      position: relative;
      z-index: 1;
      max-width: 100%;
      font-size: clamp(1.35rem, 3.4vw, 3rem);
      line-height: 1.18;
      overflow-wrap: anywhere;
    }
    .answer {
      display: none;
      color: #dff5ff;
      border-top: 1px solid var(--line);
      padding-top: 1.5rem;
      font-size: clamp(1.1rem, 2.2vw, 2rem);
    }
    .flashcard.revealed .answer { display: block; }
    .hint-panel { align-content: start; }
    .hint-box {
      min-height: 9rem;
      background: var(--panel-2);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 1rem;
      color: #dff5ff;
    }
    .ease-row {
      display: grid;
      grid-template-columns: repeat(4, minmax(8rem, 1fr));
      gap: .75rem;
      position: relative;
      z-index: 2;
    }
    .rescue { border-color: var(--green); box-shadow: inset 0 0 0 1px rgba(68,214,124,.35); }
    .progress { height: .65rem; background: #101722; border-radius: 999px; overflow: hidden; border: 1px solid var(--line); }
    .bar { height: 100%; background: linear-gradient(90deg, var(--green), var(--blue)); width: 0%; }
    .shop-grid { display: grid; grid-template-columns: repeat(3, minmax(9rem, 1fr)); gap: .75rem; }
    .swatch, .avatar-choice {
      min-height: 3.25rem;
      padding: .5rem;
      border: 2px solid rgba(255,255,255,.25);
    }
    .avatar-choice {
      background: var(--panel-2);
      color: var(--text);
      display: grid;
      place-items: center;
      font-weight: 900;
    }
    .topic { border-top: 1px solid var(--line); padding-top: .8rem; }
    .toast {
      position: fixed;
      left: 50%;
      bottom: 1rem;
      transform: translateX(-50%);
      background: #f7f8fb;
      color: #111722;
      padding: .75rem 1rem;
      border-radius: 8px;
      font-weight: 800;
      display: none;
      max-width: min(34rem, calc(100vw - 2rem));
    }
    @media (max-width: 1050px) {
      .two-col, .home-grid, .home-hero, .study-row { grid-template-columns: 1fr; }
      .card-stage { min-height: auto; grid-template-rows: minmax(10rem, 38dvh) auto; }
      .ease-row { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .brand { min-width: 0; }
      .flashcard { min-height: 10rem; }
      .study-row { min-height: auto; }
      .nav-card { min-height: 8rem; }
    }
    @media (max-width: 640px) {
      .ease-row, .metric-grid, .shop-grid { grid-template-columns: 1fr 1fr; }
      .topbar { display: grid; }
      .nav-actions { grid-template-columns: repeat(2, minmax(0, 1fr)); width: 100%; }
      .nav-actions button { min-width: 0; padding-inline: .5rem; }
      .deck-controls, .deadline-controls { display: grid; grid-template-columns: 1fr; width: 100%; }
      .deck-controls input, .deck-controls select, .deck-controls button,
      .deadline-controls input, .deadline-controls select, .deadline-controls button {
        width: 100% !important; max-width: 100% !important; min-width: 0 !important;
      }
      .date-field { width: 100% !important; }
      .question { font-size: clamp(1.25rem, 7vw, 1.9rem); }
      .countdown-orb strong { font-size: clamp(2.5rem, 14vw, 4rem); }
    }
  </style>
</head>
<body>
  <div class="app">
    <div class="shell">
      <header class="panel topbar">
        <div class="brand"><div class="avatar" id="avatar">F</div><span id="headerName">Student</span></div>
        <nav class="nav-actions">
          <button class="secondary" onclick="showPage('home')">Home</button>
          <button class="secondary" onclick="showPage('flashcards')">Flashcards</button>
          <button class="secondary" onclick="showPage('shop')">Shop</button>
          <button class="secondary" onclick="showPage('account')">Account</button>
        </nav>
      </header>

      <main id="homePage" class="page active">
        <section class="home-hero">
          <div class="countdown-orb">
            <div>
              <strong id="deadlineDays">--</strong>
              <span id="deadlineLabel">days left</span>
            </div>
          </div>
          <div class="panel stack home-copy">
            <div>
              <strong id="homeDeckTitle">Choose a deck deadline</strong>
              <div class="muted" id="homeDeadlineText">Set a deadline for a deck to start your countdown.</div>
            </div>
            <div class="panel deadline-panel stack" id="homeDeadlinePanel">
              <strong class="deadline-heading">Done by date</strong>
              <div class="deadline-controls">
                <select id="homeDeckSelect" class="deck-select deck-select-field"></select>
                <input id="homeDoneBy" type="date" class="date-field" onchange="saveGoalFromHome()">
                <button onclick="saveGoalFromHome()" class="secondary">Set Deadline</button>
              </div>
            </div>
            <div class="metric-grid">
              <div class="metric"><strong id="streak">0</strong><span class="muted tiny">day streak</span></div>
              <div class="metric"><strong id="coins">0</strong><span class="muted tiny">coins</span></div>
              <div class="metric"><strong id="today">0</strong><span class="muted tiny">cards needed today</span></div>
              <div class="metric"><strong id="gemini">Off</strong><span class="muted tiny">topic support</span></div>
            </div>
          </div>
        </section>
        <section class="home-grid">
          <button class="nav-card" onclick="showPage('flashcards')">
            <strong>Flashcards</strong>
            <span class="muted">Review Anki cards, keep your streak, and earn coins.</span>
          </button>
          <button class="nav-card" onclick="showPage('shop')">
            <strong>Shop</strong>
            <span class="muted">Spend coins on profile customisation.</span>
          </button>
          <button class="nav-card" onclick="showPage('account')">
            <strong>Account</strong>
            <span class="muted">Set your email and username, import decks, and choose deadlines.</span>
          </button>
        </section>
      </main>

      <main id="flashcardsPage" class="page">
        <section class="panel deadline-panel stack" id="flashDeadlinePanel">
          <div class="deadline-header">
            <div>
              <strong class="deadline-heading">Done by date</strong>
              <div class="muted tiny" id="goalText">Choose when you want this deck completed.</div>
            </div>
            <span class="deadline-badge needs" id="deadlineBadge">Set a deadline</span>
          </div>
          <div class="deadline-controls deck-controls">
            <select id="deckSelect" class="deck-select deck-select-field"></select>
            <input id="doneBy" type="date" class="date-field" onchange="saveGoal()">
            <button onclick="saveGoal()" class="secondary">Set Deadline</button>
          </div>
          <div>
            <div style="display:flex;justify-content:space-between;gap:.5rem;align-items:center;flex-wrap:wrap;margin-bottom:.5rem">
              <strong id="deckTitle">Choose a deck</strong>
            </div>
            <div class="progress"><div class="bar" id="deckBar"></div></div>
          </div>
        </section>

        <section class="card-stage">
          <section class="study-row">
            <section id="card" class="flashcard" onclick="revealCard()">
              <div class="muted">Sync an Anki deck, then your first card will appear here.</div>
            </section>
            <aside class="panel stack hint-panel">
              <strong>Hint</strong>
              <div id="hintBox" class="hint-box muted">Use a hint when you are stuck.</div>
              <button class="secondary" onclick="loadHint()">Show Hint</button>
            </aside>
          </section>

          <section class="ease-row">
            <button class="red" onclick="review(1)">Again</button>
            <button class="yellow" onclick="review(2)">Hard</button>
            <button class="green" onclick="review(3)">Good</button>
            <button onclick="review(4)">Easy</button>
          </section>
        </section>

        <section class="panel stack">
          <div style="display:flex;justify-content:space-between;gap:.75rem;align-items:center;flex-wrap:wrap">
            <strong>Hard Topic Support</strong>
            <button class="secondary tiny" onclick="refreshTopics()">Refresh help</button>
          </div>
          <div class="muted tiny">Cards you mark Again or Hard are grouped here. Gemini suggests revision resources to help.</div>
          <div id="topics" class="stack muted tiny">Mark cards Again or Hard and recommendations will appear.</div>
        </section>
      </main>

      <main id="shopPage" class="page">
        <section class="panel stack">
          <strong>Profile Shop</strong>
          <div class="muted tiny">Each colour or profile picture costs 25 coins.</div>
          <strong class="tiny">Colours</strong>
          <div class="shop-grid">
            <button class="swatch" style="background:#35c2ff" onclick="customise('#35c2ff')"></button>
            <button class="swatch" style="background:#44d67c" onclick="customise('#44d67c')"></button>
            <button class="swatch" style="background:#ffd35c" onclick="customise('#ffd35c')"></button>
            <button class="swatch" style="background:#ff83c1" onclick="customise('#ff83c1')"></button>
            <button class="swatch" style="background:#b895ff" onclick="customise('#b895ff')"></button>
            <button class="swatch" style="background:#ff8f5c" onclick="customise('#ff8f5c')"></button>
          </div>
          <strong class="tiny">Profile Pictures</strong>
          <div class="shop-grid">
            <button class="avatar-choice" onclick="customise(null, 'initial')">Initial</button>
            <button class="avatar-choice" onclick="customise(null, 'A+')">A+</button>
            <button class="avatar-choice" onclick="customise(null, '99')">99</button>
            <button class="avatar-choice" onclick="customise(null, 'OK')">OK</button>
            <button class="avatar-choice" onclick="customise(null, 'GO')">GO</button>
            <button class="avatar-choice" onclick="customise(null, 'XP')">XP</button>
          </div>
        </section>
      </main>

      <main id="accountPage" class="page">
        <section class="two-col">
          <section class="panel stack">
            <strong>Profile</strong>
            <input id="name" placeholder="Username">
            <input id="email" placeholder="Email for reminders">
            <div class="muted tiny">Changing your username costs 15 coins. Email updates are free.</div>
            <button onclick="saveProfile()">Save</button>
          </section>

          <section class="panel stack">
            <strong>Anki & Deadline</strong>
            <select id="accountDeckSelect" class="deck-select"></select>
            <button onclick="loadDecks()" class="secondary">Refresh Decks</button>
            <button onclick="syncDeck()">Import / Sync Selected Deck</button>
            <div class="muted tiny">After importing a deck, you will be asked to set a study deadline.</div>
          </section>
        </section>
      </main>
    </div>
  </div>
  <div class="modal-overlay" id="deadlineModal" hidden>
    <div class="modal panel">
      <strong>Set your study deadline</strong>
      <p class="muted">When do you want to finish <strong id="modalDeckName">this deck</strong>?</p>
      <p class="muted tiny">A deadline helps you stay on track. We will show how many cards to do each day.</p>
      <input id="modalDoneBy" type="date" onchange="saveGoalFromModal()">
      <div class="modal-actions">
        <button onclick="saveGoalFromModal()">Set Deadline</button>
        <button class="secondary" onclick="closeDeadlineModal()">Later</button>
      </div>
    </div>
  </div>
  <div class="toast" id="toast"></div>
  <script>
    let state = {};
    let currentCard = null;

    async function api(path, options = {}) {
      const response = await fetch(path, {
        headers: {'Content-Type': 'application/json'},
        ...options
      });
      const data = await response.json();
      if (!response.ok || data.error) throw new Error(data.error || 'Request failed');
      return data;
    }

    function toast(message) {
      const el = document.getElementById('toast');
      el.textContent = message;
      el.style.display = 'block';
      clearTimeout(window.toastTimer);
      window.toastTimer = setTimeout(() => el.style.display = 'none', 2800);
    }

    async function refreshState() {
      try {
        state = await api('/api/bootstrap');
        renderState();
      } catch (err) {
        console.error('Failed to refresh state:', err);
      }
    }

    function showPage(name) {
      document.querySelectorAll('.page').forEach(page => page.classList.remove('active'));
      document.getElementById(`${name}Page`).classList.add('active');
      if (location.hash.slice(1) !== name) history.replaceState(null, '', `#${name}`);
      if (name === 'flashcards') {
        getNextCard();
        promptDeadlineIfNeeded();
      }
      if (!window.isBooting) {
        refreshState();
      }
    }

    async function boot() {
      window.isBooting = true;
      state = await api('/api/bootstrap');
      renderState();
      await loadDecks();
      await loadTopics();
      await getNextCard();
      const page = location.hash.slice(1);
      if (['home', 'flashcards', 'shop', 'account'].includes(page)) {
        showPage(page);
      } else {
        showPage('home');
      }
      window.isBooting = false;
    }

    function renderState() {
      const user = state.user || {};
      document.getElementById('streak').textContent = user.streak || 0;
      document.getElementById('coins').textContent = user.coins || 0;
      document.getElementById('gemini').textContent = state.gemini_enabled ? 'On' : 'Off';
      document.getElementById('email').value = user.email || '';
      document.getElementById('name').value = user.display_name || 'Student';
      document.getElementById('headerName').textContent = user.display_name || 'Student';
      document.getElementById('avatar').style.setProperty('--avatar', user.avatar_color || '#35c2ff');
      document.getElementById('avatar').textContent = avatarText(user);
      applyMinDates();
      renderGoal();
    }

    function avatarText(user) {
      const frame = user.avatar_frame || 'initial';
      if (frame === 'initial' || frame === 'spark') {
        return (user.display_name || 'F').slice(0, 1).toUpperCase();
      }
      return frame.slice(0, 3).toUpperCase();
    }

    function selectedDeck() {
      return state.selected_deck || '';
    }

    function applyMinDates() {
      const min = state.min_date || '';
      ['doneBy', 'homeDoneBy', 'modalDoneBy'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.min = min;
      });
    }

    function syncDateInputs(value) {
      ['doneBy', 'homeDoneBy', 'modalDoneBy'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.value = value || '';
      });
    }

    function openDeadlineModal(deck) {
      if (!deck) return;
      document.getElementById('modalDeckName').textContent = shortDeck(deck);
      document.getElementById('modalDoneBy').value = (state.deadline && state.deadline.done_by_date) || '';
      document.getElementById('deadlineModal').hidden = false;
    }

    function closeDeadlineModal() {
      document.getElementById('deadlineModal').hidden = true;
    }

    function promptDeadlineIfNeeded(force) {
      if (state.needs_deadline_prompt || force) openDeadlineModal(selectedDeck());
    }

    async function chooseDeck(deck) {
      if (!deck) return;
      state = await api('/api/select-deck', {method: 'POST', body: JSON.stringify({deck_name: deck})});
      setSelectedDeck(deck);
      renderState();
      await getNextCard();
      promptDeadlineIfNeeded();
    }

    function setSelectedDeck(deck) {
      document.querySelectorAll('.deck-select').forEach(select => {
        select.value = deck;
      });
    }

    function renderGoal() {
      const deadline = state.deadline || {};
      const deck = selectedDeck();
      document.getElementById('deckTitle').textContent = deck || 'Choose a deck';
      document.getElementById('goalText').textContent = deadline.goal_text || 'Choose when you want this deck completed.';
      document.getElementById('deckBar').style.width = `${deadline.progress_pct || 0}%`;
      syncDateInputs(deadline.done_by_date || '');
      updateDeadlinePanels(deadline);
      renderHomeDeadline(deadline);
    }

    function updateDeadlinePanels(deadline) {
      const deck = selectedDeck();
      const hasDeadline = !!(deadline && deadline.has_deadline);
      ['homeDeadlinePanel', 'flashDeadlinePanel'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.classList.toggle('needs-deadline', !!deck && !hasDeadline);
      });
      const badge = document.getElementById('deadlineBadge');
      if (!badge) return;
      if (hasDeadline) {
        badge.textContent = `${Math.max(deadline.days_left || 0, 0)} days left`;
        badge.className = 'deadline-badge set';
      } else {
        badge.textContent = deck ? 'Set a deadline' : 'Choose a deck';
        badge.className = 'deadline-badge needs';
      }
    }

    function renderHomeDeadline(deadline) {
      const active = deadline || {};
      if (!active.has_deadline) {
        document.getElementById('deadlineDays').textContent = '--';
        document.getElementById('deadlineLabel').textContent = 'days left';
        document.getElementById('homeDeckTitle').textContent = active.short_name || 'Choose a deck deadline';
        document.getElementById('homeDeadlineText').textContent = active.message || 'Select a deck and set a deadline to start your countdown.';
        document.getElementById('today').textContent = '0';
        return;
      }
      document.getElementById('deadlineDays').textContent = Math.max(active.days_left || 0, 0);
      document.getElementById('deadlineLabel').textContent = active.days_label || 'days left';
      document.getElementById('homeDeckTitle').textContent = active.short_name || 'Choose a deck';
      document.getElementById('homeDeadlineText').textContent = active.message || '';
      document.getElementById('today').textContent = active.cards_today_goal || 0;
    }

    function shortDeck(deck) {
      if (!deck) return 'Choose a deck';
      const parts = deck.split('::').map(part => part.trim()).filter(Boolean);
      return parts[parts.length - 1] || deck;
    }

    async function loadDecks() {
      try {
        const data = await api('/api/decks');
        const deckNames = data.decks || [];
        const selected = data.selected_deck || '';
        state.selected_deck = selected;
        state.deadline = data.deadline || state.deadline;
        state.needs_deadline_prompt = data.needs_deadline_prompt;
        state.min_date = data.min_date || state.min_date;
        document.querySelectorAll('.deck-select').forEach(select => {
          select.innerHTML = '';
          deckNames.forEach(deck => {
            const option = document.createElement('option');
            option.value = deck;
            option.textContent = deck;
            select.appendChild(option);
          });
          select.onchange = () => chooseDeck(select.value);
        });
        if (selected) setSelectedDeck(selected);
        renderState();
        promptDeadlineIfNeeded();
      } catch (err) {
        toast(err.message);
      }
    }

    async function saveProfile() {
      const nameVal = document.getElementById('name').value;
      const emailVal = document.getElementById('email').value;
      state = await api('/api/profile', {
        method: 'POST',
        body: JSON.stringify({email: emailVal, display_name: nameVal})
      });
      renderState();
      toast('Profile saved');
    }

    async function syncDeck() {
      const deck_name = selectedDeck();
      state = await api('/api/sync', {method:'POST', body: JSON.stringify({deck_name})});
      renderState();
      await getNextCard();
      toast(`Imported ${state.imported || 0} cards`);
      promptDeadlineIfNeeded(true);
    }

    async function saveGoalWithDate(done_by_date) {
      const deck_name = selectedDeck();
      if (!deck_name) throw new Error('Choose a deck first');
      if (!done_by_date) throw new Error('Pick a done-by date');
      state = await api('/api/goal', {method:'POST', body: JSON.stringify({deck_name, done_by_date})});
      renderState();
      closeDeadlineModal();
      toast('Countdown set');
    }

    async function saveGoal() {
      try {
        await saveGoalWithDate(document.getElementById('doneBy').value);
      } catch (err) {
        toast(err.message);
      }
    }

    async function saveGoalFromHome() {
      try {
        await saveGoalWithDate(document.getElementById('homeDoneBy').value);
      } catch (err) {
        toast(err.message);
      }
    }

    async function saveGoalFromModal() {
      try {
        await saveGoalWithDate(document.getElementById('modalDoneBy').value);
      } catch (err) {
        toast(err.message);
      }
    }

    async function getNextCard() {
      const data = await api(`/api/next-card?deck=${encodeURIComponent(selectedDeck())}`);
      currentCard = data.card;
      document.getElementById('hintBox').textContent = 'Use a hint when you are stuck.';
      document.getElementById('hintBox').classList.add('muted');
      renderCard();
    }

    function renderCard() {
      const el = document.getElementById('card');
      el.className = 'flashcard';
      if (!currentCard) {
        el.innerHTML = '<div class="muted">No local cards yet. Import a deck to begin.</div>';
        return;
      }
      if (currentCard.rescue_mode) el.classList.add('rescue');
      el.innerHTML = `
        ${currentCard.rescue_mode ? `<div class="muted">${currentCard.rescue_message}</div>` : ''}
        <div class="question">${currentCard.front}</div>
        <div class="answer">${currentCard.back}</div>
        <div class="muted tiny">Tap the card to reveal the answer.</div>
      `;
    }

    async function loadHint() {
      if (!currentCard) return toast('No card ready');
      const box = document.getElementById('hintBox');
      box.textContent = 'Thinking...';
      box.classList.add('muted');
      try {
        const data = await api(`/api/hint?card_id=${encodeURIComponent(currentCard.card_id)}`);
        box.textContent = data.hint;
        box.classList.remove('muted');
      } catch (err) {
        box.textContent = err.message;
        toast(err.message);
      }
    }

    function revealCard() {
      document.getElementById('card').classList.add('revealed');
    }

    async function review(ease) {
      if (!currentCard) return toast('No card ready');
      const data = await api('/api/review', {
        method: 'POST',
        body: JSON.stringify({card_id: currentCard.card_id, ease, deck_name: selectedDeck()})
      });
      state = data.bootstrap;
      currentCard = data.card;
      renderState();
      renderCard();
      await loadTopics();
      toast(`+1 coin - ${data.ease_label}`);
    }

    async function loadTopics() {
      const data = await api('/api/topics');
      renderTopics(data.topics || []);
    }

    async function refreshTopics() {
      try {
        const data = await api('/api/refresh-topics', {method: 'POST', body: '{}'});
        renderTopics(data.topics || []);
        toast('Topic support refreshed');
      } catch (err) {
        toast(err.message);
      }
    }

    function renderTopics(topics) {
      const el = document.getElementById('topics');
      if (!topics.length) {
        el.className = 'stack muted tiny';
        el.textContent = 'Mark cards Again or Hard and recommendations will appear.';
        return;
      }
      el.className = 'stack';
      el.innerHTML = topics.map(topic => {
        const cards = (topic.recommendations.struggling_cards || []).map(card =>
          `<div class="muted tiny">Again/Hard x${card.hard_count}: ${card.front}</div>`
        ).join('');
        const resources = (topic.recommendations.resources || []).map(r =>
          `<div class="muted tiny">${r.type}: ${r.title}<br><strong>${r.query}</strong></div>`
        ).join('');
        const error = topic.recommendations.gemini_error
          ? `<div class="muted tiny">Gemini: ${topic.recommendations.gemini_error}</div>`
          : '';
        const source = topic.recommendations.source
          ? `<div class="muted tiny">${topic.recommendations.source}</div>`
          : '';
        return `<div class="topic"><strong>${topic.title}</strong>${source}<div class="muted tiny">${topic.recommendations.summary || ''}</div>${cards}${error}${resources}</div>`;
      }).join('');
    }

    async function customise(color, frame) {
      state = await api('/api/customise', {method:'POST', body: JSON.stringify({avatar_color: color, avatar_frame: frame})});
      renderState();
      toast('Profile updated');
    }

    boot().catch(err => toast(err.message));
  </script>
</body>
</html>
"""


def main():
    init_db()
    threading.Thread(target=reminder_loop, daemon=True).start()
    threading.Thread(target=anki_sync_loop, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"{APP_TITLE} running at http://{HOST}:{PORT}")
    print("Open Anki with AnkiConnect enabled before importing decks.")
    server.serve_forever()


if __name__ == "__main__":
    main()
