---
name: canvasser
description: Use when working in the canvasser repo on the AWS Lab Coach, vocareum-aws-agent, local install, or the Cloud Agent environment. Covers layout, install and start, secrets, and which work stays in the browser.
---

# Canvasser

## Layout

- `src/App.tsx` and `src/coach.ts` are the Vite, React 19, and Tailwind 4 shell. `npm run dev` serves it on port 3000 (`vite --port=3000 --host=0.0.0.0`). `npm run lint` is `tsc --noEmit`.
- `vocareum-aws-agent/` is the Python CLI. Entry points are `run_lab.py` and `main.py`. `browser_manager.py` drives Canvas, `vocareum_controller.py` reads the lab and grade text, `lab_solver.py` plans and can run AWS commands, `narrator.py` speaks steps, `config.py` reads `.env`.
- Recorded failures live in `results.json`, `public/assets/aistudio/results_0acc57b9.json`, and the screenshots under `public/assets/aistudio/` and `screenshots/`.

## Install and start

Cloud Agent `install` must finish. It installs `python3.12-venv`, curl, and unzip, installs AWS CLI v2 when `aws` is missing, then:

```bash
npm install --legacy-peer-deps
python3 -m venv .venv
./.venv/bin/python -m pip install -r vocareum-aws-agent/requirements.txt
./.venv/bin/python -m playwright install chromium
sudo -E ./.venv/bin/python -m playwright install-deps chromium
```

`npm install` without `--legacy-peer-deps` failed on Vite 8 while `esbuild` was `^0.25.0`. Merged PR https://github.com/waes538/canvasser/pull/1 bumps `esbuild` to `^0.27.0` on `main`. Keep `--legacy-peer-deps` in the environment install so a checkout from before that bump still installs.

`start` is `exec npm run dev`. It does not run during the environment build. On draft build `bld-20261129-5d0d25a1-42c9-48f4-85fc-08e68cb002fb`, a fresh agent had node v22.23.4, AWS CLI 2.42.5, the Python venv, and Playwright, and `/tmp/cursor/start-user/` was missing, so port 3000 stayed down. That start script runs after the environment is saved.

## What runs where

The lab coach plans in the browser. Load sample lab builds three tasks from Markdown. It does not open Canvas, call AWS, or submit a grade.

Canvas launch, Vocareum, AWS execution, and submit stay on the Python CLI. Tests: `.venv/bin/python -m unittest discover -s vocareum-aws-agent` (71 tests, no network or login) and `.venv/bin/python vocareum-aws-agent/tests/submit_path_harness.py` (a failed task still reaches submit). `run_lab.py --help` is the CLI smoke check. Do not point the CLI at Canvas unless the user asks to run their own lab.

Useful CLI flags, all forwarded by `run_lab.py`: `--labs`, `--dry-run`, `--skip-submit`, `--confirm-submit`, `--headless`, `--force-rerun`, `--inspect-dom`, `--reset-session`, `--narrate` / `--no-narrate` (narration is on by default).

## Secrets

- `browser_session/` holds Chrome cookies and login data. It is **untracked and gitignored at the repository root** — it used to be tracked (1,196 files), which left the tree permanently dirty and blocked `git pull --rebase`. Never commit a profile, never read its cookies.
- Planning defaults to local Ollama (`LLM_PROVIDER=ollama`, `qwen2.5-coder:7b`); no cloud key is needed and a stray `GEMINI_API_KEY` no longer selects Gemini. The recorded Monitoring Infrastructure run failed with Gemini `401 UNAUTHENTICATED`, which is why the default moved local-first.
- Canvas access is the user's browser session, not an env var. `--reset-session` deletes the profile so Canvas and AWS ask for a sign-in again.

## Vocareum UI facts

These cost real runs to learn; treat them as the map.

- **Two builds.** One toolbar has `Details ▾` (popover with submission counts and an `AWS: [Show]` row that opens a Credentials modal); another has `AWS Details` (drawer with `AWS CLI: [Show]`, `SSH key`, `LabRegion`). Identify a panel by whether it offers an AWS-labelled `Show`, never by its name.
- The drawer's **SSH key Show** is the trap: it reveals a private key and leaves the credentials block empty. Match a Show whose row mentions aws and not ssh key, and accept both `AWS:` and `AWS CLI:` labels.
- Keys may render into `textarea`/`pre`, so body text can be empty while the keys are on screen. Read input values and frame HTML.
- Readiness: `Lab status: ready` vs `Lab status: in creation` in the Start Lab modal beats the clock; `--:--` and `00:00` mean not ready.
- **Submit does not end the lab.** End Lab (plus its confirm dialog) releases the sandbox and the account slot. Wait for the grade, then End Lab, then wait again before returning or starting the next lab; the toolbar drops clicks while it is busy. `Total allowed: 20` means Start Lab stays visible even for a finished lab, so its presence proves nothing.
- Completion: Canvas often never marks the LTI item submitted. Accept any full-marks fraction, `submitted`, `graded`, and Vocareum's `Submission count: N` — which lives behind the Details control, not in the body. Record a lab found already graded so the picker stops offering it.
- `You must first log out before logging into a different AWS account` is a stale AWS session in the reused profile, not a broken lab. Expire `.aws.amazon.com` / `signin.aws.amazon.com` / `.amazonaws.com` cookies (keep `.instructure.com`), and retry once after following the logout link.
- A credential failure writes `logs/debug_credentials_<ts>/` (frame HTML plus a control inventory); `--inspect-dom` logs each frame's state lines and each Canvas module row's class, text and aria labels.

## Verify

```bash
npm run lint
npm run build
./.venv/bin/python -m unittest discover -s vocareum-aws-agent
```

Open `http://127.0.0.1:3000/`. An empty plan shows an error. Load sample lab shows "Monitor a static site" with three tasks, and long commands wrap inside the panel.
