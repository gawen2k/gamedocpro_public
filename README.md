# GameDocPro (게임닥)

English · [한국어](README.ko.md)

> **Keep your game design docs, sheets, and media in your own Git repository — and edit them with an AI assistant.**

GameDocPro started as a server-based game-design workspace. I adapted this public edition so individual users can run the app and keep their projects entirely on their own PC, without setting up a separate server. Design documents are Markdown, sheets are JSON and JSONL, and media files sit beside them in a Git repository on your computer.

- **Your files are the source of truth.** Documents are Markdown, sheets are JSON and JSONL, and history is plain Git. No search index or cache is ever treated as the original.
- **For personal projects, use the built-in AI assistant.** Install and sign in to Claude Code or Codex on the computer running GameDocPro. Open the assistant from a project and select **Direct** to start without separate MCP setup. [CLI installation guide for AI agents](INSTALL_CLI_LLM.en.md)
- **Organize ideas around the design you already have.** GameDocPro gives the assistant planning guides for finding related documents, deciding where new material belongs, and checking rules and numbers across documents and sheets. You choose when the assistant can edit, and GameDocPro checks that the source is still current before saving changes. [Working with GameDocPro](USAGE_LLM.en.md)
- **You decide what gets committed.** Edits made by you and by an AI both pile up as uncommitted changes. Review them in the **Changes** screen, then commit. GameDocPro never commits or pushes on its own.

I kept the MCP interface so teams can reuse the same planning tools when building their own shared server version. In this public edition, MCP connects external AI tools to GameDocPro on the same computer. A shared server version needs its own user authentication, project permissions, and storage for team projects. [Local MCP setup](USAGE_LLM.en.md)

The app uses **English by default** and can be switched to Korean from the top right of the first screen, the new-project screen, or Settings.

## Why I built GameDocPro

In the age of AI, I started vibe coding all sorts of things, and at some point I wanted to make a game. But when I sat down to write the design documents, it was frustrating. Structuring everything by hand, and keeping documents and numbers consistent, took far more effort than the idea itself.

What I really wanted was to talk loosely about an idea and have an AI organize it into something systematic. I wanted it to play the role of a sharp, experienced game designer, not just a text generator. GameDocPro is the workspace I built for that: you describe an idea roughly, the AI turns it into structured documents and keeps refining them, and the result stays in files and Git that you own.

## Screenshots

Describe a rough idea to the GameDocPro AI assistant and have it organize the idea into project documents. These screenshots show the GameDocPro interface with a fictional project and an example conversation. The Korean README shows the same scenario in Korean.

### Rough idea in, organized documents out
The AI turns a loose description into separate Markdown documents (concept, core loop, rules, open questions) and refines them as you give more instructions.

![A rough game idea turned into organized documents by an AI assistant](docs/images/document.en.png)

### Review changes, then commit
Everything the AI wrote waits as uncommitted changes. Compare line by line and commit when you are satisfied. The AI never commits for you.

![Changes screen showing the new Markdown files next to the AI conversation](docs/images/changes.en.png)

## Get help setting up GameDocPro

Paste this into an AI chat or coding agent. If the AI has terminal access on your computer, it can run the installation steps. In a chat, it can guide you through each command.

```text
Read INSTALL_LLM.en.md in https://github.com/gawen2k/gamedocpro_public and help me install GameDocPro on my computer. If you cannot open the guide, ask me to attach it.
If you can run commands on my computer, follow the guide there. If you can only help through chat, give me one command at a time and ask for the output you need.
Ask me first before anything that needs administrator rights or changes existing files or settings.
At each step, actually check the success criteria written in the document. When finished, tell me the address to open and how to start it again.
```

Once GameDocPro is running, paste this into the AI helping you set it up.

```text
Follow INSTALL_CLI_LLM.en.md to help me set up a CLI and verify Direct mode in GameDocPro.
```

For help with GameDocPro after setup, give the AI the task you want done.

```text
Follow USAGE_LLM.en.md. In my GameDocPro project, compare the combat design document with the monster sheet. Point out any conflicting numbers and include links or references to the source. Keep this review read-only.
```

## Install it yourself

You need Python 3.12, Node.js 22.12 or later (22.x), Git, and Git LFS.

```bash
git clone https://github.com/gawen2k/gamedocpro_public.git gamedocpro
cd gamedocpro
python3.12 -m venv .venv
.venv/bin/python -m pip install -c requirements/constraints.txt -e .
npm --prefix apps/web ci
npm --prefix apps/web run build
.venv/bin/python -m gdp.local_app --check
.venv/bin/python -m gdp.local_app
```

Open <http://127.0.0.1:8765> in your browser. If something goes wrong, see the per-error fixes in [INSTALL_LLM.en.md](INSTALL_LLM.en.md).

## What is supported

| Environment | Status |
|---|---|
| Linux (arm64) | Installed and run, verified |
| Linux (x86_64) | Same install steps; not verified for this public source |
| macOS | Not verified |
| Windows | Running directly is not verified. Use WSL2 (Linux) |

- The app has **no access control**. Do not expose it to the internet or other computers. See [SECURITY.md](SECURITY.md).
- The optional module that creates media thumbnails is not included, so original images are shown as they are.

## Build a server version with a coding agent

Paste this prompt into a coding agent to adapt the public source for a team.

```text
Help me adapt this GameDocPro repository into a server version where team members can collaborate on shared game-design projects.

Read AGENTS.md, SECURITY.md, INSTALL_LLM.en.md, and USAGE_LLM.en.md. Trace how the local app, web UI, MCP tools, project storage, and Mutation Engine work today. Ask me about the hosting environment, sign-in method, and team roles. Propose the design and implementation steps for review before editing.

Keep the existing local edition available. Add a separate server entry point with user authentication and project-scoped permissions for both the web UI and MCP. Define shared project storage, backup and restore, and how concurrent edits and Git operations will be handled. Keep Markdown, JSON/JSONL, and media files as the source of truth and Git as the permanent history. Route edits through the existing Mutation Engine and check the observed digest before writing. Reuse the shared planning-tool implementation for MCP and direct calls. Leave commits and pushes under the user's control.

Use temporary fixture projects to verify that team members can work together, project permissions apply to both the web UI and MCP, concurrent edits are handled, and the local edition still works. Report what you changed and which tests you ran. Ask for my approval before deployment or network exposure.
```

## Development and tests

Follow the commands in [AGENTS.md](AGENTS.md). Tests run only in temporary folders and never touch real planning material.

```bash
.venv/bin/python -m pip install -c requirements/constraints.txt -r requirements/dev.in -e .
.venv/bin/python -m pytest tests/<file>.py
npm --prefix apps/web run typecheck
npm --prefix apps/web run test
```

## More

- [INSTALL_LLM.en.md](INSTALL_LLM.en.md): install, run, update, uninstall ([Korean](INSTALL_LLM.md))
- [INSTALL_CLI_LLM.en.md](INSTALL_CLI_LLM.en.md) — CLI installation and first run ([Korean](INSTALL_CLI_LLM.md))
- [USAGE_LLM.en.md](USAGE_LLM.en.md) — GameDocPro tasks and external MCP setup ([Korean](USAGE_LLM.md))
- [AGENTS.md](AGENTS.md): rules for changing this repository's code
- [LICENSE](LICENSE): MIT
- [Motisoft](https://motisoft.net): other projects by the same author
