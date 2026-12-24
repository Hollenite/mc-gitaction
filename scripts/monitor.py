#!/usr/bin/env python3
"""
MC Server Monitor - RCON player tracking, Discord command execution,
chat/event forwarding, auto-shutdown.
"""

import os
import sys
import time
import json
import re
import struct
import socket
import subprocess
import traceback
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import quote as urlquote
from urllib.error import URLError, HTTPError

# ─── Config ────────────────────────────────────────────────
RCON_HOST = "localhost"
RCON_PORT = 25575
RCON_PASSWORD = "eae4ed6e919c326b79705204"
LOG_FILE = "server-run/logs/latest.log"
DISCORD_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
DISCORD_CHANNEL = os.environ.get("DISCORD_CHANNEL_ID", "")
EMPTY_TIMEOUT = 600
WARN_TIMEOUT  = 300
MAX_RUNTIME   = 19800
SAVE_INTERVAL = 3600
CHECK_INTERVAL = 10
CMD_PREFIX = "RCON::"
MONITOR_PREFIX = "MONITOR::"
DEFAULT_PREGEN_RADIUS = 2000
DEFAULT_PREGEN_HOURS = 3.0
MAX_PREGEN_HOURS = 5.0
CHUNKY_TASK_DIRS = (
    Path("server-run/plugins/Chunky/tasks"),
    Path("server-run/plugins/chunky/tasks"),
)


# ─── RCON Client ───────────────────────────────────────────

class RCON:
    def __init__(self, host, port, password):
        self.host = host
        self.port = port
        self.password = password
        self.sock = None
        self.req_id = 0

    def connect(self):
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.settimeout(5)
            self.sock.connect((self.host, self.port))
        except Exception as e:
            print(f"[RCON] Connection failed: {e}")
            self.sock = None
            return False
        resp = self._send(3, self.password)
        if resp is None:
            print("[RCON] Authentication failed!")
            self.sock = None
            return False
        print("[RCON] ✅ Connected and authenticated!")
        return True

    def command(self, cmd):
        if not self.sock:
            if not self.connect():
                return None
        try:
            return self._send(2, cmd)
        except Exception as e:
            print(f"[RCON] Command error ({cmd}): {e}")
            self.sock = None
            return None

    def _send(self, ptype, payload):
        self.req_id += 1
        body = struct.pack("<ii", self.req_id, ptype) + payload.encode("utf-8") + b"\x00\x00"
        packet = struct.pack("<i", len(body)) + body
        self.sock.sendall(packet)
        return self._recv()

    def _recv(self):
        raw = self._recv_bytes(4)
        if not raw:
            return None
        length = struct.unpack("<i", raw)[0]
        data = self._recv_bytes(length)
        if not data or len(data) < 10:
            return None
        return data[8:-2].decode("utf-8", errors="replace")

    def _recv_bytes(self, n):
        buf = b""
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except socket.timeout:
                return None
            if not chunk:
                return None
            buf += chunk
        return buf

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except:
                pass
            self.sock = None


# ─── Discord API ───────────────────────────────────────────

def discord_request(method, endpoint, body=None):
    """Make a Discord API request."""
    url = f"https://discord.com/api/v10{endpoint}"
    headers = {
        "Authorization": f"Bot {DISCORD_TOKEN}",
        "User-Agent": "DiscordBot (https://github.com/Hollenite/mc-gitaction, 1.0)",
    }

    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")

    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req) as resp:
            body_bytes = resp.read()
            if body_bytes:
                return json.loads(body_bytes)
            return True
    except HTTPError as e:
        err_body = e.read().decode() if e.fp else ""
        print(f"[DISCORD] HTTP {e.code} on {method} {endpoint}: {err_body[:300]}")
        return None
    except Exception as e:
        print(f"[DISCORD] Error on {method} {endpoint}: {e}")
        return None


def send_message(content):
    return discord_request("POST", f"/channels/{DISCORD_CHANNEL}/messages", {"content": content})


def send_embed(title, desc, color=3447003, fields=None):
    embed = {
        "title": title,
        "description": desc,
        "color": color,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if fields:
        embed["fields"] = [{"name": n, "value": v, "inline": il} for n, v, il in fields]
    return discord_request("POST", f"/channels/{DISCORD_CHANNEL}/messages", {"embeds": [embed]})


def get_recent_messages(limit=15):
    result = discord_request("GET", f"/channels/{DISCORD_CHANNEL}/messages?limit={limit}")
    return result if isinstance(result, list) else []


def add_reaction(message_id, emoji):
    encoded = urlquote(emoji, safe="")
    discord_request("PUT", f"/channels/{DISCORD_CHANNEL}/messages/{message_id}/reactions/{encoded}/@me")


def reply_to(message_id, content):
    discord_request("POST", f"/channels/{DISCORD_CHANNEL}/messages", {
        "content": content,
        "message_reference": {"message_id": str(message_id)}
    })


# ─── Log Watcher ──────────────────────────────────────────

class LogWatcher:
    CHAT_RE  = re.compile(r"\[.*INFO\].*: <(\w+)> (.+)")
    JOIN_RE  = re.compile(r"\[.*INFO\].*: (\w+) joined the game")
    LEAVE_RE = re.compile(r"\[.*INFO\].*: (\w+) left the game")
    DEATH_RE = re.compile(r"\[.*INFO\].*: (\w+ (?:was slain|was shot|drowned|blew up|was killed|fell|burned|hit the ground|went up in flames|was frozen|was pricked|tried to swim|starved|suffocated|was impaled|was squashed|was pummeled|walked into|was fireballed|was stung|was squished|withered away|experienced kinetic|didn't want|was obliterated|was blown up|died).*)")
    ADV_RE   = re.compile(r"\[.*INFO\].*: (\w+ has (?:made the advancement|completed the challenge|reached the goal) \[.+\])")
    DONE_RE  = re.compile(r"Done \(")

    def __init__(self, path):
        self.path = path
        self.position = 0
        self.server_ready = False

    def read_new(self):
        if not os.path.exists(self.path):
            return []
        try:
            with open(self.path, "r", errors="replace") as f:
                f.seek(self.position)
                lines = f.readlines()
                self.position = f.tell()
            return [l.strip() for l in lines if l.strip()]
        except:
            return []

    def parse(self, lines):
        events = []
        for line in lines:
            if not self.server_ready:
                if self.DONE_RE.search(line):
                    self.server_ready = True
                    events.append(("ready", None, None))
                continue

            m = self.CHAT_RE.search(line)
            if m:
                events.append(("chat", m.group(1), m.group(2)))
                continue
            m = self.JOIN_RE.search(line)
            if m:
                events.append(("join", m.group(1), None))
                continue
            m = self.LEAVE_RE.search(line)
            if m:
                events.append(("leave", m.group(1), None))
                continue
            m = self.DEATH_RE.search(line)
            if m:
                events.append(("death", m.group(1), None))
                continue
            m = self.ADV_RE.search(line)
            if m:
                events.append(("adv", m.group(1), None))
                continue
        return events


# ─── Monitor ──────────────────────────────────────────────

class Monitor:
    def __init__(self):
        self.rcon = RCON(RCON_HOST, RCON_PORT, RCON_PASSWORD)
        self.log = LogWatcher(LOG_FILE)
        self.players = set()
        self.start_time = time.time()
        self.last_save = time.time()
        self.empty_since = None
        self.warned = False
        self.processed = set()
        self.rcon_ok = False
        self.server_ready = False
        self.last_rcon_attempt = 0
        self.cmd_check_count = 0
        self.pregen = False
        self.pregen_until = None
        self.pregen_radius = DEFAULT_PREGEN_RADIUS
        self.pregen_complete = False

    def try_rcon(self):
        if self.rcon_ok:
            return True
        print("[MONITOR] Trying RCON connection...")
        if self.rcon.connect():
            self.rcon_ok = True
            for player in ("Hollenite", "HazelHere"):
                resp = self.rcon.command(f"op {player}")
                print(f"[MONITOR] op {player}: {resp}")
            return True
        return False

    def rcon_player_count(self):
        """Get reliable player count via RCON."""
        if not self.rcon_ok:
            return len(self.players), 10
        resp = self.rcon.command("list")
        if resp:
            m = re.search(r"There are (\d+) of a max of (\d+)", resp)
            if m:
                count = int(m.group(1))
                maxp = int(m.group(2))
                if ":" in resp:
                    names = resp.split(":", 1)[1].strip()
                    if names:
                        self.players = {n.strip() for n in names.split(",") if n.strip()}
                    else:
                        self.players = set()
                return count, maxp
        return len(self.players), 10

    def get_tps(self):
        if not self.rcon_ok:
            return None
        resp = self.rcon.command("tps")
        if resp:
            clean = re.sub(r"§.", "", resp)
            nums = re.findall(r"[\d.*]+", clean)
            # Filter to actual TPS values (should be around 0-20)
            tps = []
            for n in nums:
                if '*' in n:
                    tps.append(n)
                else:
                    try:
                        v = float(n)
                        if 0 <= v <= 20.5:
                            tps.append(f"{v:.1f}")
                    except:
                        pass
            return tps[:3] if len(tps) >= 3 else None
        return None

    def get_memory(self):
        try:
            with open("/proc/meminfo") as f:
                info = {}
                for line in f:
                    parts = line.split()
                    info[parts[0].rstrip(":")] = int(parts[1])
            total = info.get("MemTotal", 0) // 1024
            avail = info.get("MemAvailable", 0) // 1024
            return total - avail, total
        except:
            return None, None

    def uptime_str(self):
        s = int(time.time() - self.start_time)
        h, r = divmod(s, 3600)
        m, s = divmod(r, 60)
        return f"{h}h {m}m {s}s"

    def process_events(self):
        lines = self.log.read_new()
        events = self.log.parse(lines)

        if self.pregen:
            for line in lines:
                if re.search(r"Task finished for", line, re.I):
                    self.pregen_complete = True
                    print("[PREGEN] Chunky reported task finished.")

        for etype, d1, d2 in events:
            if etype == "ready":
                self.server_ready = True
                print("[MONITOR] Server ready! Connecting RCON...")
                # Give RCON more time to initialize
                for attempt in range(5):
                    time.sleep(3)
                    if self.try_rcon():
                        break
                    print(f"[RCON] Attempt {attempt+1}/5 failed, retrying...")

                count, maxp = self.rcon_player_count()
                tps = self.get_tps()
                mem_used, mem_total = self.get_memory()

                fields = [
                    ("🌐 IP", "`wiring-funding.gl.joinmc.link`", False),
                    ("👥 Players", f"{count}/{maxp}", True),
                    ("⛏️ Version", "Paper 26.4.1", True),
                    ("🎮 Gamemode", "Survival", True),
                ]
                if tps:
                    fields.append(("📊 TPS", ", ".join(tps), True))
                if mem_used and mem_total:
                    fields.append(("💾 RAM", f"{mem_used}/{mem_total} MB", True))
                fields.append(("⏱️ Max Runtime", "5.5 hours", True))
                fields.append(("🔌 Auto-Shutdown", "10 min if empty", True))

                send_embed(
                    "✅ Server is ONLINE!",
                    "Server loaded! Connect now!",
                    color=0x2ecc71,
                    fields=fields,
                )

            elif etype == "chat":
                send_message(f"💬 **{d1}**: {d2}")

            elif etype == "join":
                self.players.add(d1)
                c = len(self.players)
                plist = ", ".join(sorted(self.players)) or "None"
                send_embed(
                    f"👋 {d1} joined the game",
                    f"**Players online:** {c}/10\n**Online:** {plist}",
                    color=0x2ecc71,
                )
                self.empty_since = None
                self.warned = False

            elif etype == "leave":
                self.players.discard(d1)
                c = len(self.players)
                plist = ", ".join(sorted(self.players)) or "None"
                send_embed(
                    f"🚪 {d1} left the game",
                    f"**Players online:** {c}/10\n**Online:** {plist}",
                    color=0xf39c12,
                )

            elif etype == "death":
                send_message(f"💀 {d1}")

            elif etype == "adv":
                send_message(f"🏆 {d1}")

    def check_commands(self):
        """Poll Discord channel for RCON:: commands and execute them."""
        self.cmd_check_count += 1

        # Try reconnecting RCON if not connected (every 30 seconds)
        if not self.rcon_ok:
            now = time.time()
            if now - self.last_rcon_attempt >= 30:
                self.last_rcon_attempt = now
                print("[CMD] RCON not connected, attempting reconnect...")
                self.try_rcon()
            if not self.rcon_ok:
                return

        # Log every 6th check (~60 seconds) to confirm monitor is alive
        if self.cmd_check_count % 6 == 0:
            print(f"[CMD] Polling Discord... (check #{self.cmd_check_count}, RCON: {'OK' if self.rcon_ok else 'DOWN'})")

        try:
            messages = get_recent_messages(25)
        except Exception as e:
            print(f"[CMD] Failed to fetch messages: {e}")
            traceback.print_exc()
            return

        if not messages:
            print("[CMD] No messages returned from Discord API")
            return

        for msg in messages:
            msg_id = msg.get("id", "")
            content = msg.get("content", "")

            if not content.startswith(CMD_PREFIX):
                continue
            if msg_id in self.processed:
                continue

            cmd = content[len(CMD_PREFIX):].strip()
            if not cmd:
                continue

            self.processed.add(msg_id)
            print(f"[CMD] >>> Executing: '{cmd}' (msg {msg_id})")

            if cmd.startswith(MONITOR_PREFIX):
                result = self.handle_monitor_command(cmd[len(MONITOR_PREFIX):].strip())
            else:
                # Execute via RCON
                try:
                    result = self.rcon.command(cmd)
                    if result is not None:
                        result = re.sub(r"§.", "", result)
                    else:
                        result = "(no response)"
                except Exception as e:
                    result = f"Error: {e}"
                    self.rcon_ok = False  # Mark RCON as down
                    print(f"[CMD] RCON error, marking as disconnected")

            print(f"[CMD] <<< Result: {result}")

            # Reply in Discord
            try:
                reply_to(msg_id, f"```\n> {cmd}\n{result}\n```")
                print(f"[CMD] Replied to message {msg_id}")
            except Exception as e:
                print(f"[CMD] Failed to reply: {e}")
                traceback.print_exc()

            # Add ✅ reaction
            try:
                add_reaction(msg_id, "✅")
            except Exception as e:
                print(f"[CMD] Failed to react: {e}")

    def handle_monitor_command(self, payload):
        """Handle monitor-only commands that should not go to Minecraft RCON."""
        parts = payload.split()
        if not parts:
            return "Empty monitor command"

        action = parts[0].lower()
        args = {}
        for part in parts[1:]:
            if "=" in part:
                key, value = part.split("=", 1)
                args[key.lower()] = value

        if action == "pregen":
            try:
                radius = int(args.get("radius", DEFAULT_PREGEN_RADIUS))
                hours = float(args.get("hours", DEFAULT_PREGEN_HOURS))
            except ValueError:
                return "Invalid pregen radius or hours"
            return self.start_pregen(radius, hours)

        return f"Unknown monitor command: {action}"

    def _chunky_cmd(self, cmd, results):
        resp = self.rcon.command(cmd)
        clean = re.sub(r"§.", "", resp) if resp else "(no response)"
        results.append(f"> {cmd}\n{clean}")
        print(f"[PREGEN] {cmd}: {clean}")
        return clean

    def _chunky_text(self, text):
        return (text or "").lower()

    def _chunky_running(self, text):
        lower = self._chunky_text(text)
        if "no tasks running" in lower:
            return False
        return "task running" in lower or "processed:" in lower

    def _chunky_needs_confirm(self, text):
        lower = self._chunky_text(text)
        return "chunky confirm" in lower or "already started for this world" in lower

    def _saved_chunky_task(self):
        """Return the paused overworld task, if Chunky saved one that can continue."""
        for task_dir in CHUNKY_TASK_DIRS:
            if not task_dir.is_dir():
                continue
            for path in sorted(task_dir.glob("*.properties")):
                props = {}
                try:
                    for line in path.read_text(errors="replace").splitlines():
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        key, value = line.split("=", 1)
                        props[key.strip()] = value.strip()
                except OSError as e:
                    print(f"[PREGEN] Could not read {path}: {e}")
                    continue

                cancelled = props.get("cancelled", "false").lower() == "true"
                world = props.get("world", path.stem)
                if cancelled:
                    continue
                if world in ("world", "minecraft:overworld") or "overworld" in world or path.stem in ("world", "minecraft_overworld"):
                    try:
                        radius = float(props.get("radius", "0"))
                    except ValueError:
                        radius = 0.0
                    return {"path": str(path), "world": world, "radius": radius}
        return None

    def _verify_chunky_running(self, results):
        progress = self._chunky_cmd("chunky progress", results)
        return self._chunky_running(progress)

    def start_pregen(self, radius, hours):
        radius = max(100, min(int(radius), 10000))
        hours = max(0.5, min(float(hours), MAX_PREGEN_HOURS))
        results = []
        mode = "start"

        progress = self._chunky_cmd("chunky progress", results)
        saved = self._saved_chunky_task()

        if self._chunky_running(progress):
            mode = "already-running"
        elif saved and radius <= saved["radius"]:
            mode = "continue"
            cont = self._chunky_cmd("chunky continue", results)
            if "no tasks to continue" in self._chunky_text(cont):
                saved = None
        elif saved and radius > saved["radius"]:
            mode = "expand"
            self._chunky_cmd("chunky world world", results)
            self._chunky_cmd("chunky spawn", results)
            self._chunky_cmd(f"chunky radius {radius}", results)
            start = self._chunky_cmd("chunky start", results)
            if self._chunky_needs_confirm(start):
                self._chunky_cmd("chunky confirm", results)

        if mode == "start" or (saved is None and mode == "continue"):
            mode = "start"
            self._chunky_cmd("chunky world world", results)
            self._chunky_cmd("chunky spawn", results)
            self._chunky_cmd(f"chunky radius {radius}", results)
            start = self._chunky_cmd("chunky start", results)
            if self._chunky_needs_confirm(start):
                # A saved task exists that progress/files missed. Continue it
                # unless this request is expanding the radius.
                if saved and radius > saved["radius"]:
                    self._chunky_cmd("chunky confirm", results)
                else:
                    self._chunky_cmd("chunky continue", results)

        time.sleep(1)
        running = self._verify_chunky_running(results)
        if not running:
            time.sleep(2)
            running = self._verify_chunky_running(results)
        if not running:
            send_embed(
                "❌ Pregen Did Not Start",
                "Chunky did not start or continue generation. The server will keep the normal empty shutdown.",
                color=0xe74c3c,
            )
            return "\n".join(results)

        self.pregen = True
        self.pregen_complete = False
        self.pregen_radius = radius
        self.pregen_until = time.time() + (hours * 3600)
        self.empty_since = None
        self.warned = False

        mode_text = {
            "already-running": "Chunky was already generating.",
            "continue": "Continuing the saved Chunky task. Already generated chunks are skipped.",
            "expand": "Expanding the saved Chunky radius. Already generated chunks are skipped.",
            "start": "Chunky is generating the world. Already generated chunks are skipped.",
        }[mode]

        send_embed(
            "🗺️ AFK Pregen Started",
            f"{mode_text} Empty-server shutdown is paused until pregen ends.",
            color=0x3498db,
            fields=[
                ("📏 Radius", f"{radius} blocks", True),
                ("⏱️ Duration", f"{hours:g} hours", True),
                ("💾 Saves", "Hourly + on stop", True),
            ],
        )
        return "\n".join(results)

    def finish_pregen(self, reason):
        """Pause Chunky, save, then stop if empty or return to normal mode."""
        print(f"[PREGEN] Finishing: {reason}")
        if self.rcon_ok:
            pause_resp = self.rcon.command("chunky pause")
            print(f"[PREGEN] chunky pause: {pause_resp}")
            save_resp = self.rcon.command("save-all")
            print(f"[PREGEN] save-all: {save_resp}")
            time.sleep(5)

        self.pregen = False
        self.pregen_until = None
        count, _ = self.rcon_player_count()

        if count == 0:
            send_embed(
                "🗺️ Pregen Finished",
                f"{reason}\nSaving world and shutting down.",
                color=0xe67e22,
            )
            return True

        send_embed(
            "🗺️ Pregen Finished",
            f"{reason}\nPlayers are online, so the server will stay up with normal empty shutdown.",
            color=0x2ecc71,
        )
        self.empty_since = None
        self.warned = False
        return False

    def pregen_check(self):
        if not self.pregen:
            return False
        if self.pregen_complete:
            return self.finish_pregen("Chunky finished generating the selected radius.")
        if self.pregen_until and time.time() >= self.pregen_until:
            return self.finish_pregen("Pregen time limit reached. Chunky was paused.")
        return False

    def shutdown_check(self):
        """Check auto-shutdown conditions."""
        now = time.time()

        # Use RCON for accurate count
        count, _ = self.rcon_player_count()

        if self.pregen:
            self.empty_since = None
            self.warned = False
            return False

        if count == 0:
            if self.empty_since is None:
                self.empty_since = now
                print("[MONITOR] Server empty. Timer started.")

            dur = int(now - self.empty_since)

            if dur >= WARN_TIMEOUT and not self.warned:
                self.warned = True
                left = (EMPTY_TIMEOUT - dur) // 60
                send_embed(
                    "⚠️ Server Empty",
                    f"No players for {WARN_TIMEOUT // 60} min.\n"
                    f"Shutting down in **{left} minutes**...\n"
                    "Join to cancel!",
                    color=0xf1c40f,
                )

            if dur >= EMPTY_TIMEOUT:
                send_embed("⏹️ Auto-Shutdown",
                    "Empty for 10 min. Saving world...", color=0xe67e22)
                return True
        else:
            if self.empty_since:
                print(f"[MONITOR] {count} player(s) online. Timer cancelled.")
                if self.warned:
                    send_message("✅ Shutdown cancelled — player(s) online!")
                self.empty_since = None
                self.warned = False

        return False

    def runtime_check(self):
        if time.time() - self.start_time >= MAX_RUNTIME:
            send_embed("⏰ Runtime Limit",
                f"Ran for {self.uptime_str()}. Saving & stopping.\nUse **/start** to restart.",
                color=0xf1c40f)
            return True
        return False

    def save_check(self):
        now = time.time()
        if now - self.last_save >= SAVE_INTERVAL:
            print("[MONITOR] Auto-saving...")
            if self.rcon_ok:
                self.rcon.command("save-all")
                time.sleep(5)
            subprocess.run(["bash", "scripts/world-save.sh"], timeout=600)
            self.last_save = now
            send_message("💾 World auto-saved to Google Drive.")

    def mc_alive(self):
        pid_file = "/tmp/mc.pid"
        if not os.path.exists(pid_file):
            return True
        try:
            pid = int(open(pid_file).read().strip())
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, ValueError):
            return False

    def run(self):
        print("=" * 50)
        print("[MONITOR] Starting MC Server Monitor")
        print(f"[MONITOR] RCON: {RCON_HOST}:{RCON_PORT}")
        print(f"[MONITOR] Log:  {LOG_FILE}")
        print(f"[MONITOR] Auto-shutdown: {EMPTY_TIMEOUT}s empty")
        print(f"[MONITOR] Max runtime: {MAX_RUNTIME}s")
        print("=" * 50)

        # Wait for server to start
        print("[MONITOR] Waiting for server to start...")
        while True:
            self.process_events()
            if self.server_ready:
                break
            if not self.mc_alive():
                print("[MONITOR] Server process died during startup!")
                send_embed("💥 Server Failed to Start",
                    "Process died during startup.", color=0xe74c3c)
                return
            time.sleep(2)

        print("[MONITOR] Server is ready! Starting main loop.")

        # Main loop
        while True:
            try:
                self.process_events()
                self.check_commands()

                if self.pregen_check():
                    break
                if self.shutdown_check():
                    break
                if self.runtime_check():
                    break

                self.save_check()

                if not self.mc_alive():
                    send_embed("💥 Server Crashed",
                        "Server process died unexpectedly.", color=0xe74c3c)
                    break

            except Exception as e:
                print(f"[MONITOR] Loop error: {e}")
                traceback.print_exc()

            time.sleep(CHECK_INTERVAL)

        print("[MONITOR] Monitor exiting.")
        self.rcon.close()


if __name__ == "__main__":
    Monitor().run()
