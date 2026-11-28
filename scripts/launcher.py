"""Desktop game library for Windows and Linux. Requires Python 3.10+ and Tk."""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk


WINDOWS = sys.platform == "win32"
SCRIPTS = Path(__file__).resolve().parent
REPO = SCRIPTS.parent
TITLE_EXE = "game_scarlett_master.exe"
EXE_TYPES = [("Windows executables", ("*.exe", "*.EXE"))]

BG = "#101218"
PANEL = "#191c26"
FIELD = "#141620"
LINE = "#343746"
FG = "#f5f3f7"
MUTED = "#b1b4c5"
ACCENT = "#ff9b8b"
INK = "#22151b"
FONT = "Segoe UI" if WINDOWS else "TkDefaultFont"


@dataclass(frozen=True)
class Launch:
    game: Path
    log: Path
    console: str
    build: str
    fps: int
    safe: bool
    ray_tracing: bool
    rebuild: bool
    overrides: dict[str, str]
    runtime: Path | None = None


def data_root() -> Path:
    if WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "VIctory-RDNA"
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return (data_home if data_home.is_absolute() else Path.home() / ".local/share") / "victory-rdna"


@contextmanager
def library_lock(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "launcher.lock").open("a+b") as lock:
        try:
            if WINDOWS:
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("Another Copperframe launcher is using this game library.") from error
        yield


def save_library(path: Path, games: list[Path]) -> None:
    atomic_write(path, json.dumps([str(game) for game in games], ensure_ascii=False, indent=2))


def atomic_write(path: Path, content: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def load_library(path: Path) -> list[Path]:
    if path.exists():
        games = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(games, list) or not all(isinstance(game, str) for game in games):
            raise ValueError(f"Invalid game library file: {path}")
        return [Path(game) for game in games]
    candidates = ((folder / TITLE_EXE).resolve() for folder in (REPO.parent, REPO, Path.cwd()))
    games = list(dict.fromkeys(game for game in candidates if game.is_file()))
    if games:
        save_library(path, games)
    return games


def game_name(game: Path) -> str:
    return game.stem


def log_path(folder: Path, game: Path, requested: str) -> Path:
    if requested:
        return (folder / Path(requested).expanduser()).resolve()
    name = re.sub(r"[^a-z0-9]+", "-", game_name(game).lower()).strip("-")[:50] or "victory"
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S-%f")
    return folder / f"{name}-{stamp}-{os.getpid()}.log"


def parse_overrides(text: str) -> dict[str, str]:
    overrides = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        key, equals, value = line.partition("=")
        key = key.strip().upper()
        if not equals or not re.fullmatch(r"VICTORY_[A-Z0-9_]+", key):
            raise ValueError("Use VICTORY_NAME=value for each environment override.")
        overrides[key] = value
    return overrides


def run_windows(session: Launch) -> int:
    # Send the options as data. A title path can contain spaces and apostrophes.
    payload = {
        "Exe": str(session.game), "Log": str(session.log), "Console": session.console,
        "Build": session.build, "Fps": session.fps, "Safe": session.safe,
        "RayTracing": session.ray_tracing, "Rebuild": session.rebuild,
        "More": session.overrides,
    }
    data = base64.b64encode(json.dumps(payload).encode()).decode()
    command = """
$ErrorActionPreference = 'Stop'
$job = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('PAYLOAD')) | ConvertFrom-Json
$params = @{}
foreach ($item in $job.PSObject.Properties) { $params[$item.Name] = $item.Value }
$params.More = @{}
foreach ($item in $job.More.PSObject.Properties) { $params.More[$item.Name] = $item.Value }
try {
    & './scripts/play-rdna.ps1' @params
    exit $LASTEXITCODE
} catch {
    Add-Content -LiteralPath $job.Log -Value ($_ | Out-String) -Encoding Unicode
    exit 1
}
""".replace("PAYLOAD", data)
    encoded = base64.b64encode(command.encode("utf-16le")).decode()
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW, check=False,
    ).returncode


def linux_runtime(session: Launch) -> Path:
    if session.runtime:
        candidates = [session.runtime]
    else:
        candidates = [
            REPO / "target" / session.build / "victory.exe",
            REPO / "target/x86_64-pc-windows-msvc" / session.build / "victory.exe",
        ]
    for binary in candidates:
        if binary.is_file():
            return binary
    raise FileNotFoundError(
        f"No Windows {session.build} build found. Build victory.exe on Windows and copy it here, "
        "or select it under Advanced."
    )


def run_linux(session: Launch) -> int:
    runtime = linux_runtime(session)
    wine = shutil.which("wine")
    winepath = shutil.which("winepath")
    if not wine or not winepath:
        raise FileNotFoundError("Install Wine with both wine and winepath on PATH.")

    preset = json.loads((SCRIPTS / "rdna-preset.json").read_text(encoding="utf-8"))
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("VICTORY_") or k in preset["keep"]}
    env.update(preset["base"])
    env.update(preset["safe" if session.safe else "fast"])
    if session.ray_tracing:
        env["VICTORY_BVH_BUILDER"] = "1"
    if session.fps:
        env["VICTORY_FRAME_INTERVAL_MS"] = str(round(1000 / session.fps, 3))
    env.update(session.overrides)

    with session.log.open("wb") as log:
        mode = "SAFE" if session.safe else "RDNA3 FAST"
        header = (
            f"Launching Copperframe through Wine [{mode} | {session.console} | {session.build}]\n"
            f"  Binary : {runtime}\n  Game   : {session.game}\n  Log    : {session.log}\n"
        )
        log.write(header.encode("utf-8"))
        log.flush()

        def windows_path(path: str | Path) -> str:
            result = subprocess.run(
                [winepath, "-w", str(path)], cwd=session.game.parent, env=env,
                stdout=subprocess.PIPE, stderr=log, timeout=60, check=True,
            )
            converted = os.fsdecode(result.stdout.rstrip(b"\r\n"))
            if not converted:
                raise RuntimeError(f"Wine could not map this path: {path}")
            return converted

        for key in preset["keep"]:
            value = env.get(key, "")
            if value.startswith("/"):
                env[key] = windows_path(value)
        executable = windows_path(session.game)
        code = subprocess.run(
            [wine, str(runtime), "run", "--console", session.console, "--execute", executable],
            cwd=session.game.parent, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            check=False,
        ).returncode
        log.write(f"Copperframe exited with code {code}.\n".encode())
        return code


def run_session(session: Launch, results: queue.Queue) -> None:
    try:
        code = run_windows(session) if WINDOWS else run_linux(session)
        if code and session.log.stat().st_size == 0:
            raise RuntimeError(f"The launch process exited with code {code} before writing a log.")
        results.put((code, ""))
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        message = str(error)
        try:
            with session.log.open("rb") as file:
                unicode_log = file.read(2) == b"\xff\xfe"
            with session.log.open("a", encoding="utf-16" if unicode_log else "utf-8") as file:
                file.write(f"{error}\n")
        except OSError as log_error:
            message = f"{error}\nCould not update the log: {log_error}"
        results.put((1, message))


def label(parent, text="", size=11, color=FG, bold=False, **options):
    return tk.Label(
        parent, text=text, bg=parent.cget("bg"), fg=color, anchor="w",
        font=(FONT, size, "bold" if bold else "normal"), **options,
    )


def button(parent, text, command, primary=False):
    return tk.Button(
        parent, text=text, command=command, bg=ACCENT if primary else "#272a38",
        fg=INK if primary else FG, activebackground="#ffb2a6" if primary else "#383545",
        activeforeground=INK if primary else FG, disabledforeground="#676878",
        borderwidth=0, highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT,
        padx=13, pady=7, cursor="hand2", font=(FONT, 10, "bold" if primary else "normal"),
    )


def entry(parent, variable, width=25):
    return tk.Entry(
        parent, textvariable=variable, width=width, bg=FIELD, fg=FG, insertbackground=FG,
        relief="flat", highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT,
    )


PAD_SOURCES = {
    "Automatic (PlayStation first)": "auto",
    "PlayStation (DualShock 4 / DualSense)": "dualshock",
    "XInput (Xbox)": "xinput",
    "Keyboard only": "keyboard",
}
PAD_TARGETS = ("Menu", "View", "A", "B", "X", "Y", "D-pad Up", "D-pad Down",
               "D-pad Left", "D-pad Right", "LB", "RB", "Left stick click", "Right stick click")
PAD_BUTTONS = ("Options / Menu", "Share / View", "Cross / A", "Circle / B", "Square / X",
               "Triangle / Y", *PAD_TARGETS[6:10], "L1 / LB", "R1 / RB",
               "L3 / Left stick", "R3 / Right stick", "Unbound")


class ControllerSettings:
    def __init__(self, parent, profile: Path, build: str):
        self.profile = profile
        self.window = tk.Toplevel(parent, bg=PANEL, padx=16, pady=14)
        self.window.title("Controllers · Copperframe")
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.source = tk.StringVar(self.window)
        self.deadzone = tk.DoubleVar(self.window)
        self.flags = {name: tk.BooleanVar(self.window) for name in
                      ("swap_sticks", "invert_left_y", "invert_right_y")}
        self.bindings = [tk.StringVar(self.window) for _ in PAD_TARGETS]
        self.message = tk.StringVar(self.window)
        self.devices = tk.StringVar(self.window, value="Checking connected controllers…")
        self.pressed = tk.StringVar(self.window, value="Buttons  —")
        self.samples = queue.Queue(maxsize=1)
        self.process = None
        self.capture = None
        self.last_pad = None
        self.timer = None
        self.defaults()
        try:
            options = dict(line.split("=", 1) for line in profile.read_text(encoding="utf-8").splitlines() if "=" in line)
            self.source.set(next(name for name, code in PAD_SOURCES.items()
                                 if code == options.get("source", "auto")))
            values = [int(value) for value in options.get("buttons", "").split(",") if value]
            if len(values) == len(self.bindings) and all(0 <= value < len(PAD_BUTTONS) for value in values):
                for binding, value in zip(self.bindings, values):
                    binding.set(PAD_BUTTONS[value])
            deadzone = float(options.get("deadzone", 0))
            if 0 <= deadzone <= 0.5:
                self.deadzone.set(deadzone * 100)
            for name, flag in self.flags.items():
                flag.set(options.get(name) == "1")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, StopIteration) as error:
            self.message.set(f"Could not load controller settings: {error}")

        book = ttk.Notebook(self.window)
        book.pack(fill="both", expand=True)
        device = tk.Frame(book, bg=PANEL, padx=12, pady=10)
        bindings = tk.Frame(book, bg=PANEL, padx=12, pady=10)
        book.add(device, text="Controller")
        book.add(bindings, text="Bindings")
        label(device, "Input source", bold=True).pack(anchor="w")
        ttk.Combobox(device, state="readonly", style="RDNA.TCombobox", textvariable=self.source,
                     values=tuple(PAD_SOURCES)).pack(fill="x", pady=(4, 9))
        label(device, textvariable=self.devices, color=MUTED, wraplength=540).pack(anchor="w")
        label(device, textvariable=self.pressed, wraplength=540, justify="left").pack(anchor="w", pady=(6, 4))
        axes = tk.Frame(device, bg=PANEL)
        axes.pack(fill="x")
        self.axes = []
        for index, name in enumerate(("Left X", "Left Y", "Right X", "Right Y", "L2 / LT", "R2 / RT")):
            column, row = divmod(index, 3)
            label(axes, name).grid(row=row, column=column * 2, sticky="w", padx=(0, 7))
            meter = ttk.Progressbar(axes, length=125)
            meter.grid(row=row, column=column * 2 + 1, sticky="ew", padx=(0, 14))
            axes.columnconfigure(column * 2 + 1, weight=1)
            self.axes.append(meter)
        label(device, "Stick deadzone (%)", bold=True).pack(anchor="w", pady=(10, 0))
        tk.Scale(device, from_=0, to=50, orient="horizontal", variable=self.deadzone, bg=PANEL,
                 fg=FG, troughcolor=FIELD, highlightthickness=0).pack(fill="x")
        for name, text in (("swap_sticks", "Swap left and right sticks"),
                           ("invert_left_y", "Invert left stick Y"), ("invert_right_y", "Invert right stick Y")):
            tk.Checkbutton(device, text=text, variable=self.flags[name], bg=PANEL, fg=FG,
                           selectcolor=FIELD, activebackground=PANEL, activeforeground=FG).pack(anchor="w")

        for index, target in enumerate(PAD_TARGETS):
            column, row = divmod(index, 7)
            cell = tk.Frame(bindings, bg=PANEL)
            cell.grid(row=row, column=column, sticky="ew", pady=4, padx=(0, 10))
            label(cell, target, size=10, bold=True).pack(anchor="w")
            ttk.Combobox(cell, state="readonly", style="RDNA.TCombobox", width=18,
                         values=PAD_BUTTONS, textvariable=self.bindings[index]).pack(side="left", fill="x", expand=True)
            button(cell, "Bind", lambda i=index: self.start_capture(i)).pack(side="left", padx=(4, 0))
        bindings.columnconfigure((0, 1), weight=1)

        label(self.window, textvariable=self.message, color=MUTED, wraplength=540).pack(fill="x", pady=5)
        footer = tk.Frame(self.window, bg=PANEL)
        footer.pack(fill="x")
        button(footer, "Restore defaults", self.defaults).pack(side="left")
        button(footer, "Save", self.save, primary=True).pack(side="right")
        button(footer, "Close", self.close).pack(side="right", padx=6)
        binary = REPO / "target" / build / "victory.exe"
        try:
            self.process = subprocess.Popen(
                [str(binary), "controllers", "--watch"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            threading.Thread(target=self.read_inputs, args=(self.process,), daemon=True).start()
            self.refresh_input()
        except OSError:
            self.devices.set("Live testing requires a rebuilt Copperframe executable.")

    def defaults(self):
        self.source.set(next(iter(PAD_SOURCES)))
        self.deadzone.set(0)
        for flag in self.flags.values():
            flag.set(False)
        for binding, value in zip(self.bindings, PAD_BUTTONS):
            binding.set(value)
        self.capture = None
        self.message.set("Saved changes apply the next time a game starts.")

    def read_inputs(self, process):
        with process.stdout as output:
            for line in output:
                try:
                    states = []
                    for state in filter(None, line.strip().split("|")):
                        source, slot, mask, *values = state.split(",")
                        if source not in ("dualshock", "xinput") or len(values) != 6:
                            raise ValueError("Invalid controller reading")
                        states.append((source, int(slot), int(mask), tuple(map(float, values))))
                except ValueError:
                    continue
                try:
                    self.samples.get_nowait()
                except queue.Empty:
                    pass
                self.samples.put_nowait(states)

    def start_capture(self, index):
        if self.last_pad is None:
            self.message.set("Connect a controller and select its input source first.")
            return
        self.capture = index
        self.message.set(f"Press the controller button for {PAD_TARGETS[index]}.")

    def refresh_input(self):
        try:
            states = self.samples.get_nowait()
        except queue.Empty:
            states = None
        if states is not None:
            names = {"dualshock": "PlayStation", "xinput": "XInput"}
            connected = ", ".join(f"{names[source]} {slot + 1}" for source, slot, _, _ in states)
            self.devices.set(f"Connected  {connected}" if connected else "No gamepad detected")
            source = PAD_SOURCES[self.source.get()]
            if source == "auto":
                source = "dualshock" if any(state[0] == "dualshock" for state in states) else "xinput"
            current = next((state for state in states if state[0] == source), None)
            if current is None:
                self.pressed.set("Buttons  —")
                for axis in self.axes:
                    axis.configure(value=0)
                self.capture = None
            else:
                _, _, mask, values = current
                pressed = [name for index, name in enumerate(PAD_BUTTONS[:-1]) if mask & (1 << index)]
                self.pressed.set(f"Buttons  {', '.join(pressed) if pressed else '—'}")
                for index, (axis, value) in enumerate(zip(self.axes, values)):
                    axis.configure(value=(value + 1) * 50 if index < 4 else value * 100)
                if self.capture is not None and self.last_pad is not None and self.last_pad[:2] == current[:2]:
                    new = mask & ~self.last_pad[2]
                    if new:
                        self.bindings[self.capture].set(PAD_BUTTONS[(new & -new).bit_length() - 1])
                        self.capture = None
                        self.message.set("Binding set. Save to apply it the next time a game starts.")
            self.last_pad = current
        if self.process.poll() is None:
            self.timer = self.window.after(35, self.refresh_input)
        else:
            self.devices.set("Live testing requires a rebuilt Copperframe executable.")

    def save(self):
        values = {
            "source": PAD_SOURCES[self.source.get()],
            "buttons": ",".join(str(PAD_BUTTONS.index(binding.get())) for binding in self.bindings),
            "deadzone": f"{self.deadzone.get() / 100:.2f}",
            **{name: int(flag.get()) for name, flag in self.flags.items()},
        }
        try:
            self.profile.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(self.profile, "".join(f"{key}={value}\n" for key, value in values.items()))
        except OSError as error:
            self.message.set(f"Could not save controller settings: {error}")
            return
        self.message.set("Saved. These settings apply the next time a game starts.")

    def close(self):
        if self.timer is not None:
            self.window.after_cancel(self.timer)
        if self.process is not None:
            self.process.terminate()
        self.window.destroy()


class Launcher:
    def __init__(self, root: tk.Tk, folder: Path):
        self.root = root
        self.library = folder / "games.json"
        self.controller_profile = Path(os.environ.get("VICTORY_CONTROLLER_CONFIG") or folder / "controller.ini").expanduser().resolve()
        self.controller_settings = None
        self.logs = folder / "logs"
        self.games = load_library(self.library)
        self.results = queue.Queue()
        self.busy = False
        self.last_log: Path | None = None
        self.console = tk.StringVar(value="series-x")
        self.build = tk.StringVar(value="Release")
        self.fps = tk.StringVar(value="0")
        self.safe = tk.BooleanVar()
        self.ray_tracing = tk.BooleanVar()
        self.rebuild = tk.BooleanVar()
        self.requested_log = tk.StringVar()
        self.runtime = tk.StringVar()
        self.advanced_open = False
        self.make_window()
        self.refresh_games(0)
        self.status("Session logs are saved locally.")

    def make_window(self):
        root = self.root
        root.title("Copperframe")
        self.icon = tk.PhotoImage(master=root, width=32, height=32)
        self.icon.put(BG, to=(0, 0, 32, 32))
        self.icon.put(ACCENT, to=(6, 6, 26, 10))
        self.icon.put(ACCENT, to=(6, 10, 10, 26))
        self.icon.put(ACCENT, to=(10, 22, 26, 26))
        self.icon.put("#eac87d", to=(16, 14, 25, 18))
        root.iconphoto(True, self.icon)
        width = min(990, root.winfo_screenwidth() - 70)
        height = min(720, root.winfo_screenheight() - 105)
        root.geometry(f"{width}x{height}")
        root.minsize(min(width, 770), min(height, 600))
        root.configure(bg=BG, padx=20, pady=18)
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("RDNA.TCombobox", padding=4, arrowsize=13, arrowcolor=FG, bordercolor=LINE)
        style.map("RDNA.TCombobox", foreground=[("readonly", FG)],
                  fieldbackground=[("readonly", FIELD)], background=[("readonly", "#272a38")])
        root.option_add("*TCombobox*Listbox.background", FIELD)
        root.option_add("*TCombobox*Listbox.foreground", FG)
        root.option_add("*TCombobox*Listbox.selectBackground", "#543547")
        root.grid_columnconfigure(1, weight=1)
        root.grid_rowconfigure(1, weight=1)
        hero = tk.Frame(root, bg="#352536", padx=18, pady=12)
        hero.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 14))
        if WINDOWS:
            button(hero, "Controllers…", self.open_controllers).pack(side="right")
        label(hero, "Copperframe", size=28, color=ACCENT, bold=True).pack(fill="x")
        platform = "Windows" if WINDOWS else "Linux · Wine"
        label(hero, f"Xbox Series game launcher  ·  {platform}", color="#ead4db").pack(fill="x")

        library = tk.Frame(root, bg=PANEL, padx=13, pady=13, width=250, highlightthickness=1, highlightbackground=LINE)
        library.grid(row=1, column=0, sticky="ns", padx=(0, 13))
        library.pack_propagate(False)
        label(library, "Game library", size=15, bold=True).pack(fill="x", pady=(0, 8))
        button(library, "Add game…", self.add_game).pack(fill="x", pady=(0, 10))
        self.remove = button(library, "Remove from library", self.remove_game)
        self.remove.pack(side="bottom", anchor="w", pady=(8, 0))
        self.empty = label(library, "Add a game executable to get started.", color=MUTED, wraplength=210, justify="left")
        self.game_list = tk.Listbox(
            library, bg=PANEL, fg=FG, selectbackground="#543547", selectforeground=FG, activestyle="none",
            exportselection=False, relief="flat", borderwidth=0,
            highlightthickness=1, highlightbackground=PANEL, highlightcolor=ACCENT, font=(FONT, 11),
        )
        self.game_list.bind("<<ListboxSelect>>", lambda _event: self.selection_changed())
        self.game_list.bind("<Double-Button-1>", self.play_selected)
        self.game_list.bind("<Return>", self.play_selected)

        details = tk.Frame(root, bg=PANEL, padx=15, pady=12, highlightthickness=1, highlightbackground=LINE)
        details.grid(row=1, column=1, sticky="nsew")
        self.title = label(details, size=20, bold=True)
        self.title.pack(fill="x")
        self.path = label(details, color=MUTED, size=9)
        self.path.pack(fill="x", pady=(1, 8))
        self.caption_path = ""
        self.path.bind("<Configure>", lambda _event: self.fit_path())

        scroll_area = tk.Frame(details, bg=PANEL)
        scroll_area.pack(fill="both", expand=True)
        canvas = tk.Canvas(scroll_area, bg=PANEL, highlightthickness=0)
        scrollbar = ttk.Scrollbar(scroll_area, orient="vertical", command=canvas.yview)

        def scroll_changed(first, last):
            scrollbar.set(first, last)
            fits = float(first) == 0 and float(last) == 1
            if fits:
                scrollbar.pack_forget()
            elif not scrollbar.winfo_manager():
                scrollbar.pack(side="right", fill="y", before=canvas)

        canvas.configure(yscrollcommand=scroll_changed)
        canvas.pack(side="left", fill="both", expand=True)
        details = tk.Frame(canvas, bg=PANEL)
        settings_window = canvas.create_window(0, 0, anchor="nw", window=details)
        details.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(settings_window, width=event.width))

        controls = tk.Frame(details, bg=PANEL)
        controls.pack(fill="x")
        controls.grid_columnconfigure((0, 1), weight=1, uniform="settings")
        profile = tk.Frame(controls, bg=FIELD, padx=10, pady=8)
        profile.grid(row=0, columnspan=2, sticky="ew", pady=(0, 8))
        label(profile, "Console profile", bold=True).pack(fill="x", pady=(0, 4))
        for name, value in (("Xbox Series X", "series-x"), ("Xbox Series S", "series-s")):
            tk.Radiobutton(
                profile, text=name, value=value, variable=self.console, indicatoron=False, bg="#262734",
                fg=FG, selectcolor="#57394b", activebackground="#3d3646", activeforeground=FG,
                relief="flat", offrelief="flat", borderwidth=0, padx=10, pady=5, highlightcolor=ACCENT,
            ).pack(side="left", padx=(0, 8))

        pacing = tk.Frame(controls, bg=PANEL)
        pacing.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        label(pacing, "FPS target", bold=True).pack(fill="x")
        entry(pacing, self.fps).pack(fill="x", ipady=4, pady=(3, 1))
        label(pacing, "0 uses the title's frame pacing", size=9, color=MUTED).pack(fill="x")
        build = tk.Frame(controls, bg=PANEL)
        build.grid(row=1, column=1, sticky="new")
        label(build, "Build profile", bold=True).pack(fill="x")
        ttk.Combobox(
            build, textvariable=self.build, values=("Release", "Diagnostics"), state="readonly", style="RDNA.TCombobox",
        ).pack(fill="x", pady=(3, 0))

        toggles = tk.Frame(controls, bg=PANEL)
        toggles.grid(row=2, columnspan=2, sticky="ew", pady=(5, 3))
        choices = [("Safe mode", self.safe), ("Ray tracing", self.ray_tracing)]
        if WINDOWS:
            choices.append(("Rebuild before play", self.rebuild))
        for text, value in choices:
            tk.Checkbutton(
                toggles, text=text, variable=value, bg=PANEL, fg=FG, selectcolor=FIELD,
                activebackground=PANEL, activeforeground=FG, highlightcolor=ACCENT,
            ).pack(side="left", padx=(0, 9))

        logs = tk.Frame(details, bg=PANEL)
        logs.pack(fill="x", pady=(4, 4))
        label(logs, "Log file", bold=True).pack(fill="x", pady=(0, 3))
        button(logs, "Browse…", self.browse_log).pack(side="right", padx=(6, 0))
        entry(logs, self.requested_log).pack(fill="x", ipady=5)
        label(details, "Leave blank for a fresh timestamped log.", color=MUTED, size=9).pack(fill="x")

        self.advanced_button = button(details, "Advanced  +", self.toggle_advanced)
        self.advanced_button.pack(anchor="w", pady=(6, 0))
        self.advanced = tk.Frame(details, bg=PANEL)
        if not WINDOWS:
            label(self.advanced, "Windows runtime (.exe)", bold=True).pack(fill="x", pady=(4, 3))
            file_row = tk.Frame(self.advanced, bg=PANEL)
            file_row.pack(fill="x")
            button(file_row, "Browse…", self.browse_runtime).pack(side="right", padx=(6, 0))
            entry(file_row, self.runtime).pack(fill="x", ipady=5)
        label(self.advanced, "Environment overrides · one VICTORY_NAME=value per line", color=MUTED, size=9).pack(fill="x", pady=(4, 2))
        self.overrides = tk.Text(
            self.advanced, height=2, bg=FIELD, fg=FG, insertbackground=FG, relief="flat",
            highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT, wrap="none", font="TkFixedFont",
        )
        self.overrides.pack(fill="x")

        footer = tk.Frame(root, bg=BG)
        footer.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        actions = tk.Frame(footer, bg=BG)
        actions.pack(side="right")
        self.status_label = label(footer, color=MUTED, size=10, wraplength=400, justify="left")
        self.status_label.pack(side="left", fill="x", expand=True, padx=(1, 9))
        button(actions, "Logs folder", lambda: self.open_path(self.logs)).pack(side="left", padx=(0, 6))
        self.open_log = button(actions, "Open last log", lambda: self.open_path(self.last_log))
        self.open_log.config(state="disabled")
        self.open_log.pack(side="left", padx=(0, 8))
        self.play = button(actions, "Play", self.play_selected, primary=True)
        self.play.config(width=8)
        self.play.pack(side="left")

    def status(self, text: str, error=False):
        self.status_label.configure(text=text, fg=ACCENT if error else MUTED)

    def refresh_games(self, index):
        self.game_list.delete(0, "end")
        if self.games:
            self.empty.pack_forget()
            self.game_list.pack(fill="both", expand=True)
            for game in self.games:
                self.game_list.insert("end", f"  {game_name(game)}")
            self.game_list.selection_set(index)
            self.game_list.see(index)
        else:
            self.game_list.pack_forget()
            self.empty.pack(fill="x")
        self.selection_changed()

    def selected(self):
        indexes = self.game_list.curselection()
        return (indexes[0], self.games[indexes[0]]) if indexes else (None, None)

    def selection_changed(self):
        _, game = self.selected()
        self.title.configure(text=game_name(game) if game else "Select a game")
        self.caption_path = str(game) if game else ""
        self.fit_path()
        self.remove.configure(state="normal" if game else "disabled")
        self.play.configure(state="normal" if game and not self.busy else "disabled")

    def fit_path(self):
        text = self.caption_path
        # Keep the executable visible when its full folder path is too wide.
        width = self.path.winfo_width()
        font = self.path.cget("font")
        if width > 1 and self.path.tk.call("font", "measure", font, text) > width:
            while text and self.path.tk.call("font", "measure", font, "…" + text) > width:
                text = text[1:]
            text = "…" + text
        self.path.configure(text=text)

    def add_game(self):
        picked = filedialog.askopenfilename(parent=self.root, title="Select an Xbox Series game executable", filetypes=EXE_TYPES)
        if not picked:
            return
        game = Path(picked).resolve()
        if game in self.games:
            self.refresh_games(self.games.index(game))
            self.status("This game is already in your library.")
            return
        try:
            updated = [*self.games, game]
            save_library(self.library, updated)
        except OSError as error:
            self.status(str(error), error=True)
            return
        self.games = updated
        self.refresh_games(len(self.games) - 1)
        self.status("Game saved to your library.")

    def remove_game(self):
        index, game = self.selected()
        if game is None:
            return
        updated = self.games[:index] + self.games[index + 1:]
        try:
            save_library(self.library, updated)
        except OSError as error:
            self.status(str(error), error=True)
            return
        self.games = updated
        self.refresh_games(min(index, len(updated) - 1))
        self.status("Game removed from your library.")

    def toggle_advanced(self):
        self.advanced_open = not self.advanced_open
        self.advanced_button.configure(text="Advanced  −" if self.advanced_open else "Advanced  +")
        if self.advanced_open:
            self.advanced.pack(fill="x")
        else:
            self.advanced.pack_forget()

    def browse_log(self):
        try:
            self.logs.mkdir(parents=True, exist_ok=True)
            picked = filedialog.asksaveasfilename(
                parent=self.root, title="Choose a new session log", initialdir=self.logs,
                defaultextension=".log", filetypes=[("Log files", "*.log"), ("All files", "*")], confirmoverwrite=False,
            )
            if picked:
                self.requested_log.set(picked)
        except OSError as error:
            self.status(str(error), error=True)

    def browse_runtime(self):
        picked = filedialog.askopenfilename(parent=self.root, title="Select a Windows build of victory.exe", filetypes=EXE_TYPES)
        if picked:
            self.runtime.set(picked)

    def open_controllers(self):
        if self.controller_settings is not None and self.controller_settings.window.winfo_exists():
            self.controller_settings.window.lift()
            return
        build = "release" if self.build.get() == "Release" else "diag"
        self.controller_settings = ControllerSettings(self.root, self.controller_profile, build)

    def open_path(self, path: Path | None):
        if path is None:
            return
        try:
            if path == self.logs:
                path.mkdir(parents=True, exist_ok=True)
            if WINDOWS:
                os.startfile(path)
            else:
                subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as error:
            self.status(str(error), error=True)

    def play_selected(self, _event=None):
        _, game = self.selected()
        if self.busy or game is None:
            return
        try:
            if not game.is_file():
                raise FileNotFoundError("The game executable is missing. Add it from its current location.")
            fps_text = self.fps.get().strip()
            if fps_text and (not fps_text.isdecimal() or len(fps_text) > 9):
                raise ValueError("Enter a whole FPS target of 0 or higher.")
            log = log_path(self.logs, game, self.requested_log.get().strip())
            runtime = self.runtime.get().strip()
            overrides = parse_overrides(self.overrides.get("1.0", "end"))
            if WINDOWS:
                overrides.setdefault("VICTORY_CONTROLLER_CONFIG", str(self.controller_profile))
            session = Launch(
                game=game, log=log, console=self.console.get(),
                build="release" if self.build.get() == "Release" else "diag", fps=int(fps_text or "0"),
                safe=self.safe.get(), ray_tracing=self.ray_tracing.get(), rebuild=self.rebuild.get(),
                overrides=overrides,
                runtime=Path(runtime).expanduser().resolve() if runtime else None,
            )
            log.parent.mkdir(parents=True, exist_ok=True)
            try:
                log.touch(exist_ok=False)
            except FileExistsError:
                raise ValueError("That log already exists. Choose a new name or clear the field.") from None
        except (OSError, ValueError) as error:
            self.status(str(error), error=True)
            return

        self.busy = True
        self.last_log = log
        self.open_log.configure(state="normal")
        self.requested_log.set("")
        self.selection_changed()
        self.status(f"Session started. {log.name}")
        threading.Thread(target=run_session, args=(session, self.results), daemon=True).start()
        self.root.after(250, self.poll_session)

    def poll_session(self):
        try:
            code, error = self.results.get_nowait()
        except queue.Empty:
            self.root.after(250, self.poll_session)
            return
        self.busy = False
        self.selection_changed()
        if error:
            self.status(error, error=True)
        elif code:
            self.status(f"Session exited with code {code}. Open the log for details.", error=True)
        else:
            self.status("Session ended. The log is ready.")


def main() -> int:
    try:
        root = tk.Tk()
    except tk.TclError as error:
        print(f"Copperframe could not open a desktop window: {error}", file=sys.stderr)
        return 1
    root.withdraw()
    try:
        folder = data_root()
        with library_lock(folder):
            Launcher(root, folder)
            root.deiconify()
            root.mainloop()
    except (OSError, ValueError, RuntimeError) as error:
        messagebox.showerror("Copperframe", str(error), parent=root)
        root.destroy()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
