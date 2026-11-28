# GameForge MVP

GameForge is a Windows-first local assistant that helps turn a trusted public GitHub game project into a built game with an optional Desktop shortcut.

Created with Claude and Codex.

## Run

On Windows, install Python 3.12 or newer with Tk support and Git on PATH. Double-click `Run-GameForge.cmd`, or run `python gameforge.py`.

## Keep and switch builds

Each clone gets a separate GameForge folder under your chosen install directory. When a build finishes, its name and notes open at once, filled in with the defaults: **Save build** adds it to **Saved builds** (kept after restarting GameForge), and **Cancel** discards it and deletes its folder, so no build is left set up but unsaved. **Edit build name and notes…** changes them later. Select a version and choose **Launch**, **Desktop icon**, or **Delete**. If GameForge cannot identify the executable, it asks when you first launch the build or create its shortcut. Confirming deletion permanently removes its managed folder, including any saves there, and its recorded shortcut.

## What it supports today

On builds that support separate playthroughs, choose a slot from 1 to 10 before launching. Choosing a slot asks nothing; use **Rename save…** to give the selected slot a name. Renaming a slot keeps its existing saves. The ten slots are shared by every build: slot 3 is the same playthrough whichever build you launch, so a new build starts with the saves you already have. Slot names and the selected slot are kept in `%LOCALAPPDATA%\GameForge\slots.json`. **Reset slot…** starts that slot again for every build and keeps the old folder.

| Project signal | Proposed build plan |
| --- | --- |
| `project.godot` | Godot headless Windows export |
| Unity folder structure | requests a Unity batch-mode custom command |
| `.uproject` | requests an Unreal AutomationTool custom command |
| `package.json` | `npm install`, then `npm run build` when available |
| `Makefile` | `make` |
| `.sln` | `msbuild *.sln /p:Configuration=Release` |

Each detected command is displayed and must be explicitly approved. A custom command can override the detected plan.

## Security model

Cloning does not run a repository's code. Building does, so only build projects you trust. This MVP runs builds on the host computer; a production release should add disposable sandbox/VM builds, malware scanning, signed toolchains, project allowlists, GitHub release-artifact installation, and a richer engine-specific setup experience.
