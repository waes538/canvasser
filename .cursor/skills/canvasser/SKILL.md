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

Canvas launch, Vocareum, AWS execution, and submit stay on the Python CLI. Tests: `.venv/bin/python -m unittest discover -s vocareum-aws-agent`. Nine tests pass without a network login. `run_lab.py --help` is the CLI smoke check. Do not point the CLI at Canvas unless the user asks to run their own lab.

## Secrets

- `browser_session/` is tracked and contains Chrome cookies and login data. Do not read, copy, or reuse those cookies. Do not commit a new profile.
- Live planning in the Python agent needs `GEMINI_API_KEY`. The recorded Monitoring Infrastructure run failed with Gemini `401 UNAUTHENTICATED`.
- Canvas access is the user's browser session, not an env var. Two recorded dry runs missed the Canvas "Load in a new window" control. Two missed Vocareum "Start Lab".

## Verify

```bash
npm run lint
npm run build
./.venv/bin/python -m unittest discover -s vocareum-aws-agent
```

Open `http://127.0.0.1:3000/`. An empty plan shows an error. Load sample lab shows "Monitor a static site" with three tasks, and long commands wrap inside the panel.
