#!/usr/bin/env python3
"""Simple TUI character chat with per-character SQLite memory and group/connect support."""

import argparse
import base64
import curses
import json
import os
import re
import shutil
import sqlite3
import subprocess
import textwrap
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import png

DEFAULT_CARDS = [
    "/home/bayazid/Downloads/Angela - Femdom mistress.card.png",
    "/home/bayazid/Downloads/Blackmailed to be the Law Professors Slave.card.png",
    "/home/bayazid/Downloads/Mistress Vex.card.png",
    "/home/bayazid/Downloads/Sara - Femdom Girlfriend.card.png",
]

DB_PATH = Path(__file__).resolve().parent / "chat_memory.db"


def load_character_card(card_path: str) -> Dict[str, str]:
    """Extract SillyTavern/Taverna V2 character metadata from a PNG card."""
    path = Path(card_path)
    fallback_name = path.stem.replace(".card", "").strip()
    card_data = {
        "id": fallback_name.lower().replace(" ", "_"),
        "name": fallback_name,
        "description": "",
        "personality": "",
        "first_mes": f"Hello. I'm {fallback_name}.",
        "scenario": "",
        "path": str(path),
    }

    if not path.exists():
        return card_data

    try:
        reader = png.Reader(filename=str(path))
        for chunk_type, chunk_data in reader.chunks():
            if chunk_type in (b"tEXt", b"iTXt"):
                if chunk_type == b"tEXt":
                    sep = chunk_data.find(b"\x00")
                    if sep == -1:
                        continue
                    key = chunk_data[:sep].decode("latin1", errors="ignore")
                    val = chunk_data[sep + 1 :]
                else:
                    parts = chunk_data.split(b"\x00", 5)
                    if len(parts) < 6:
                        continue
                    key = parts[0].decode("utf-8", errors="ignore")
                    val = parts[5]

                if key.lower() == "chara":
                    raw_json = base64.b64decode(val).decode("utf-8", errors="replace")
                    parsed = json.loads(raw_json)
                    data = parsed.get("data", parsed)
                    card_data["name"] = data.get("name") or fallback_name
                    card_data["description"] = data.get("description") or ""
                    card_data["personality"] = data.get("personality") or ""
                    card_data["scenario"] = data.get("scenario") or ""
                    if data.get("first_mes"):
                        card_data["first_mes"] = data["first_mes"]
                    break
    except Exception:
        pass

    return card_data


class MemoryStore:
    """SQLite-backed per-character history and cross-character connection store."""

    def __init__(self, db_path: Path = DB_PATH):
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                sender TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS connections (
                char_a TEXT NOT NULL,
                char_b TEXT NOT NULL,
                PRIMARY KEY (char_a, char_b)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    def get_setting(self, key: str, default: str = "") -> str:
        cur = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cur.fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )
        self.conn.commit()

    def get_history(self, channel: str, limit: int = 100) -> List[Tuple[str, str]]:
        cur = self.conn.execute(
            "SELECT sender, content FROM messages WHERE channel = ? ORDER BY id DESC LIMIT ?",
            (channel, limit),
        )
        rows = cur.fetchall()
        return [(r["sender"], r["content"]) for r in reversed(rows)]

    def add_message(self, channel: str, sender: str, content: str) -> None:
        self.conn.execute(
            "INSERT INTO messages (channel, sender, content) VALUES (?, ?, ?)",
            (channel, sender, content),
        )
        self.conn.commit()

    def clear_channel(self, channel: str) -> None:
        self.conn.execute("DELETE FROM messages WHERE channel = ?", (channel,))
        self.conn.commit()

    def connect(self, char_a: str, char_b: str) -> None:
        a, b = sorted([char_a, char_b])
        if a != b:
            self.conn.execute(
                "INSERT OR IGNORE INTO connections (char_a, char_b) VALUES (?, ?)",
                (a, b),
            )
            self.conn.commit()

    def disconnect(self, char_a: str, char_b: str) -> None:
        a, b = sorted([char_a, char_b])
        self.conn.execute(
            "DELETE FROM connections WHERE char_a = ? AND char_b = ?",
            (a, b),
        )
        self.conn.commit()

    def get_connected(self, char_id: str) -> List[str]:
        cur = self.conn.execute(
            "SELECT char_a, char_b FROM connections WHERE char_a = ? OR char_b = ?",
            (char_id, char_id),
        )
        result = []
        for r in cur.fetchall():
            other = r["char_b"] if r["char_a"] == char_id else r["char_a"]
            result.append(other)
        return result


def _find_offline_gguf() -> Optional[str]:
    env_model = os.environ.get("LLAMA_MODEL_PATH")
    if env_model and Path(env_model).exists():
        return env_model
    models_dir = Path.home() / "models"
    preferred = models_dir / "dolphin-2.8-mistral-7b-Q4_K_M.gguf"
    if preferred.exists():
        return str(preferred)
    if models_dir.exists():
        for p in sorted(models_dir.glob("*dolphin*.gguf")):
            return str(p)
        for p in sorted(models_dir.glob("*.gguf")):
            return str(p)
    return None


def clean_text(text: str) -> str:
    """Remove stars/markdown formatting and any leaked prompt prefixes."""
    text = re.sub(r"\*+", "", text)
    text = re.sub(r"`+", "", text)
    text = re.sub(r"^(System|User|You|Assistant):\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip()


def generate_reply(
    card: Dict[str, str],
    history: List[Tuple[str, str]],
    user_text: str,
    connected_names: List[str],
) -> str:
    """Run llama-cli offline with a local GGUF model."""
    system_parts = [f"You are {card['name']}."]
    if card["personality"]:
        system_parts.append(f"Personality: {card['personality']}")
    if card["description"]:
        system_parts.append(f"Description: {card['description'][:600]}")
    if connected_names:
        system_parts.append(
            f"You are currently connected in a shared chat with: {', '.join(connected_names)}."
        )

    llama_cli = shutil.which("llama-cli") or "/usr/local/bin/llama-cli"
    gguf_path = _find_offline_gguf()
    if Path(llama_cli).exists() and gguf_path:
        prompt_lines = [f"System: {' '.join(system_parts)}"]
        for sender, content in history[-6:]:
            prompt_lines.append(f"{sender}: {content}")
        prompt_lines.append(f"You: {user_text}")
        prompt_lines.append(f"{card['name']}:")
        prompt_text = "\n".join(prompt_lines)
        try:
            res = subprocess.run(
                [
                    llama_cli,
                    "-m",
                    gguf_path,
                    "-p",
                    prompt_text,
                    "-n",
                    "128",
                    "--temp",
                    "0.7",
                    "-no-cnv",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            out = res.stdout.strip()
            if prompt_text in out:
                out = out.split(prompt_text, 1)[-1].strip()
            if out:
                return clean_text(out.splitlines()[0])
        except Exception:
            pass

    conn_note = f" (with {', '.join(connected_names)})" if connected_names else ""
    return f"[{card['name']}{conn_note}]: (No GGUF model found in ~/models/)"


def generate_user_reply(card: Dict[str, str], history: List[Tuple[str, str]]) -> str:
    """Generate a reply AS the user (casual, slang, sarcastic, occasional typos)."""
    llama_cli = shutil.which("llama-cli") or "/usr/local/bin/llama-cli"
    gguf_path = _find_offline_gguf()
    if not (Path(llama_cli).exists() and gguf_path):
        return "idk lol, kinda busy rn"

    prompt_lines = [
        "System: Reply as a normal human texting. Use casual slang (ngl, tbh, bro, lol, fr), "
        "light sarcasm, short lowercase sentences, and occasional natural typos (like teh, u, r, prolly). "
        "Never sound like an AI. Reply directly to the last message."
    ]
    for sender, content in history[-6:]:
        prompt_lines.append(f"{sender}: {content}")
    prompt_lines.append("You:")
    prompt_text = "\n".join(prompt_lines)
    try:
        res = subprocess.run(
            [llama_cli, "-m", gguf_path, "-p", prompt_text, "-n", "64", "--temp", "0.85", "-no-cnv"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = res.stdout.strip()
        if prompt_text in out:
            out = out.split(prompt_text, 1)[-1].strip()
        if out:
            return out.splitlines()[0].strip()
    except Exception:
        pass
    return "yeah sure lol"


def run_tui(stdscr, cards: List[Dict[str, str]], store: MemoryStore) -> None:
    curses.curs_set(1)
    curses.halfdelay(2)
    curses.use_default_colors()
    if curses.has_colors():
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_GREEN, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_MAGENTA, -1)

    active_idx = 0
    input_buf = ""
    frame = 0
    spinner = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    user_name = store.get_setting("user_name", "You")
    status_msg = "Tab: switch | /name <you> | /connect <1-4> | /auto | /clear | /quit"

    # Seed first_mes for any character with empty history
    for c in cards:
        if not store.get_history(c["id"], limit=1):
            store.add_message(c["id"], c["name"], c["first_mes"])

    while True:
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        if height < 10 or width < 40:
            stdscr.addstr(0, 0, "Terminal too small.")
            stdscr.refresh()
            ch = stdscr.getch()
            if ch in (3, 27):
                break
            continue

        active_card = cards[active_idx]
        connected_ids = store.get_connected(active_card["id"])
        id_to_card = {c["id"]: c for c in cards}
        connected_names = [id_to_card[cid]["name"] for cid in connected_ids if cid in id_to_card]

        # Header: character tabs
        header_x = 0
        for idx, c in enumerate(cards):
            label = f" [{idx + 1}] {c['name'][:18]} "
            if header_x + len(label) >= width:
                break
            attr = curses.A_REVERSE | curses.A_BOLD if idx == active_idx else curses.A_DIM
            stdscr.addstr(0, header_x, label, attr)
            header_x += len(label) + 1

        # Connection bar
        conn_str = (
            f"Connected: {', '.join(connected_names)}"
            if connected_names
            else "Solo history (use /connect <1-4> to link characters)"
        )
        stdscr.addstr(1, 0, conn_str[: width - 1], curses.color_pair(3) if curses.has_colors() else 0)
        stdscr.hline(2, 0, curses.ACS_HLINE, width)

        # Chat area
        chat_top = 3
        chat_bottom = height - 4
        chat_lines: List[Tuple[str, int]] = []
        history = store.get_history(active_card["id"], limit=50)
        for sender, content in history:
            color = curses.color_pair(2) if sender == "You" else curses.color_pair(1)
            wrapped = textwrap.wrap(f"{sender}: {content}", width=max(10, width - 2)) or [""]
            for line in wrapped:
                chat_lines.append((line, color))

        visible_count = max(1, chat_bottom - chat_top)
        for i, (line, color) in enumerate(chat_lines[-visible_count:]):
            stdscr.addstr(chat_top + i, 1, line[: width - 2], color if curses.has_colors() else 0)

        # Status & input
        stdscr.hline(height - 3, 0, curses.ACS_HLINE, width)
        spin_char = spinner[frame % len(spinner)]
        frame += 1
        stdscr.addstr(height - 2, 0, f"{spin_char} {status_msg}"[: width - 1], curses.A_DIM)
        prompt = f"> {input_buf}"
        stdscr.addstr(height - 1, 0, prompt[: width - 1])
        stdscr.move(height - 1, min(len(prompt), width - 1))
        stdscr.refresh()

        try:
            ch = stdscr.get_wch()
        except curses.error:
            continue
        except KeyboardInterrupt:
            break
        if ch == "\t":
            active_idx = (active_idx + 1) % len(cards)
        elif ch in ("\n", "\r"):
            text = input_buf.strip()
            input_buf = ""
            if not text:
                continue
            if text in ("/quit", "/exit", "/q"):
                break
            elif text.startswith("/name "):
                new_name = text.split(" ", 1)[1].strip()
                if new_name:
                    user_name = new_name
                    store.set_setting("user_name", user_name)
                    status_msg = f"Name set to: {user_name}"
                else:
                    status_msg = "Usage: /name <your_name>"
            elif text == "/clear":
                store.clear_channel(active_card["id"])
                store.add_message(active_card["id"], active_card["name"], active_card["first_mes"])
                status_msg = f"Cleared history for {active_card['name']}."
            elif text.startswith("/connect "):
                arg = text.split(" ", 1)[1].strip()
                if arg.isdigit() and 1 <= int(arg) <= len(cards):
                    target = cards[int(arg) - 1]
                    store.connect(active_card["id"], target["id"])
                    status_msg = f"Connected {active_card['name']} <-> {target['name']}."
                else:
                    status_msg = "Usage: /connect <1-4>"
            elif text.startswith("/disconnect "):
                arg = text.split(" ", 1)[1].strip()
                if arg.isdigit() and 1 <= int(arg) <= len(cards):
                    target = cards[int(arg) - 1]
                    store.disconnect(active_card["id"], target["id"])
                    status_msg = f"Disconnected {active_card['name']} from {target['name']}."
                else:
                    status_msg = "Usage: /disconnect <1-4>"
            elif text == "/auto":
                auto_text = generate_user_reply(active_card, history)
                store.add_message(active_card["id"], "You", auto_text)
                reply = generate_reply(active_card, history + [("You", auto_text)], auto_text, connected_names)
                store.add_message(active_card["id"], active_card["name"], reply)
                status_msg = f"Auto-replied as you: {auto_text[:40]}"
            else:
                store.add_message(active_card["id"], "You", text)
                reply = generate_reply(active_card, history, text, connected_names)
                store.add_message(active_card["id"], active_card["name"], reply)
                # Also let connected characters chime in and record in their own histories
                for cid in connected_ids:
                    if cid in id_to_card:
                        other = id_to_card[cid]
                        other_hist = store.get_history(other["id"], limit=20)
                        other_reply = generate_reply(other, other_hist, text, [active_card["name"]])
                        store.add_message(active_card["id"], other["name"], other_reply)
                        store.add_message(other["id"], "You", f"[via {active_card['name']}] {text}")
                        store.add_message(other["id"], other["name"], other_reply)
        elif ch in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            input_buf = input_buf[:-1]
        elif isinstance(ch, str) and ch.isprintable():
            input_buf += ch


def main() -> None:
    parser = argparse.ArgumentParser(description="Simple TUI character chat with persistent memory.")
    parser.add_argument(
        "--cards",
        nargs="*",
        default=DEFAULT_CARDS,
        help="Paths to .card.png files (defaults to the 4 permanent cards).",
    )
    args = parser.parse_args()

    cards = [load_character_card(p) for p in args.cards]
    store = MemoryStore(DB_PATH)
    curses.wrapper(run_tui, cards, store)


if __name__ == "__main__":
    main()
