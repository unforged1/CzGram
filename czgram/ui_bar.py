"""The small bar at the top of the screen. Single-threaded: Tk file handlers drive everything.

Windows' Tk has no file handlers, so there a thread per pipe reads into a queue that the
Tk loop empties every few milliseconds. All widget work still happens on the main thread.
"""
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import tkinter as tk

from . import config, ijp, speed

IS_WINDOWS = os.name == "nt"
POLL_MS = 30  # Windows only: how often the queues are emptied

BG = "#1F1E1D"
PANEL = "#2B2A28"
FG = "#F4F1EA"
MUTED = "#A8A29A"
ACCENT = "#D97757"
HINT = "#E8B48F"
FONT = "Segoe UI" if IS_WINDOWS else "DejaVu Sans"
MAX_TEXT_LINES = 9
CHARS_PER_TICK = 7  # at 8 ticks a second: quick to read but visibly "spoken"
QUICK_CHARS_PER_TICK = 40  # quick mode is about getting the answer now
THEME_NORMAL = {"bg": BG, "panel": PANEL, "fg": FG, "muted": MUTED, "accent": ACCENT, "hint": HINT}
THEME_SPEED = {"bg": "#0B1830", "panel": "#14294D", "fg": "#EAF6FF", "muted": "#8FB2D9",
               "accent": "#4FA8FF", "hint": "#9AD8FF"}
PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Child:
    """A child process whose stdout JSON lines arrive through a Tk file handler."""

    def __init__(self, root, args, on_message, on_exit, stdin_data=None):
        self.root, self.on_message, self.on_exit = root, on_message, on_exit
        self.buf = b""
        extra = {}
        if IS_WINDOWS:
            from .windows import child_flags
            extra = child_flags()
        self.proc = subprocess.Popen(
            [sys.executable, "-m"] + args, stdout=subprocess.PIPE, cwd=PKG_DIR,
            stdin=subprocess.PIPE if stdin_data else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **extra)
        if stdin_data:
            self.proc.stdin.write(stdin_data)
            self.proc.stdin.close()
        self.fd = self.proc.stdout.fileno()
        if IS_WINDOWS:
            self.inbox = queue.Queue()
            threading.Thread(target=self._read_thread, args=(self.proc.stdout, self.inbox),
                             daemon=True).start()
            self.root.after(POLL_MS, self._drain)
        else:
            root.createfilehandler(self.fd, tk.READABLE, self._readable)

    def _read_thread(self, pipe, inbox):
        while True:
            try:
                data = pipe.read1(65536)
            except (OSError, ValueError):
                data = b""
            inbox.put(data)
            if not data:
                try:
                    pipe.close()
                except OSError:
                    pass
                return

    def _drain(self):
        if self.proc is None:
            return
        try:
            while True:
                data = self.inbox.get_nowait()
                self._feed(data)
                if self.proc is None:
                    return
        except queue.Empty:
            self.root.after(POLL_MS, self._drain)

    def _readable(self, _fd, _mask):
        self._feed(os.read(self.fd, 65536))

    def _feed(self, data):
        if not data:
            self.close()
            self.on_exit()
            return
        self.buf += data
        *lines, self.buf = self.buf.split(b"\n")
        for line in lines:
            try:
                self.on_message(json.loads(line))
            except ValueError:
                pass

    def close(self):
        if self.proc is None:
            return
        if IS_WINDOWS:
            # Kill first: the reader thread then sees the pipe end and stops by itself.
            from .windows import kill_tree
            if self.proc.poll() is None:
                try:
                    kill_tree(self.proc.pid)
                except (OSError, subprocess.SubprocessError):
                    self.proc.kill()
            self.proc.wait()
            self.proc = None
            return
        self.root.deletefilehandler(self.fd)
        self.proc.stdout.close()
        if self.proc.poll() is None:
            self.proc.terminate()
        self.proc.wait()
        self.proc = None


class Bar:
    def __init__(self):
        self.cfg = config.load()
        self.items, self.index = [], 0
        self.scan = self.ai = self.watch = None
        self.watch_offer_only = False
        self.bulk = None       # bulk mode: {"items", "answers": {n: text}, "index", "done"}
        self.pending = ""      # text still to be "spoken"
        self.ai_cache = {}
        self.ai_started = False
        self.visible = False
        self.mascot = None
        self.colors = THEME_NORMAL
        self.reported = None   # for model "default": what Claude said it's using
        self.reported_for = None
        self.notice_base = ""

        self.root = tk.Tk(className="czgram")
        self.root.report_callback_exception = _log_error
        self.root.withdraw()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=ACCENT)
        self._build()
        self._listen()
        signal.signal(signal.SIGTERM, lambda *_: self.quit())

    # ---------------------------------------------------------- layout

    def _build(self):
        outer = tk.Frame(self.root, bg=BG)
        outer.pack(fill="both", expand=True, padx=0, pady=(0, 2))  # accent line along the bottom
        head = tk.Frame(outer, bg=BG)
        head.pack(fill="x", padx=8, pady=(6, 2))

        self.canvas = None
        self.mascot_box = tk.Frame(head, bg=BG)
        self.mascot_box.pack(side="left", padx=(0, 8))

        right = tk.Frame(head, bg=BG)
        right.pack(side="right", anchor="n")
        self.prev_btn = self._button(right, "◀", lambda: self.step(-1))
        self.count = tk.Label(right, bg=BG, fg=MUTED, font=(FONT, 9))
        self.next_btn = self._button(right, "▶", lambda: self.step(1))
        self.settings_btn = self._button(right, "⚙", self.open_settings)
        self.close_btn = self._button(right, "✕", self.dismiss)
        self.settings_btn.pack(side="left")
        self.close_btn.pack(side="left")

        info = tk.Frame(head, bg=BG)
        info.pack(side="left", fill="x", expand=True)
        self.title = tk.Label(info, bg=BG, fg=FG, font=(FONT, 11, "bold"), anchor="w", justify="left")
        self.title.pack(fill="x")
        self.snippet = tk.Label(info, bg=BG, fg=ACCENT, font=(FONT, 10), anchor="w", justify="left")
        self.snippet.pack(fill="x")
        self.hint = tk.Label(info, bg=BG, fg=HINT, font=(FONT, 10, "bold"), anchor="w", justify="left")

        self.text = tk.Text(outer, bg=PANEL, fg=FG, font=(FONT, 10), wrap="word", height=1, bd=0,
                            highlightthickness=0, padx=10, pady=6, cursor="arrow", spacing1=1)
        self.text.configure(state="disabled")
        self.text.bind("<Button-1>", lambda _e: self.finish_speaking())
        self.notice = tk.Label(outer, bg=BG, fg=MUTED, font=(FONT, 8), anchor="w", justify="left")
        # A link to the word's entry in the Internetová jazyková příručka, opened in the browser.
        self.ijp_word = None
        self.ijp_cache = {}
        self.ijp_link = tk.Label(outer, bg=BG, fg=HINT, font=(FONT, 9, "underline"), anchor="w",
                                 justify="left", cursor="hand2")
        self.ijp_link.bind("<Button-1>", lambda _e: self._open_ijp())
        # The bulk-mode offer sits in a footer packed at the bottom, so lines packed later (token
        # counts, sources) go above it and it always ends the panel.
        self.offer_box = tk.Frame(outer, bg=BG)
        self.offer = tk.Label(self.offer_box, bg=BG, fg=HINT, font=(FONT, 9, "bold"), anchor="w", justify="left")
        self.offer.pack(side="left", fill="x", expand=True)
        self.offer_pill = tk.Canvas(self.offer_box, bg=BG, highlightthickness=0, bd=0, width=0, height=0)
        self.pill_width = 0  # set when it's drawn; Tk on Windows reports a new canvas's width as "10c"
        self.offer_pill.pack(side="right", padx=(8, 0))
        self.root.bind("<Escape>", lambda _e: self.dismiss())

    def _button(self, parent, text, command):
        b = tk.Label(parent, text=text, bg=BG, fg=MUTED, font=(FONT, 11), padx=5, cursor="hand2")
        b.bind("<Button-1>", lambda _e: command())
        b.bind("<Enter>", lambda _e: b.configure(fg=self.colors["fg"]))
        b.bind("<Leave>", lambda _e: b.configure(fg=self.colors["muted"]))
        return b

    def _ensure_mascot(self):
        """The canvas exists only while the mascot option is on."""
        if self.cfg["mascot"] and self.canvas is None:
            from .mascot import HEIGHT, WIDTH, Mascot
            self.canvas = tk.Canvas(self.mascot_box, width=WIDTH, height=HEIGHT, bg=self.colors["bg"],
                                    highlightthickness=0, cursor="hand2")
            self.canvas.pack()
            self.canvas.bind("<Button-1>", lambda _e: self.finish_speaking())
            self.mascot = Mascot(self.canvas, on_tick=self._speak_tick)
            self.mascot.running = self.colors is THEME_SPEED
        elif not self.cfg["mascot"] and self.canvas is not None:
            self.mascot.stop()
            self.canvas.destroy()
            self.canvas = self.mascot = None

    def _update_speed(self):
        """Switches the blue look on or off to match the model in use."""
        # A report only describes the setup it came from.
        setup = (self.cfg["claude_backend"], self.cfg["code_model"])
        if setup != self.reported_for:
            self.reported, self.reported_for = None, setup
        new = THEME_SPEED if speed.should_run(self.cfg, self.reported) else THEME_NORMAL
        if new is self.colors:
            return
        old, self.colors = self.colors, new
        swap = {old[k].lower(): new[k] for k in old}
        stack = [self.root]
        while stack:
            widget = stack.pop()
            stack.extend(widget.winfo_children())
            for option in ("bg", "fg"):
                try:
                    value = str(widget.cget(option)).lower()
                except tk.TclError:
                    continue
                if value in swap:
                    widget.configure({option: swap[value]})
        if self.mascot:
            self.mascot.set_running(new is THEME_SPEED)

    def _fast_text(self):
        return self.watch is not None or self.colors is THEME_SPEED or self.bulk is not None

    def _width(self):
        return min(760, int(self._screen()[2] * 0.8))

    def _screen(self):
        """(x, y, width, height) of the primary monitor, under XWayland too."""
        if shutil.which("xrandr"):
            try:
                out = subprocess.run(["xrandr", "--query"], capture_output=True, text=True,
                                     timeout=2).stdout
                fallback = None
                for line in out.splitlines():
                    if " connected" not in line:
                        continue
                    for word in line.split():
                        if "+" in word and "x" in word:
                            size, x, y = word.split("+")
                            w, h = size.split("x")
                            geo = (int(x), int(y), int(w), int(h))
                            if " primary " in line:
                                return geo
                            fallback = fallback or geo
                if fallback:
                    return fallback
            except (OSError, subprocess.SubprocessError, ValueError):
                pass
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def _place(self):
        self.root.update_idletasks()
        x0, y0, sw, _sh = self._screen_cached
        w = self._width()
        wrap = w - 150 - (70 if self.canvas else 0)
        for label in (self.title, self.snippet, self.hint):
            label.configure(wraplength=wrap)
        self.notice.configure(wraplength=w - 20)
        self.offer.configure(wraplength=max(120, w - 30 - self.pill_width))
        self.root.update_idletasks()
        h = self.root.winfo_reqheight()
        self.root.geometry("%dx%d+%d+%d" % (w, h, x0 + (sw - w) // 2, y0))

    # ---------------------------------------------------------- scanning

    def start_scan(self):
        if self.scan is not None:
            return  # one at a time; a second press during a scan is ignored
        self.cfg = config.load()
        self._update_speed()
        if self.cfg["quick_mode"] and self.cfg["detection"] != "manual":
            # PrintScreen is the on/off switch. Page code only: no screenshot is taken.
            if self.watch is not None:
                self.dismiss()
            else:
                self.start_watch()
            return
        self._stop_watch()
        self.ai_cache = {}
        self._stop_ai()
        self.hide()
        self.root.update()
        # Let the compositor drop the bar so it isn't in the screenshot.
        self.root.after(150, self._spawn_scan)

    def _spawn_scan(self):
        if self.cfg["detection"] == "manual":
            self.scan = Child(self.root, ["czgram.scan", "--manual"], self._on_scan_message,
                              self._on_scan_exit, self._read_primary().encode("utf-8"))
        else:
            self.scan = Child(self.root, ["czgram.scan"], self._on_scan_message, self._on_scan_exit)

    def _read_primary(self):
        """The system's current selection, whichever app holds it. Empty if there is none."""
        if IS_WINDOWS:
            from .windows import read_selection
            return read_selection()
        for kind in ("UTF8_STRING", "STRING"):
            try:
                return self.root.selection_get(selection="PRIMARY", type=kind)[:500]
            except tk.TclError:
                pass
        return ""

    def _on_scan_message(self, msg):
        event = msg.get("event")
        if event == "captured":
            self.show_reading()
        elif event == "hide":
            self.hide()
            self.root.update()
        elif event == "result":
            self.show_result(msg)
            gaps = [i for i in msg.get("items", []) if i.get("kind") == "gap"]
            if msg.get("source") == "page code" and len(gaps) >= 2 and self.watch is None:
                # The tab may hold a whole set: let the watcher offer bulk mode for it.
                self.watch_offer_only = True
                self.watch = Child(self.root, ["czgram.watch", "--offer"], self._on_watch_message,
                                   self._on_watch_exit)

    def _on_scan_exit(self):
        self.scan = None

    # ---------------------------------------------------------- quick mode

    def start_watch(self):
        self._stop_ai()
        self.ai_cache = {}
        self.show_reading()
        self.title.configure(text="Quick mode")
        self.snippet.configure(text="Waiting for a question…")
        if self.mascot:
            self.mascot.rest = "busy"
            self.mascot.set_state("busy")
        self._place()
        self.watch_offer_only = False
        self.watch = Child(self.root, ["czgram.watch"], self._on_watch_message, self._on_watch_exit)

    def _on_watch_message(self, msg):
        event = msg.get("event", "")
        if event.startswith("bulk"):
            self._on_bulk_event(msg)
        elif msg.get("event") == "result":
            if self.bulk is None:
                self.show_result(msg)
        elif msg.get("event") == "status":
            text = msg.get("message", "")
            if text.startswith("Waiting"):
                self._set_notice("")
            else:
                self._set_notice("Quick mode: %s" % text)
            self._place()

    def _on_watch_exit(self):
        self.watch = None
        if self.watch_offer_only:
            # An offer after a PrintScreen scan simply lapses; that's not a failure.
            self.watch_offer_only = False
            if self.bulk is not None:
                self._end_bulk("")
            self._set_offer("")
            return
        if self.visible:
            self._set_notice("Quick mode stopped unexpectedly. Press PrintScreen to start it again.")
            if self.mascot:
                self.mascot.rest = "idle"
                self.mascot.set_state("sad")
            self._place()

    def _stop_watch(self):
        self._set_offer("")
        self.watch_offer_only = False
        self.bulk = None
        if self.watch is not None:
            self.watch.close()
            self.watch = None
        if self.mascot:
            self.mascot.rest = "idle"

    # ---------------------------------------------------------- bulk mode

    def _on_bulk_event(self, msg):
        event = msg["event"]
        if event == "bulk_offer":
            if not self.visible:
                self.show()
            self._set_offer("⚡ %d questions on this page: answer them all at once (bulk mode)." % msg["count"])
        elif event == "bulk_offer_end":
            self._set_offer("")
        elif event == "bulk_on":
            self._start_bulk(msg["items"], msg.get("title", ""))
        elif event == "bulk_next" and self.bulk is not None:
            self.bulk["index"] = msg["index"]
            self.show_bulk()
        elif event == "bulk_end":
            self._end_bulk(msg.get("reason", ""))

    def _set_offer(self, text):
        self.offer_box.pack_forget()
        if text:
            self.offer.configure(text=text)
            self._draw_pill("Double %s to Confirm" % config.BULK_KEYS[config.bulk_key(self.cfg)])
            self.offer_box.pack(side="bottom", fill="x", padx=10, pady=(4, 8))
        if self.visible:
            self._place()

    def _draw_pill(self, text):
        """A white, rounded button-shaped label naming the confirm shortcut."""
        import tkinter.font as tkfont
        font = tkfont.Font(root=self.root, family=FONT, size=9, weight="bold")
        h = font.metrics("linespace") + 10
        w = font.measure(text) + 2 * h // 2 + 8
        c = self.offer_pill
        c.delete("all")
        c.configure(width=w, height=h)
        self.pill_width = w
        r = h // 2
        # Two half circles and a box make the pill; Tk has no rounded rectangle of its own.
        c.create_oval(0, 0, 2 * r, h - 1, fill="#FFFFFF", outline="#FFFFFF")
        c.create_oval(w - 2 * r - 1, 0, w - 1, h - 1, fill="#FFFFFF", outline="#FFFFFF")
        c.create_rectangle(r, 0, w - r - 1, h - 1, fill="#FFFFFF", outline="#FFFFFF")
        c.create_text(w // 2, h // 2, text=text, fill=BG, font=font)

    def _start_bulk(self, items, title):
        self._set_offer("")
        self._stop_ai()
        self.bulk = {"items": items, "answers": {}, "index": 0, "done": False}
        self.items = []
        self._ensure_mascot()
        if not self.visible:
            self.show()
        if self.mascot:
            self.mascot.rest = "laptop"
            self.mascot.set_state("laptop")
        how = "one request for all %d" if self.cfg["use_claude"] else "offline answers for all %d"
        self.notice_base = ("Bulk mode: " + how + " · answer on the page and the next one follows") % len(items)
        self._set_notice(self.notice_base)
        if self.cfg["use_claude"]:
            payload = json.dumps({"bulk": [{k: i.get(k, "") for k in ("snippet", "line", "options", "context")}
                                           for i in items], "exercise": title}).encode()
            self.ai = Child(self.root, ["czgram.ai"], self._on_bulk_ai, self._on_bulk_ai_exit, payload)
        else:
            # Without AI answers, each item's offline suggestion is all there is.
            for n, item in enumerate(items, 1):
                self.bulk["answers"][n] = _offline_answer(item)
            self.bulk["done"] = True
        self.show_bulk()

    def _on_bulk_ai(self, msg):
        if self.bulk is None:
            return
        if "answer" in msg:
            self.bulk["answers"].setdefault(msg["answer"], msg["text"])
            if msg.get("ijp"):
                self.bulk.setdefault("ijp", {})[msg["answer"]] = msg["ijp"]
            if msg["answer"] == self.bulk["index"] + 1:
                self.show_bulk()
        elif "model" in msg:
            self.reported = msg["model"]
            self._update_speed()
        elif "tokens" in msg:
            self._show_tokens(msg["tokens"])
        elif "error" in msg:
            self._set_notice(msg["error"])
            self._place()

    def _on_bulk_ai_exit(self):
        self.ai = None
        if self.bulk is not None:
            self.bulk["done"] = True
            # Anything the reply skipped falls back to the offline suggestion.
            for n, item in enumerate(self.bulk["items"], 1):
                self.bulk["answers"].setdefault(n, _offline_answer(item))
            self.show_bulk()

    def show_bulk(self):
        bulk = self.bulk
        n = bulk["index"] + 1
        item = bulk["items"][bulk["index"]]
        self.title.configure(text="Bulk mode · %d of %d" % (n, len(bulk["items"])))
        self.snippet.configure(text=_shorten(item["snippet"] if item["snippet"] == item["line"]
                                             else "%s  ·  %s" % (item["snippet"], item["line"])))
        self.hint.pack_forget()
        for w in (self.prev_btn, self.count, self.next_btn):
            w.pack_forget()
        self.count.configure(text="%d/%d" % (n, len(bulk["items"])))
        self.prev_btn.pack(side="left", before=self.settings_btn)
        self.count.pack(side="left", before=self.settings_btn)
        self.next_btn.pack(side="left", before=self.settings_btn)
        self.text.pack(fill="x", padx=8, pady=(2, 6), before=self.notice if self.notice.winfo_manager() else None)
        self._clear_text()
        answer = bulk["answers"].get(n)
        # Instant, not typed out: bulk mode is about speed, and the mascot keeps typing anyway.
        self._append(answer or ("Working on all %d answers…" % len(bulk["items"]) if not bulk["done"]
                                else "No answer came back for this one."))
        self._fit_text()
        word = bulk.get("ijp", {}).get(n)
        self._set_ijp(word if self.cfg["use_claude"] else self._offline_ijp(item))

    def _bulk_step(self, delta):
        """◀ ▶ in bulk mode only look around; the page's answers still decide what's next."""
        bulk = self.bulk
        bulk["index"] = (bulk["index"] + delta) % len(bulk["items"])
        self.show_bulk()

    def _end_bulk(self, reason):
        self.bulk = None
        self._set_ijp(None)
        self._stop_ai()
        if self.mascot:
            self.mascot.rest = "busy" if self.watch is not None and not self.watch_offer_only else "idle"
            self.mascot.set_state("wave")
        self.title.configure(text="Bulk mode finished")
        self.snippet.configure(text=reason or "")
        self._clear_text()
        self.text.pack_forget()
        for w in (self.prev_btn, self.count, self.next_btn):
            w.pack_forget()
        self.notice_base = ""
        self._set_notice("Back to quick mode." if self.watch is not None and not self.watch_offer_only else "")
        self._place()

    def show_reading(self):
        self._ensure_mascot()
        self.items = []
        self.title.configure(text="Reading the screen…")
        self.snippet.configure(text="")
        self.hint.pack_forget()
        self.text.pack_forget()
        self.ijp_link.pack_forget()
        self.notice.pack_forget()
        for w in (self.prev_btn, self.count, self.next_btn):
            w.pack_forget()
        self.show()
        if self.mascot:
            self.mascot.set_state("think")

    def show_result(self, msg):
        self._ensure_mascot()
        self.items, self.index = msg.get("items", []), 0
        self.source = msg.get("source", "")
        note = msg.get("notice", "")
        if not self.visible:
            self.show()
        if self.items:
            source_text = "Read from: %s" % self.source if self.source else ""
            self.notice_base = " · ".join(x for x in (note, source_text) if x)
            self._set_notice(self.notice_base)
            self.show_item()
        else:
            self.title.configure(text=msg.get("empty_title") or (
                "No grammar exercise found" if not note else "Couldn't read this"))
            self.snippet.configure(text=msg.get("empty_text") or (
                "Nothing that looks like a Czech gap or question is on screen." if not note else ""))
            self.hint.pack_forget()
            self.text.pack_forget()
            self.ijp_link.pack_forget()
            self._set_notice(note)
            if self.mascot:
                self.mascot.set_state("sad")
            self._place()

    def _set_notice(self, text):
        self.notice.pack_forget()
        if text:
            self.notice.configure(text=text)
            self.notice.pack(fill="x", padx=10, pady=(2, 2))

    def show_item(self):
        self._stop_ai()
        self._set_ijp(None)
        item = self.items[self.index]
        self.title.configure(text=item["title"])
        context = item.get("context")
        self.snippet.configure(text=_shorten(item["snippet"] + (" · " + context if context else "")))
        cached = self.ai_cache.get((item["snippet"], item["line"]))
        if item.get("hint") and not cached:
            self.hint.configure(text=item["hint"])
            self.hint.pack(fill="x")
        else:
            self.hint.pack_forget()

        many = len(self.items) > 1
        for w in (self.prev_btn, self.count, self.next_btn):
            w.pack_forget()
        if many:
            self.count.configure(text="%d/%d" % (self.index + 1, len(self.items)))
            self.prev_btn.pack(side="left", before=self.settings_btn)
            self.count.pack(side="left", before=self.settings_btn)
            self.next_btn.pack(side="left", before=self.settings_btn)

        self.text.pack(fill="x", padx=8, pady=(2, 6), before=self.notice if self.notice.winfo_manager() else None)
        self._clear_text()
        self.say(cached or item["text"])
        if self.cfg["use_claude"] and not cached:
            self._start_ai(item)
        elif cached:
            self._set_ijp(self.ijp_cache.get((item["snippet"], item["line"])))
        else:
            self._set_ijp(self._offline_ijp(item))

    def step(self, delta):
        if self.bulk is not None:
            self._bulk_step(delta)
        elif self.items:
            self.index = (self.index + delta) % len(self.items)
            self.show_item()

    # ---------------------------------------------------------- explanation text

    def _clear_text(self):
        self.pending = ""
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled", height=1)
        if self.visible:
            self._place()  # shrink at once, or a long previous text leaves empty space

    def say(self, text):
        if self.mascot:
            self.pending += text
            self.mascot.set_state("talk")
        else:
            self._append(text)
        self._fit_text()

    def _append(self, text):
        self.text.configure(state="normal")
        self.text.insert("end", text)
        self.text.configure(state="disabled")

    def _speak_tick(self):
        if not self.pending:
            return
        size = QUICK_CHARS_PER_TICK if self._fast_text() else CHARS_PER_TICK
        chunk, self.pending = self.pending[:size], self.pending[size:]
        self._append(chunk)
        self._fit_text()
        if not self.pending and self.ai is None:
            self.mascot.set_state("wave")

    def finish_speaking(self):
        if self.pending:
            self._append(self.pending)
            self.pending = ""
            self._fit_text()
            if self.mascot and self.ai is None:
                self.mascot.set_state("wave")

    def _fit_text(self):
        self.root.update_idletasks()
        lines = self.text.count("1.0", "end", "displaylines")
        count = lines[0] if isinstance(lines, tuple) else (lines or 1)
        height = max(1, min(MAX_TEXT_LINES, count))
        if int(self.text.cget("height")) != height:
            self.text.configure(height=height)
            self._place()
        self.text.see("end")

    # ---------------------------------------------------------- Claude

    def _start_ai(self, item):
        self.ai_started = False
        self.ai_text = ""
        self.ai_key = (item["snippet"], item["line"])
        payload = json.dumps({"snippet": item["snippet"], "line": item["line"],
                              "options": item.get("options", []),
                              "context": item.get("context", ""),
                              "selected": item.get("selected", False),
                              "unsure": item.get("kind") == "gap" and item.get("suggest") in (None, "both"),
                              "kind": item.get("kind", ""), "instruction": item.get("instruction", ""),
                              "exercise": item.get("exercise", "")}).encode()
        self.ai = Child(self.root, ["czgram.ai"], self._on_ai_message, self._on_ai_exit, payload)
        if self.mascot and not self.pending:
            self.mascot.set_state("think")

    def _on_ai_message(self, msg):
        if "model" in msg:
            self.reported = msg["model"]
            self._update_speed()
        elif "tokens" in msg:
            self._show_tokens(msg["tokens"])
        elif "text" in msg:
            if not self.ai_started:
                # The first real words replace the offline rule.
                self.ai_started = True
                self._clear_text()
                # Its answer replaces the offline guess, so the two can't disagree on screen.
                self.hint.pack_forget()
                self._place()
            self.ai_text += msg["text"]
            self.say(msg["text"])
        elif "ijp" in msg:
            self.ijp_cache[self.ai_key] = msg["ijp"]
            self._set_ijp(msg["ijp"])
        elif "error" in msg:
            self._set_notice(msg["error"])
            self._place()
        elif msg.get("done"):
            self.ai_cache[self.ai_key] = self.ai_text

    def _offline_ijp(self, item):
        """Without the AI: the word to check, when the setting asks for it and the word is known."""
        mode = ijp.mode(self.cfg)
        if mode == "off" or (mode == "auto" and item.get("suggest") not in (None, "both")):
            return None
        snippet, suggest = item.get("snippet", ""), item.get("suggest")
        if item.get("kind") == "word" or item.get("selected"):
            return ijp.clean(snippet)
        if suggest and suggest != "both" and snippet.count("_") == 1:
            return ijp.clean(snippet.replace("_", suggest))
        return None

    def _set_ijp(self, word):
        self.ijp_word = word if ijp.mode(self.cfg) != "off" else None
        self.ijp_link.pack_forget()
        if self.ijp_word and self.text.winfo_manager():
            text = "Ověřit v IJP: %s" if self.cfg["language"] == "cs" else "Check in IJP: %s"
            self.ijp_link.configure(text="📖 " + text % self.ijp_word)
            self.ijp_link.pack(fill="x", padx=10, pady=(0, 4), after=self.text)
        if self.visible:
            self._place()

    def _open_ijp(self):
        # The user's own click opens the page in their browser; CzGram itself never fetches it.
        if self.ijp_word:
            import webbrowser
            webbrowser.open(ijp.url(self.ijp_word))

    def _show_tokens(self, tokens):
        from .usage import short
        text = "%s tokens" % short(tokens["this"])
        if tokens.get("today") is not None:
            text += " (%s today)" % short(tokens["today"])
        self._set_notice(" · ".join(x for x in (self.notice_base, text) if x))
        self._place()

    def _on_ai_exit(self):
        self.ai = None
        if self.mascot and not self.pending:
            self.mascot.set_state(self.mascot.rest)

    def _stop_ai(self):
        if self.ai is not None:
            self.ai.close()
            self.ai = None

    # ---------------------------------------------------------- window state

    def show(self):
        self._screen_cached = self._screen()
        self.visible = True
        self._place()
        previous = None
        if IS_WINDOWS:
            import ctypes
            ctypes.windll.user32.GetForegroundWindow.restype = ctypes.c_void_p
            previous = ctypes.windll.user32.GetForegroundWindow()
        self.root.deiconify()
        self.root.lift()
        if IS_WINDOWS:
            self._no_activate(previous)
        if self.mascot:
            self.mascot.start()

    def hide(self):
        self.visible = False
        if self.mascot:
            self.mascot.stop()
        self.root.withdraw()

    def dismiss(self):
        self._stop_watch()
        self._stop_ai()
        self.pending = ""
        self.hide()
        if self.cfg["low_ram"] and self.scan is None:
            self.quit()  # nothing stays in memory between presses

    def open_settings(self):
        if IS_WINDOWS:
            from .windows import spawn_detached
            spawn_detached(["-m", "czgram", "--config"], PKG_DIR)
            return
        subprocess.Popen([sys.executable, "-m", "czgram", "--config"], cwd=PKG_DIR,
                         start_new_session=True)

    def quit(self):
        # Whatever fails while stopping the helpers, the socket file goes and the window closes:
        # a file left behind would point the next PrintScreen at a bar that's gone.
        try:
            self._stop_watch()
            self._stop_ai()
            if self.scan is not None:
                self.scan.close()
        finally:
            try:
                if IS_WINDOWS:
                    self.srv.close()
            finally:
                try:
                    os.unlink(config.ui_socket())
                except OSError:
                    pass
                self.root.destroy()

    # ---------------------------------------------------------- commands from other processes

    def _no_activate(self, previous):
        """Showing the bar mustn't take focus from the exercise: the next press copies the
        selection with Ctrl+C, which has to reach the user's window, not this one.

        Tk creates the outer window when it's first shown, so the style is set here, and
        focus goes back to `previous` if showing took it."""
        import ctypes
        self.root.update_idletasks()
        try:
            hwnd = int(self.root.wm_frame(), 16)
        except (tk.TclError, ValueError):
            return
        u = ctypes.windll.user32
        u.GetForegroundWindow.restype = ctypes.c_void_p
        u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        get = getattr(u, "GetWindowLongPtrW", u.GetWindowLongW)
        put = getattr(u, "SetWindowLongPtrW", u.SetWindowLongW)
        get.restype = put.restype = ctypes.c_ssize_t
        get.argtypes = [ctypes.c_void_p, ctypes.c_int]
        put.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = -20, 0x08000000, 0x00000080
        put(hwnd, GWL_EXSTYLE, get(hwnd, GWL_EXSTYLE) | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        if previous and u.GetForegroundWindow() != previous:
            u.SetForegroundWindow(previous)

    def _listen_windows(self):
        from .windows import serve
        self.srv = serve(config.ui_socket())
        self.commands = queue.Queue()

        def accept():
            while True:
                try:
                    conn = self.srv.accept()
                except Exception:  # noqa: BLE001  a client without the key, or the listener closed
                    if getattr(self.srv, "_listener", None) is None:
                        return
                    continue
                try:
                    if conn.poll(0.5):
                        self.commands.put(conn.recv_bytes(32).decode("ascii", "ignore").strip())
                except (OSError, EOFError):
                    pass
                finally:
                    conn.close()

        threading.Thread(target=accept, daemon=True).start()
        self.root.after(POLL_MS, self._drain_commands)

    def _drain_commands(self):
        try:
            while True:
                self._run_command(self.commands.get_nowait())
        except queue.Empty:
            pass
        except tk.TclError:
            return  # the window is gone
        self.root.after(POLL_MS, self._drain_commands)

    def _listen(self):
        if IS_WINDOWS:
            return self._listen_windows()
        path = config.ui_socket()
        try:
            os.unlink(path)
        except OSError:
            pass
        self.srv = socket.socket(socket.AF_UNIX)
        old = os.umask(0o077)  # private from the moment it exists
        try:
            self.srv.bind(path)
        finally:
            os.umask(old)
        self.srv.listen(4)
        self.root.createfilehandler(self.srv.fileno(), tk.READABLE, self._on_command)

    def _on_command(self, _fd, _mask):
        conn, _ = self.srv.accept()
        conn.settimeout(0.5)
        try:
            cmd = conn.recv(32).decode("ascii", "ignore").strip()
        except OSError:
            cmd = ""
        finally:
            conn.close()
        self._run_command(cmd)

    def _run_command(self, cmd):
        if cmd == "scan":
            self.start_scan()
        elif cmd == "reload":
            self.cfg = config.load()
            self._update_speed()
        elif cmd == "quit":
            self.quit()


def _offline_answer(item):
    """What the offline rules say about an item, as one line."""
    if item.get("hint"):
        return item["hint"]
    return "%s: %s" % (item.get("title", ""), item.get("text", "").split("\n")[0])


def _log_error(kind, value, tb):
    """Tk callback errors go to bar-error.log in the private runtime folder as well as stderr,
    which pythonw (Windows) doesn't have. The traceback holds code locations, not screen text."""
    import traceback
    text = "".join(traceback.format_exception(kind, value, tb))
    if sys.stderr:
        sys.stderr.write(text)
    try:
        with open(os.path.join(config.runtime_dir(), "bar-error.log"), "a", encoding="utf-8") as f:
            f.write(text + "\n")
    except OSError:
        pass


def _shorten(text, limit=110):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def main(scan_now=True):
    bar = Bar()
    if scan_now:
        bar.root.after(10, bar.start_scan)
    bar.root.mainloop()
    return 0
