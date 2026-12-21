# Installation guide (for AI agents)

English · [한국어](INSTALL_LLM.md)

This is the procedure for installing and running GameDocPro on the user's computer. Work from top to bottom, and confirm each step's **success criteria** against real command output before moving on.

If you have terminal access on the user's computer, run the steps there. If you work through chat or your terminal runs in the cloud, give the user one command at a time to run on their computer and ask only for the output needed to verify that step.

The app's screen and its error messages are in English by default and can be switched to Korean (language switch at the top right of the first screen, the new-project screen and Settings). Where this guide quotes on-screen text or messages, the original Korean is kept in code formatting with an English gloss; in the English interface, look for the gloss. Messages printed in the terminal by the start-up check and command-line tools are still Korean.

## Rules to follow

- Check first and install only what is missing. Do not remove existing Python, Node, or Git, and do not change their default versions.
- For installs that need `sudo` or administrator rights, and for edits to shell startup files, tell the user what you will do and why, and get their consent.
- If a folder with the same name already exists, do not overwrite or delete it. Look at its contents and ask the user.
- Do not change the server address to `0.0.0.0` or expose it to the outside. The app has no access control.
- If something fails, read the original error and look it up in [Troubleshooting](#troubleshooting). Do not get past a failure by turning checks off or loosening version pins.

## 1. Check the environment

Check the operating system first. On Windows, work inside WSL2 (Linux). Running directly on Windows has not been verified.

```bash
uname -sm
python3.12 --version
node --version
npm --version
git --version
git lfs version
```

| Item | Requirement |
|---|---|
| Python | **3.12.x** (3.13 or later does not work) |
| Node.js | 22.x, version 22.12 or later |
| Git, Git LFS | a recent version |

Examples for installing what is missing. If the user already uses a version manager (uv, pyenv, nvm, fnm, and so on), prefer that.

- **Ubuntu 24.04 / Debian family**: `sudo apt install python3.12 python3.12-venv git git-lfs`. If your distribution has no Python 3.12, use a method that leaves the system Python alone, such as `uv python install 3.12`. For Node 22, use nvm, fnm, or the nodejs.org distribution.
- **macOS (Homebrew)**: `brew install python@3.12 node@22 git git-lfs`. `node@22` is not put on PATH automatically, so follow the notes brew prints.

**Success criteria:** every command above prints a version, and the versions meet the table.

## 2. Download

```bash
git clone https://github.com/gawen2k/gamedocpro_public.git gamedocpro
cd gamedocpro
pwd -P
```

Run every later command from this folder. It will hold the program and its connection data (`.runtime/`), so do not put it in a temporary folder. Planning material is not stored here; it goes in a folder the user picks later on screen.

**Success criteria:** `pyproject.toml` and `apps/web/package.json` exist.

## 3. Install and build

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -c requirements/constraints.txt -e .
npm --prefix apps/web ci
npm --prefix apps/web run build
```

Do not drop `-e`. The program finds the built screen relative to this folder.

**Success criteria:** the last command finishes without errors and `apps/web/dist/index.html` exists. Warnings about large file sizes can be ignored.

## 4. Check readiness

```bash
.venv/bin/python -m gdp.local_app --check
```

**Success criteria:** it prints `실행할 준비가 됐습니다.` ("Ready to run.") and exits with code 0. Otherwise, fix the listed items and run it again.

## 5. Run

```bash
.venv/bin/python -m gdp.local_app
```

This command does not end; it keeps running. Have the user run it in their own terminal, or run it as a background task. Verify from another terminal:

```bash
curl -s http://127.0.0.1:8765/api/v1/config
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/
```

**Success criteria:** the first output contains `default_parent`, and the second prints `200`.

## 6. What to tell the user

- Address to open: <http://127.0.0.1:8765>
- The full path of the install folder
- How to start it again: run `.venv/bin/python -m gdp.local_app` in that folder. Stop it with `Ctrl+C`.
- Any system settings you installed or changed
- Any step you could not verify
- For the built-in AI assistant, follow the [CLI installation guide](INSTALL_CLI_LLM.en.md). For project tasks, see the [usage guide](USAGE_LLM.en.md).

Register autostart or create shortcuts only if the user wants them.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `requires a different Python` | The environment was created with a Python other than 3.12. Find out what created `.venv` and recreate it with `python3.12 -m venv`. |
| `ensurepip is not available` | On Debian and Ubuntu, `python3.12-venv` is missing. |
| Engine or syntax errors from `npm ci` | Check the Node version. 22.x, version 22.12 or later, is required. |
| `--check` says the web screen is missing | `npm --prefix apps/web run build` in step 3 failed, or the install was done without `-e`. |
| `address already in use` | Another program is using port 8765. First check whether it is an already running GameDocPro. The port is fixed and cannot be changed, and you must not stop another program without the user's consent. |
| The screen opens but requests return 403 | Check that the address is `http://127.0.0.1:8765` or `http://localhost:8765`. Other addresses, ports, and proxies are not allowed. |
| `바로가기나 연결 폴더 대신 실제 폴더를…` ("Use the real folder instead of a shortcut or linked folder…") | There is a symbolic link in the middle of the path. Use the real path shown by `pwd -P`. On macOS, `/tmp` and `/var` are links too. |
| `전용 상태 폴더의 접근 권한을…` ("The access permissions of the dedicated state folder…") | The folders under `.runtime` are readable by other users. Check that only this user uses the machine, then suggest `chmod 700 .runtime/project-state`. |
| An LFS error when uploading an image | Check that `git lfs version` works. After installing it, start GameDocPro again. |

## Updating

If the planning material has uncommitted changes, tell the user first. Stop GameDocPro, then run this in the install folder:

```bash
git status --short
git pull --ff-only
.venv/bin/python -m pip install -c requirements/constraints.txt -e .
npm --prefix apps/web ci
npm --prefix apps/web run build
```

If `git status` shows files the user edited, or `--ff-only` fails, do not force anything; ask the user. When it finishes, verify again with steps 4 and 5.

## Uninstalling

The planning material lives in a separate folder the user chose. Deleting only the install folder removes the program, the project connection list, and the MCP tokens, and leaves the planning material in place. Delete only when the user asks, and before deleting, make sure the planning material folder is not inside the install folder.
