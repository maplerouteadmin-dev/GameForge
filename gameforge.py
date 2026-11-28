"""GameForge — a cautious local GitHub-to-game build assistant for Windows.

This MVP never uploads source code or silently executes a repository's scripts.
It clones locally, shows the exact detected build command, and asks for approval.
"""
from __future__ import annotations

import json
import csv
import configparser
import webbrowser
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import statistics
import sys
import uuid
import tempfile
from datetime import datetime
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk


@dataclass
class BuildPlan:
    engine: str
    commands: list[list[str]]
    executable_hints: list[str]
    note: str = ""


def repository_name(url: str) -> str:
    cleaned = url.rstrip("/")
    name = cleaned.rsplit("/", 1)[-1].removesuffix(".git")
    return re.sub(r"[^A-Za-z0-9._-]", "-", name) or "game"


def find_first(root: Path, names: list[str]) -> Path | None:
    for name in names:
        matches = list(root.rglob(name))
        if matches:
            return matches[0]
    return None


def detect_project(root: Path) -> BuildPlan:
    """Return a conservative plan; detected commands are always shown before use."""
    if (root / "Cargo.toml").is_file():
        command = ["cargo", "build", "--release"]
        if (root / "Cargo.lock").is_file():
            command.append("--locked")
        if (root / ".victory-root").exists() and (root / "apps/victory/Cargo.toml").is_file():
            return BuildPlan("VIctory", [command + ["-p", "victory"]], ["target/release/victory.exe"], "Requires Rust and Visual Studio C++ Build Tools. Select your original game folder before saving.")
        return BuildPlan("Rust / Cargo", [command], ["target/release/*.exe"], "Requires the project's Rust toolchain.")
    if (root / "project.godot").exists():
        return BuildPlan(
            "Godot",
            [["godot", "--headless", "--path", str(root), "--export-release", "Windows Desktop", str(root / "build" / "game.exe")]],
            ["build/game.exe", "*.exe"],
            "Requires Godot in PATH and a Windows Desktop export preset.",
        )
    uproject = find_first(root, ["*.uproject"])
    if uproject:
        return BuildPlan(
            "Unreal Engine",
            [], ["Binaries/Win64/*.exe"],
            "Unreal projects need an engine-specific BuildCookRun command. Open the project in Unreal or add a custom command below.",
        )
    if (root / "Assets").is_dir() and (root / "ProjectSettings").is_dir():
        return BuildPlan(
            "Unity",
            [], ["Build/*.exe", "build/*.exe", "*.exe"],
            "Unity builds need the matching Unity Editor and a project build method. Add its batch-mode command below.",
        )
    package = root / "package.json"
    if package.exists():
        try:
            data = json.loads(package.read_text(encoding="utf-8"))
            scripts = data.get("scripts", {})
        except (OSError, json.JSONDecodeError):
            scripts = {}
        commands = [["npm", "install"]]
        if "build" in scripts:
            commands.append(["npm", "run", "build"])
        return BuildPlan("Node / Electron", commands, ["dist/*.exe", "release/*.exe", "*.exe"], "Runs the repository's npm scripts after approval.")
    if (root / "Makefile").exists() or (root / "makefile").exists():
        return BuildPlan("Makefile project", [["make"]], ["*.exe"], "Requires a make implementation in PATH.")
    solutions = list(root.glob("*.sln"))
    if solutions:
        return BuildPlan("Visual Studio solution", [["msbuild", str(solutions[0]), "/p:Configuration=Release"]], ["bin/Release/*.exe", "*.exe"], "Requires Visual Studio Build Tools.")
    return BuildPlan("Unknown", [], ["*.exe"], "No supported build definition was detected. Add a command manually, or point the shortcut at an existing executable.")


def parse_command(text: str) -> list[str]:
    # Windows-friendly enough for a reviewed MVP; shell execution is intentionally avoided.
    import shlex
    return shlex.split(text, posix=False)


def read_frame_times(path):
    """Aggregate a single frame stream, weighting FPS by total elapsed time."""
    with open(path, newline="", encoding="utf-8-sig") as file:
        rows = csv.DictReader(file)
        columns = rows.fieldnames or []
        field = next((c for c in ("FrameTimeMs", "MsBetweenPresents") if c in columns), None)
        if field is None:
            raise ValueError("Include a FrameTimeMs or MsBetweenPresents column in milliseconds.")
        stream = None
        count = 0
        total = 0.0
        for row in rows:
            identity = tuple(row.get(key) for key in ("Application", "ProcessID", "SwapChainAddress"))
            if stream is not None and identity != stream:
                raise ValueError("Select a capture containing a single game process and swap chain.")
            stream = identity
            raw = (row.get(field) or "").strip()
            if raw in ("", "NA", "N/A"): continue
            duration = float(raw)
            if not math.isfinite(duration) or duration < 0:
                raise ValueError(f"Invalid frame duration on line {rows.line_num}.")
            if duration == 0: continue
            total += duration
            count += 1
        if not count:
            raise ValueError("The capture contains no positive frame intervals.")
        return 1000 * count / total, total / count


class GameForge(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("GameForge")
        self.iconbitmap(default=str(Path(__file__).with_name("GameForge.ico")))
        self.geometry("820x690")
        self.minsize(720, 600)
        self.events: queue.Queue[tuple[str, str]] = queue.Queue()
        self.repo_dir: Path | None = None
        self.plan: BuildPlan | None = None
        self.running = False
        self.index = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "GameForge" / "builds.json"
        self.timing_file = self.index.with_name("build-times.json")
        try:
            self.timings = json.loads(self.timing_file.read_text("utf-8"))
        except (OSError, ValueError):
            self.timings = {}
        self.completed_checkout = None
        self.estimate = None
        self.bind_class("TEntry", "<Button-3>", self.field_menu, add="+")
        self.builds = json.loads(self.index.read_text("utf-8")) if self.index.exists() else {}
        # The ten playthrough slots belong to no build: every build launches into the same slot folders.
        self.slots_file = self.index.with_name("slots.json")
        self.shared = self.load_slots()
        self._ui()
        self.after(100, self._drain_events)

    def field_menu(self, event):
        entry = event.widget
        entry.focus_set()
        if hasattr(self, "_field_menu"):
            self._field_menu.destroy()
        menu = self._field_menu = tk.Menu(self, tearoff=False)
        for action in ("Cut", "Copy", "Paste"):
            selection = bool(entry.tag_ranges("sel")) if isinstance(entry, tk.Text) else entry.selection_present()
            enabled = selection if action != "Paste" else True
            menu.add_command(label=action, state="normal" if enabled else "disabled",
                             command=lambda name=action: entry.event_generate(f"<<{name}>>"))
        menu.add_separator()
        menu.add_command(label="Select all", command=lambda: entry.event_generate("<<SelectAll>>"))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def _ui(self) -> None:
        pad = {"padx": 14, "pady": 6}
        header = ttk.Label(self, text="GameForge", font=("Segoe UI", 22, "bold"))
        header.pack(anchor="w", padx=14, pady=(14, 0))
        ttk.Label(self, text="Build an open-source game locally from a GitHub repository. You review every build command first.").pack(anchor="w", padx=14, pady=(0, 12))
        form = ttk.Frame(self)
        form.pack(fill="x")
        ttk.Label(form, text="GitHub repository URL").grid(row=0, column=0, sticky="w", **pad)
        self.url = tk.StringVar()
        ttk.Entry(form, textvariable=self.url).grid(row=0, column=1, sticky="ew", **pad)
        ttk.Label(form, text="Install folder").grid(row=1, column=0, sticky="w", **pad)
        self.destination = tk.StringVar(value=str(Path.home() / "Games"))
        ttk.Entry(form, textvariable=self.destination).grid(row=1, column=1, sticky="ew", **pad)
        ttk.Button(form, text="Browse…", command=self._choose_destination).grid(row=1, column=2, **pad)
        form.columnconfigure(1, weight=1)
        self.game_dir = tk.StringVar()
        ttk.Label(form, text="Original game folder").grid(row=2, column=0, sticky="w", **pad)
        ttk.Entry(form, textvariable=self.game_dir).grid(row=2, column=1, sticky="ew", **pad)
        def choose_game():
            choice = filedialog.askdirectory(title="Choose original game files")
            if choice: self.game_dir.set(choice)
        ttk.Button(form, text="Browse…", command=choose_game).grid(row=2, column=2, **pad)
        controls = ttk.Frame(self)
        controls.pack(fill="x", padx=14, pady=8)
        self.clone_button = ttk.Button(controls, text="1. Clone and inspect", command=self.clone_and_inspect)
        self.clone_button.pack(side="left")
        self.build_button = ttk.Button(controls, text="2. Review and build", command=self.review_and_build, state="disabled")
        self.build_button.pack(side="left", padx=8)
        info = ttk.LabelFrame(self, text="Detected project", padding=10)
        info.pack(fill="x", padx=14, pady=6)
        self.project_info = tk.StringVar(value="Clone a repository to inspect it.")
        ttk.Label(info, textvariable=self.project_info, wraplength=760, justify="left").pack(anchor="w")
        command_box = ttk.LabelFrame(self, text="Build command (optional custom command overrides the detected plan)", padding=10)
        command_box.pack(fill="x", padx=14, pady=6)
        self.command = tk.StringVar()
        ttk.Entry(command_box, textvariable=self.command).pack(fill="x")
        library = ttk.LabelFrame(self, text="Saved builds", padding=8)
        library.pack(fill="x", padx=14, pady=6)
        self.selected = ttk.Combobox(library, state="readonly")
        self.selected.pack(side="left", fill="x", expand=True)
        for label, action in [("Launch", self.launch), ("Desktop icon", self.create_shortcut), ("Delete", self.delete_build)]:
            ttk.Button(library, text=label, command=action).pack(side="left", padx=2)
        metrics_bar = ttk.Frame(self)
        details = ttk.Frame(self)
        details.pack(fill="x", padx=14, pady=3)
        self.repo_link = ttk.Button(details, text="Open GitHub repository", command=self.open_repository)
        self.repo_link.pack(side="left")
        self.edit_details = ttk.Button(details, text="Edit name and notes…", command=self.edit_build_details)
        self.edit_details.pack(side="left", padx=6)
        self.save_game_button = ttk.Button(details, text="Save game…", command=self.manage_save_game)
        self.save_game_button.pack(side="left", padx=(0, 6))
        self.note_preview = tk.StringVar()
        ttk.Label(details, textvariable=self.note_preview).pack(side="left")
        metrics_bar.pack(fill="x", padx=14)
        row = ttk.Frame(self)
        row.pack(fill="x", padx=14, after=library)
        ttk.Label(row, text="Playthrough").pack(side="left")
        self.slot = ttk.Combobox(row, width=20, state="readonly")
        self.slot.pack(side="left", padx=5)
        self.slot.bind("<<ComboboxSelected>>", lambda _: self.set_launch_profile())
        self.rename_slot_button = ttk.Button(row, text="Rename…", command=lambda: self.set_launch_profile(rename=True))
        self.rename_slot_button.pack(side="left", padx=(0, 4))
        self.reset_button = ttk.Button(row, text="Reset slot…", command=self.reset_slot)
        self.reset_button.pack(side="left")
        self.slot_stats = tk.StringVar()
        ttk.Label(row, textvariable=self.slot_stats).pack(side="left", padx=5)
        ttk.Button(row, text="Refresh stats", command=self.show_metrics).pack(side="right")
        self.metrics_summary = tk.StringVar()
        ttk.Label(metrics_bar, textvariable=self.metrics_summary, wraplength=590).pack(side="left")
        ttk.Button(metrics_bar, text="Edit metrics…", command=self.edit_metrics).pack(side="right")
        self.selected.bind("<<ComboboxSelected>>", lambda _: self.show_metrics())
        self.refresh_library()
        status_row = ttk.Frame(self)
        status_row.pack(fill="x", padx=14, pady=(8, 0))
        self.progress = ttk.Progressbar(status_row, mode="indeterminate", length=180)
        self.progress.pack(side="left")
        self.status = tk.StringVar(value="Ready")
        ttk.Label(status_row, textvariable=self.status).pack(side="left", padx=8)
        self.log = tk.Text(self, height=12, wrap="word", state="disabled", bg="#111827", fg="#e5e7eb", insertbackground="white")
        self.log.pack(fill="both", expand=True, padx=14, pady=(6, 14))

    def _choose_destination(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.destination.get() or str(Path.home()))
        if chosen:
            self.destination.set(chosen)

    def write_log(self, line: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", line.rstrip() + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _drain_events(self) -> None:
        try:
            for _ in range(100):
                kind, message = self.events.get_nowait()
                if kind == "log": self.write_log(message)
                elif kind == "project": self.project_info.set(message)
                elif kind == "done":
                    self.running = False
                    self.progress.stop()
                    seconds = int(time.monotonic() - self.started)
                    if self.operation == "Build" and not self.failed:
                        self.completed_checkout = self.repo_dir
                        samples = self.timings.get(self.timing_key, [])
                        self.timings[self.timing_key] = (samples + [max(1, seconds)])[-5:]
                        try:
                            self.timing_file.parent.mkdir(parents=True, exist_ok=True)
                            temp = self.timing_file.with_suffix(".tmp")
                            temp.write_text(json.dumps(self.timings), encoding="utf-8")
                            temp.replace(self.timing_file)
                        except OSError as exc:
                            self.write_log(f"Could not save build timing: {exc}")
                    self.status.set(f"{self.operation} {'failed' if self.failed else 'finished'} · {seconds // 60}:{seconds % 60:02}")
                    self.clone_button.configure(state="normal")
                    self.build_button.configure(state="normal" if self.repo_dir else "disabled")
                    if self.operation == "Build" and not self.failed:
                        try:
                            self.save_build()
                        except OSError as exc:
                            self.write_log(f"Build finished but library save failed: {exc}")
                            messagebox.showerror("Library save failed", str(exc))
                elif kind == "error":
                    self.failed = True
                    self.write_log("ERROR: " + message)
                    messagebox.showerror("GameForge", message)
        except queue.Empty:
            pass
        if self.running:
            seconds = int(time.monotonic() - self.started)
            self.status.set(f"{self.operation}… {seconds // 60}:{seconds % 60:02} elapsed")
            if self.operation == "Build":
                if self.estimate is None:
                    detail = "Learning build time"
                else:
                    total = self.estimate
                    left = total - seconds
                    remaining = f"~{left // 60}:{left % 60:02} left" if left > 0 else "Taking longer than estimated"
                    detail = f"~{total // 60}:{total % 60:02} total · {remaining}"
                self.status.set(f"{self.status.get()} · {detail}")
        self.after(100, self._drain_events)

    def _run_async(self, fn, operation) -> None:
        if self.running: return
        self.running = True
        self.operation = operation
        self.started = time.monotonic()
        self.failed = False
        self.progress.start(45)
        self.clone_button.configure(state="disabled")
        self.build_button.configure(state="disabled")
        threading.Thread(target=fn, daemon=True).start()

    def clone_and_inspect(self) -> None:
        url = self.url.get().strip()
        target_root = Path(self.destination.get()).expanduser()
        if not re.match(r"^https://github\.com/[\w.-]+/[\w.-]+(?:\.git)?/?$", url):
            messagebox.showwarning("GitHub URL needed", "Enter a public GitHub repository URL, such as https://github.com/owner/game.")
            return
        target_root = target_root.resolve()
        session_id = uuid.uuid4().hex
        target = target_root / ("GameForge-" + session_id)
        if target.exists() and any(target.iterdir()):
            messagebox.showwarning("Folder exists", f"Choose another folder or remove the existing folder:\n{target}")
            return
        self.repo_dir = self.plan = None
        self.build_name = repository_name(url)
        self.cloned_url = url
        self.session_id = session_id
        def job() -> None:
            try:
                target_root.mkdir(parents=True, exist_ok=True)
                self.events.put(("log", f"Cloning {url} into {target}…"))
                self._command(["git", "clone", "--depth", "1", url, str(target)], target_root)
                self.repo_dir = target
                self.plan = detect_project(target)
                commands = "; ".join(" ".join(c) for c in self.plan.commands) or "No automatic command"
                self.events.put(("log", f"Detected: {self.plan.engine}. Proposed: {commands}"))
                self.events.put(("project", f"{self.plan.engine}: {self.plan.note}\nProposed command(s): {commands}"))
            except Exception as exc:
                self.events.put(("error", str(exc)))
            finally:
                self.events.put(("done", ""))
        self._run_async(job, "Clone and inspect")

    def review_and_build(self) -> None:
        if not self.repo_dir or not self.plan: return
        if self.plan.engine == "VIctory":
            game = Path(self.game_dir.get().strip()) / "game_scarlett_master.exe"
            if not self.game_dir.get().strip() or not game.is_file():
                messagebox.showerror("VIctory setup", "Choose the original game folder containing game_scarlett_master.exe before building.")
                return
            self.game_path = str(game.resolve())
        custom = self.command.get().strip()
        commands = [parse_command(custom)] if custom else self.plan.commands
        if not commands:
            messagebox.showinfo("Command required", "This project needs a custom build command. Enter it, then choose Review and build.")
            return
        display = "\n".join("  " + subprocess.list2cmdline(c) for c in commands)
        url = getattr(self, "cloned_url", self.url.get()).rstrip("/").removesuffix(".git").lower()
        repeat = self.completed_checkout == self.repo_dir
        self.timing_key = json.dumps([url, display.replace(str(self.repo_dir), "{checkout}"), repeat])
        samples = self.timings.get(self.timing_key, [])
        self.estimate = round(statistics.median(samples)) if samples else None
        # First local measurement supplied by the user for this specific release build.
        if self.estimate is None and not repeat and url == "https://github.com/trustno1-coder/victory-nvidia" and commands == [["cargo", "build", "--release", "--locked", "-p", "victory"]]:
            self.estimate = 88
        if not messagebox.askyesno("Approve build commands?", "This will execute code supplied by the repository on your computer:\n\n" + display + "\n\nOnly continue if you trust this project."):
            return
        def job() -> None:
            try:
                for cmd in commands:
                    self.events.put(("log", "$ " + subprocess.list2cmdline(cmd)))
                    self._command(cmd, self.repo_dir)
            except Exception as exc:
                self.events.put(("error", str(exc)))
            finally:
                self.events.put(("done", ""))
        self._run_async(job, "Build")

    def _command(self, command: list[str], cwd: Path) -> None:
        process = subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        assert process.stdout
        for line in process.stdout:
            self.events.put(("log", line.rstrip()))
        if process.wait() != 0:
            raise RuntimeError(f"Command failed with exit code {process.returncode}: {subprocess.list2cmdline(command)}")

    def _candidate_executables(self) -> list[Path]:
        if not self.repo_dir: return []
        ignore = {"node_modules", ".git", "Library", "Temp", "obj"}
        results = []
        for exe in self.repo_dir.rglob("*.exe"):
            if any(part in ignore for part in exe.parts) or exe.name.lower() in {"unity.exe", "unrealeditor.exe"}:
                continue
            results.append(exe)
        return sorted(results, key=lambda p: p.stat().st_mtime, reverse=True)

    def refresh_library(self):
        previous = self.selected.get()
        self.selected["values"] = list(self.builds)
        if previous in self.builds:
            self.selected.set(previous)
        elif self.builds:
            self.selected.current(len(self.builds) - 1)
        else:
            self.selected.set("")
        self.show_metrics()

    def show_metrics(self):
        record = self.builds.get(self.selected.get(), {})
        supported = self.supports_new_game(record)
        names = self.shared["names"]
        self.slot["values"] = [f"{n} · {names[str(n)]}" if names.get(str(n)) else str(n) for n in range(1, 11)]
        if supported:
            self.slot.current(self.slot_number(record) - 1)
        else:
            self.slot.set("")
        self.slot.configure(state="readonly" if supported else "disabled")
        self.rename_slot_button.configure(state="normal" if supported else "disabled")
        self.reset_button.configure(state="normal" if supported else "disabled")
        self.slot_stats.set(self.describe_slot(record) if supported else "")
        self.repo_link.configure(state="normal" if self.repository_url(record) else "disabled")
        self.edit_details.configure(state="normal" if record else "disabled")
        self.save_game_button.configure(state="normal" if record else "disabled")
        preview = " ".join(record.get("notes", "").split())
        self.note_preview.set(preview[:55] + ("…" if len(preview) > 55 else ""))
        metrics = record.get("metrics", {})
        fields = [("fps", "avg FPS"), ("frame", "ms avg"), ("resolution", ""), ("dlss", "DLSS")]
        parts = [f"{metrics[key]} {unit}".strip() for key, unit in fields if metrics.get(key)]
        self.metrics_summary.set("   ·   ".join(parts) or "No performance measurements saved.")

    @staticmethod
    def repository_url(record):
        if not record: return ""
        url = record.get("repo_url", "")
        if not url:
            config = configparser.RawConfigParser(strict=False)
            try:
                config.read(Path(record["root"]) / ".git" / "config", encoding="utf-8")
                url = config.get('remote "origin"', "url", fallback="")
            except (OSError, UnicodeError, configparser.Error):
                return ""
        match = re.fullmatch(r"https://github\.com/([\w.-]+)/([\w.-]+)/?", url)
        if not match: return ""
        return f"https://github.com/{match[1]}/{match[2].removesuffix('.git')}"

    def manage_save_game(self):
        label = self.selected.get()
        record = self.builds.get(label)
        if not record: return
        dialog = tk.Toplevel(self)
        dialog.title("Save game")
        dialog.transient(self)
        dialog.grab_set()
        ttk.Label(dialog, text=label).pack(anchor="w", padx=12, pady=8)
        attached = tk.StringVar(value=Path(record["save_file"]).name if record.get("save_file") else "No save file attached")
        ttk.Label(dialog, textvariable=attached).pack(anchor="w", padx=12)
        gta = "GTA VI (VIctory)"
        custom = "Custom location"
        args = record.get("args", [])
        original = Path(args[1]) if len(args) >= 2 and Path(args[1]).name.lower() == "game_scarlett_master.exe" else None
        preset = tk.StringVar(value=record.get("save_preset", gta if original else custom))
        ttk.Label(dialog, text="Game / save destination").pack(anchor="w", padx=12, pady=(6, 0))
        picker = ttk.Combobox(dialog, textvariable=preset, values=(gta, custom), state="readonly")
        picker.pack(fill="x", padx=12)
        hint = tk.StringVar()
        def update_hint(*_):
            if preset.get() == gta:
                where = original.parent / "Saves" if original else "Saves inside your original GTA VI folder"
                hint.set(f"VIctory save ZIP → {where}\nBuilds using the same game folder share these exports. In game, choose F1 → Import Save, then restart.")
            else:
                hint.set("Choose the game's active save folder when applying. Close the game first.")
        update_hint()
        preset.trace_add("write", update_hint)
        ttk.Label(dialog, textvariable=hint, wraplength=420).pack(anchor="w", padx=12, pady=6)

        def attach(source=None):
            if source is None:
                source = filedialog.askopenfilename(parent=dialog, title="Choose a game save file")
            if not source: return
            old = record.get("save_file")
            try:
                folder = Path(tempfile.mkdtemp(prefix="GameForge-save-", dir=record["root"]))
                stored = folder / Path(source).name
                shutil.copy2(source, stored)
                record["save_file"] = str(stored)
                self.persist()
            except OSError as exc:
                if old: record["save_file"] = old
                else: record.pop("save_file", None)
                messagebox.showerror("Could not attach save", str(exc), parent=dialog)
                return
            attached.set(stored.name)
            apply_button.configure(state="normal")

        def apply():
            source = Path(record["save_file"])
            staged = None
            try:
                if preset.get() == gta:
                    if source.suffix.lower() != ".zip":
                        raise ValueError("Choose a VIctory save export (.zip) for the GTA VI preset.")
                    game = original
                    if game is None or not game.is_file():
                        chosen = filedialog.askdirectory(parent=dialog, title="Select your original GTA VI folder", mustexist=True)
                        if not chosen: return
                        game = Path(chosen) / "game_scarlett_master.exe"
                    if not game.is_file():
                        raise ValueError("The selected game folder must contain game_scarlett_master.exe.")
                    folder = game.parent / "Saves"
                    folder.mkdir(exist_ok=True)
                else:
                    folder = filedialog.askdirectory(parent=dialog, title="Choose the game's active save folder", mustexist=True)
                    if not folder: return
                destination = Path(folder) / source.name
                if destination.resolve() == source.resolve():
                    raise OSError("Select the game's active save folder outside the attached copy.")
                backup = None
                if destination.exists():
                    if not messagebox.askyesno("Replace active save?", f"Back up and replace this file?\n\n{destination}", parent=dialog): return
                    backup = source.parent / f"previous-{uuid.uuid4().hex[:12]}-{destination.name}"
                    shutil.copy2(destination, backup)
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
                    staged = Path(temp.name)
                shutil.copyfile(source, staged)
                staged.replace(destination)
                record["save_preset"] = preset.get()
                self.persist()
                attached.set(f"Ready for in-game import: {source.name}" if preset.get() == gta else f"Applied {source.name}")
                self.write_log(f"Applied save to {destination}" + (f" · Backup: {backup}" if backup else ""))
            except (ValueError, OSError) as exc:
                messagebox.showerror("Could not apply save", str(exc), parent=dialog)
            finally:
                if staged: staged.unlink(missing_ok=True)

        buttons = ttk.Frame(dialog)
        buttons.pack(anchor="w", padx=12, pady=8)
        ttk.Button(buttons, text="Browse for save…", command=attach).pack(side="left")
        apply_button = ttk.Button(buttons, text="Apply to destination", command=apply,
                                  state="normal" if record.get("save_file") else "disabled")
        apply_button.pack(side="left", padx=6)

        sources = {}
        for other_label, other in self.builds.items():
            if other_label != label and other.get("save_file"):
                path = Path(other["save_file"])
                if path.is_file():
                    sources[f"Build: {other_label}  ·  {path.name}"] = path
        if original:
            for path in sorted((original.parent / "Saves").glob("*.zip")):
                if path.is_file():
                    sources[f"Shared GTA VI exports: {path.name}"] = path
        ttk.Label(dialog, text="Saves from other builds and shared exports").pack(anchor="w", padx=12)
        source_picker = ttk.Combobox(dialog, state="readonly", values=list(sources), width=65)
        source_picker.pack(fill="x", padx=12, pady=4)
        if sources:
            source_picker.current(0)
        else:
            source_picker.set("No saves available from other builds or shared exports")
        ttk.Button(dialog, text="Copy to selected build", state="normal" if sources else "disabled",
                   command=lambda: attach(sources[source_picker.get()])).pack(anchor="w", padx=12, pady=(0, 10))

    def open_repository(self):
        url = self.repository_url(self.builds.get(self.selected.get()))
        if url:
            webbrowser.open(url)

    def edit_build_details(self):
        old = self.selected.get()
        if old not in self.builds: return
        record = self.builds[old]
        dialog = tk.Toplevel(self)
        dialog.title("Build details")
        dialog.transient(self)
        dialog.grab_set()
        ttk.Label(dialog, text="Build name").pack(anchor="w", padx=12, pady=(10, 2))
        name = ttk.Entry(dialog)
        name.pack(fill="x", padx=12)
        name.insert(0, old)
        name.focus_set()
        ttk.Label(dialog, text="Build notes").pack(anchor="w", padx=12, pady=(10, 2))
        notes = tk.Text(dialog, width=58, height=7, wrap="word")
        notes.bind("<Button-3>", self.field_menu)
        notes.pack(fill="both", expand=True, padx=12)
        notes.insert("1.0", record.get("notes", ""))
        def save():
            label = name.get().strip()
            if not label or (label != old and label in self.builds):
                messagebox.showerror("Build name", "Enter a unique, nonempty build name.", parent=dialog)
                return
            previous = self.builds
            updated = dict(record, notes=notes.get("1.0", "end-1c"), repo_url=self.repository_url(record))
            self.builds = {label if key == old else key: updated if key == old else value
                           for key, value in previous.items()}
            try:
                self.persist()
            except OSError as exc:
                self.builds = previous
                messagebox.showerror("Could not save details", str(exc), parent=dialog)
                return
            self.selected.set(label)
            self.show_metrics()
            dialog.destroy()
        ttk.Button(dialog, text="Save changes", command=save).pack(anchor="e", padx=12, pady=10)

    def edit_metrics(self):
        label = self.selected.get()
        if label not in self.builds:
            messagebox.showinfo("Build metrics", "Select a saved build first.")
            return
        dialog = tk.Toplevel(self)
        dialog.title("Performance measurements")
        dialog.transient(self)
        dialog.grab_set()
        ttk.Label(dialog, text=label).grid(row=0, columnspan=2, padx=12, pady=8)
        values = {}
        for row, (key, title) in enumerate([
            ("fps", "Average FPS"), ("frame", "Average frame time (ms)"),
            ("resolution", "Output resolution (e.g. 2560×1440)"),
            ("dlss", "DLSS mode (e.g. Quality or Off)"),
            ("notes", "Run notes (scene, GPU, frame generation)")
        ], 1):
            values[key] = tk.StringVar(dialog, self.builds[label].get("metrics", {}).get(key, ""))
            ttk.Label(dialog, text=title).grid(row=row, column=0, sticky="w", padx=12, pady=4)
            ttk.Entry(dialog, textvariable=values[key], width=35).grid(row=row, column=1, padx=12)

        def import_times():
            path = filedialog.askopenfilename(parent=dialog, filetypes=[("Frame timing CSV", "*.csv")])
            if not path: return
            try:
                fps, frame = read_frame_times(path)
            except (ValueError, OSError, csv.Error) as exc:
                messagebox.showerror("Timing import failed", str(exc), parent=dialog)
                return
            values["fps"].set(f"{fps:.2f}")
            values["frame"].set(f"{frame:.3f}")

        def save():
            metrics = {key: var.get().strip() for key, var in values.items()}
            try:
                for key in ("fps", "frame"):
                    if metrics[key] and not (0 < float(metrics[key]) < math.inf):
                        raise ValueError
            except ValueError:
                messagebox.showerror("Build metrics", "Enter a positive number or leave the timing field blank.", parent=dialog)
                return
            self.builds[label]["metrics"] = metrics
            self.persist()
            dialog.destroy()

        ttk.Button(dialog, text="Import frame timings…", command=import_times).grid(row=6, column=0, pady=12)
        ttk.Button(dialog, text="Save", command=save).grid(row=6, column=1)

    def persist(self):
        self.index.parent.mkdir(parents=True, exist_ok=True)
        temp = self.index.with_suffix(".tmp")
        temp.write_text(json.dumps(self.builds, indent=2), encoding="utf-8")
        temp.replace(self.index)
        self.refresh_library()

    def persist_slots(self):
        self.slots_file.parent.mkdir(parents=True, exist_ok=True)
        temp = self.slots_file.with_suffix(".tmp")
        temp.write_text(json.dumps(self.shared, indent=2), encoding="utf-8")
        temp.replace(self.slots_file)

    def load_slots(self):
        try:
            shared = json.loads(self.slots_file.read_text("utf-8"))
            shared.setdefault("current", 1)
            for key in ("names", "generations", "folders"):
                shared.setdefault(key, {})
            return shared
        except (OSError, ValueError):
            pass
        # First start with shared slots: each slot keeps the save folder a build already used for it (the one
        # saved to last when two builds used the same number), and its name; nothing is moved or copied.
        shared = {"current": 1, "names": {}, "generations": {}, "folders": {}}
        newest = {}
        for record in self.builds.values():
            if not self.supports_new_game(record) or not re.fullmatch("[0-9a-f]{32}", record.get("id", "")):
                continue
            for number in range(1, 11):
                key = str(number)
                folder = self.old_slot_folder(record, number)
                when = self.last_saved(folder) if folder else None
                if when is not None and when > newest.get(key, -1):
                    newest[key] = when
                    shared["folders"][key] = str(folder)
                name = record.get("slot_names", {}).get(key)
                if name:
                    shared["names"].setdefault(key, name)
        if newest:
            shared["current"] = int(max(newest, key=newest.get))
        self.shared = shared
        try:
            self.persist_slots()
        except OSError:
            pass
        return shared

    def old_slot_folder(self, record, number):
        """Where a build kept slot `number` before slots were shared."""
        generation = record.get("slot_generations", {}).get(str(number))
        base = self.index.parent / "playthroughs" / uuid.UUID(record["id"]).hex
        if generation:
            return base.parent / f"{base.name}-slot{number}-{uuid.UUID(generation).hex}"
        if number == 1:
            return self.wrapper_save_folder(record)
        return base if number == 2 else base.parent / f"{base.name}-slot{number}"

    @staticmethod
    def last_saved(folder):
        try:
            times = [f.stat().st_mtime for f in (Path(folder) / "7952987A" / "saves").rglob("*") if f.is_file()]
        except OSError:
            return None
        return max(times) if times else None

    def save_build(self):
        if not self.repo_dir: return
        exact_outputs = [self.repo_dir / hint for hint in (self.plan.executable_hints if self.plan else [])
                         if not any(c in hint for c in "*?[") and (self.repo_dir / hint).is_file()]
        candidates = exact_outputs or list({p for hint in (self.plan.executable_hints if self.plan else ["*.exe"])
                                            for p in self.repo_dir.glob(hint) if p.is_file()})
        exe = candidates[0].resolve() if len(candidates) == 1 else None
        label = f"{self.build_name} · {datetime.now():%Y-%m-%d %H-%M} · {self.session_id[:8]}"
        self.builds[label] = dict(root=str(self.repo_dir), exe=str(exe) if exe and exe.is_relative_to(self.repo_dir.resolve()) else "", id=self.session_id)
        self.builds[label]["repo_url"] = getattr(self, "cloned_url", "")
        if self.plan and self.plan.engine == "VIctory":
            self.builds[label]["args"] = ["play", self.game_path]
        try:
            self.persist()
        except OSError:
            del self.builds[label]
            raise
        self.selected.set(label)
        self.show_metrics()
        self.repo_dir = self.plan = None
        self.build_button.configure(state="disabled")
        self.write_log(f"Saved to library: {label}")
        self.project_info.set("Build saved. Clone again to create another version.")

    def selected_launch_record(self):
        record = self.builds.get(self.selected.get())
        if record and not record.get("exe"):
            root = Path(record["root"]).resolve()
            choice = filedialog.askopenfilename(initialdir=str(root), title="Choose this build's playable executable", filetypes=[("Game executable", "*.exe")])
            if not choice: return None
            exe = Path(choice).resolve()
            if not exe.is_relative_to(root) or exe.suffix.lower() != ".exe" or not exe.is_file():
                messagebox.showerror("GameForge", "Choose an executable inside the selected build.")
                return None
            record["exe"] = str(exe)
            self.persist()
        return record

    @staticmethod
    def wrapper_save_folder(record):
        args = record.get("args", [])
        if Path(record.get("exe", "")).name.lower() not in {"powershell.exe", "pwsh.exe"}:
            return None
        try:
            idx = [arg.lower() for arg in args].index("-file")
            script = Path(args[idx + 1]).read_text(encoding="utf-8-sig")
        except (ValueError, IndexError, OSError, UnicodeError):
            return None
        if not re.search(r"(?i)\[string\]\s*\$GameForgeDataDir\b", script):
            return None
        default = re.search(r"(?im)^\s*\$data\s*=\s*'([^'\r\n]+)'\s*$", script)
        return Path(default[1]) if default else None

    @staticmethod
    def supports_new_game(record):
        args = record.get("args", [])
        return (len(args) >= 2 and args[0] == "play" and Path(args[1]).name.lower() == "game_scarlett_master.exe"
                or GameForge.wrapper_save_folder(record) is not None)

    def slot_number(self, record=None):
        number = self.shared.get("current", 1)
        return number if isinstance(number, int) and 1 <= number <= 10 else 1

    def slot_profile(self, record=None):
        """The save folder of the selected slot, the same for every build."""
        key = str(self.slot_number())
        generation = self.shared["generations"].get(key)
        if generation:
            return self.index.parent / "playthroughs" / "shared" / f"slot{key}-{uuid.UUID(generation).hex}"
        if self.shared["folders"].get(key):
            return Path(self.shared["folders"][key])
        return self.index.parent / "playthroughs" / "shared" / f"slot{key}"

    def describe_slot(self, record):
        profile = self.slot_profile(record)
        folder = profile / "7952987A" / "saves"
        try:
            stats = [f.stat() for f in folder.rglob("*") if f.is_file()]
        except OSError:
            return "Save stats unavailable"
        if not stats:
            return "No save files found (a new game)"
        changed = datetime.fromtimestamp(max(s.st_mtime for s in stats))
        return f"{len(stats)} files · {sum(s.st_size for s in stats)/1024:.1f} KiB · Last saved {changed:%Y-%m-%d %H:%M}"

    def reset_slot(self):
        record = self.builds.get(self.selected.get(), {})
        if not self.supports_new_game(record): return
        number = str(self.slot_number(record))
        if not messagebox.askyesno("Reset playthrough?", f"Start playthrough {number} again? Its previous save folder will be kept. Close the game before continuing."): return
        old_path = self.slot_profile(record)
        before = json.loads(json.dumps(self.shared))
        # A fresh folder for this slot (every build uses it from now on); the old one is kept as it is.
        self.shared["generations"][number] = uuid.uuid4().hex
        self.shared["folders"].pop(number, None)
        try:
            self.persist_slots()
        except OSError as exc:
            self.shared = before
            messagebox.showerror("Reset failed", str(exc))
            return
        self.show_metrics()
        self.write_log(f"Reset playthrough {number} (for every build). Previous progress kept in {old_path}.")

    def set_launch_profile(self, rename=False):
        label = self.selected.get()
        record = self.builds.get(label, {})
        if not self.supports_new_game(record):
            return True
        number = self.slot.current() + 1
        if not 1 <= number <= 10:
            return False
        key = str(number)
        names = dict(self.shared["names"])
        if rename or key not in names:
            answer = simpledialog.askstring(
                f"Playthrough {number}", f"Name slot {number}, or leave it blank to use {number}.",
                initialvalue=names.get(key, ""), parent=self)
            if answer is None and rename:
                return True
            name = (answer or "").strip()
            names[key] = "" if name == key else name
        if number == self.slot_number() and names == self.shared["names"]:
            return True
        before = json.loads(json.dumps(self.shared))
        self.shared["current"], self.shared["names"] = number, names
        try:
            self.persist_slots()
            self.show_metrics()
        except OSError as exc:
            self.shared = before
            self.show_metrics()
            messagebox.showerror("Could not save launch preference", str(exc))
            return False
        return True

    def launch(self):
        record = self.selected_launch_record()
        if record:
            if not self.set_launch_profile():
                return
            try:
                exe = Path(record["exe"])
                options = {}
                args = list(record.get("args", []))
                profile = self.slot_profile(record) if self.supports_new_game(record) else None
                if profile is not None:
                    profile.mkdir(parents=True, exist_ok=True)
                    options["env"] = dict(os.environ, VICTORY_DATA_DIR=str(profile.resolve()))
                    if self.wrapper_save_folder(record) is not None:
                        args.extend(["-GameForgeDataDir", str(profile.resolve())])
                subprocess.Popen([str(exe), *args], cwd=exe.parent, **options)
            except OSError as exc:
                messagebox.showerror("Launch failed", str(exc))

    def delete_build(self):
        label = self.selected.get()
        record = self.builds.get(label)
        if not record: return
        root = Path(record["root"])
        if not re.fullmatch("[0-9a-f]{32}", record["id"]) or root.name != "GameForge-" + record["id"] or root.resolve() != root:
            messagebox.showerror("GameForge", "Cannot verify the managed build directory.")
            return
        if not messagebox.askyesno("Delete build permanently?", f"Delete {label} and everything inside this folder, including any saves stored there?\n\n{root}"): return
        try:
            if root.exists(): shutil.rmtree(root, onexc=self._retry_readonly)
            if record.get("shortcut"): Path(record["shortcut"]).unlink(missing_ok=True)
            del self.builds[label]
            self.persist()
        except OSError as exc:
            messagebox.showerror("Delete failed", str(exc))

    @staticmethod
    def _retry_readonly(function, path, error):
        import stat
        if not isinstance(error, PermissionError): raise error
        os.chmod(path, stat.S_IWRITE)
        function(path)

    def create_shortcut(self) -> None:
        record = self.selected_launch_record()
        if not record: return
        executable = Path(record["exe"])
        if not executable.is_file():
            messagebox.showerror("GameForge", "The saved executable is missing.")
            return
        target, target_args = executable, record.get("args", [])
        if self.supports_new_game(record):
            # Launch through GameForge so the shortcut always uses the playthrough slot chosen most recently.
            if getattr(sys, "frozen", False):
                target, target_args = Path(sys.executable).resolve(), ["--launch", record["id"]]
            else:
                pythonw = Path(sys.executable).with_name("pythonw.exe")
                target = pythonw if pythonw.is_file() else Path(sys.executable)
                target_args = [str(Path(__file__).resolve()), "--launch", record["id"]]
        label = self.selected.get()
        generated = re.fullmatch(r"(.*?) · \d{4}-\d\d-\d\d \d\d-\d\d · [0-9a-f]{8}", label)
        title = generated[1].replace("-", " ").replace("_", " ") if generated else label
        if generated and any(Path(arg).name.lower() == "game_scarlett_master.exe" for arg in record.get("args", [])):
            title = "Grand Theft Auto VI"
        title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", title).strip(" .")[:100] or "Game"
        filename = f"{title} (GameForge).lnk"
        icon = self.index.parent / "GameForge.ico"
        # Values are locally chosen paths only; quote them as PowerShell literals.
        def ps_literal(value: Path) -> str:
            return "'" + str(value).replace("'", "''") + "'"
        ps = (
            "$w=New-Object -ComObject WScript.Shell;$d=$w.SpecialFolders.Item('Desktop');$p=Join-Path $d " + ps_literal(filename) + ";"
            "$base=[IO.Path]::GetFileNameWithoutExtension($p);$i=2;"
            "while((Test-Path -LiteralPath $p) -and ($p -ne " + ps_literal(record.get("shortcut", "")) + ")){$p=Join-Path $d ($base+' ('+$i+').lnk');$i++};"
            "$s=$w.CreateShortcut($p);"
            "$s.TargetPath=" + ps_literal(target) + ";"
            "$s.Arguments=" + ps_literal(subprocess.list2cmdline(target_args)) + ";"
            "$s.WorkingDirectory=" + ps_literal(executable.parent) + ";"
            "$s.IconLocation=" + ps_literal(str(icon) + ",0") + ";$s.Save();[Console]::OutputEncoding=[Text.UTF8Encoding]::new();Write-Output $p"
        )
        try:
            shutil.copyfile(Path(__file__).with_name("GameForge.ico"), icon)
            result = subprocess.run(["powershell", "-NoProfile", "-Command", "$ErrorActionPreference='Stop';" + ps], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
            shortcut = result.stdout.strip()
            record["shortcut"] = shortcut
            self.persist()
            self.write_log(f"Desktop shortcut created: {shortcut}")
            messagebox.showinfo("Shortcut created", f"Created:\n{shortcut}")
        except subprocess.CalledProcessError as exc:
            messagebox.showerror("Shortcut failed", exc.stderr or str(exc))
        except OSError as exc:
            messagebox.showerror("Shortcut failed", str(exc))


def launch_from_shortcut(build_id: str) -> None:
    app = GameForge()
    app.withdraw()
    label = next((label for label, record in app.builds.items() if record.get("id") == build_id), None)
    if label is None:
        messagebox.showerror("GameForge", "This shortcut's build is no longer in the GameForge library.")
    else:
        app.selected.set(label)
        app.show_metrics()
        app.launch()
    app.destroy()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--launch":
        launch_from_shortcut(sys.argv[2])
    else:
        GameForge().mainloop()
