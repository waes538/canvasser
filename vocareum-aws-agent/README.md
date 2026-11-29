# Vocareum AWS Agent – V1

## Setup & Installation

The agent relies on **Playwright** to drive the browser and on a few optional Python packages. Follow these steps to get a working development environment on macOS:

```bash
# 1. Clone the repository (if you haven't already)
#    cd ~/workspace/vocareum-aws-agent && git clone <repo-url> vocareum-aws-agent

# 2. Enter the project directory
cd ~/workspace/vocareum-aws-agent/vocareum-aws-agent

# 3. Create a Python virtual environment (Python 3.15 required)
python3 -m venv venv
source venv/bin/activate

# 4. Install Python dependencies (skip network verification only if you know what you’re doing)
pip install -r requirements.txt   # may need --trusted-host if SSL verification fails

# 5. Install Playwright and download the browser binaries
pip install playwright
python -m playwright install   # downloads Chromium, Firefox, WebKit

# 6. Verify the installation
python -c "from playwright.sync_api import Page; print('Playwright OK')"

**Start the LLM service (Ollama)**
```bash
# 1. Launch Ollama daemon (keep it running in a terminal or background)
ollama serve &

# 2. Verify the service is reachable
curl -s http://localhost:11434/api/version | jq .version
#   → should print something like "0.1.XX"

# 3. Make sure the model you want is available (default: qwen2.5-coder:7b)
ollama list | grep qwen2.5-coder || ollama pull qwen2.5-coder:7b
```

If you run Ollama on a different host/port, set the environment variable before invoking the lab script:
```bash
export OLLAMA_BASE_URL="http://<host>:<port>"
```
```

**Common pitfalls you may encounter**
- **SSL verification errors** when `pip` contacts PyPI (e.g., `OSStatus -26276`). Ensure your system clock is correct and the macOS certificates are up‑to‑date. As a temporary workaround you can use `pip install --trusted-host pypi.org --trusted-host files.pythonhosted.org -r requirements.txt`.
- **Missing browsers** – if `python -m playwright install` fails, you can install Chromium manually via Homebrew (`brew install --cask google-chrome`) and point Playwright to it with the `PLAYWRIGHT_BROWSERS_PATH` environment variable.
- **Playwright version mismatch** – the `requirements.txt` pins `playwright>=1.48.0`. Using an older version may cause API incompatibilities.
- **Running without a virtual environment** – the global Python install may lack required packages, leading to `ModuleNotFoundError`.
- **Headless mode** – set the `HEADLESS` environment variable to `true` if you prefer no UI.  The script defaults to headful mode for easier debugging.

Once the environment is set up, proceed to the **Quick start** section below.

## Overview
This repository provides an automation agent for **Vocareum AWS labs**.  The current implementation (v1) can:

* Launch one or many labs from Canvas.
* Extract the lab instructions and temporary AWS credentials.
* Generate an execution plan using a local LLM (Ollama) or free API fallback.
* Execute the plan via AWS CLI (or boto3) and verify each task.
* Submit the lab for grading.
* Optionally provide spoken narration for each step.

The entry point for end‑users is the **`run_lab.py`** script which wraps the existing `main.py` CLI.

---

## Quick start (end‑user)
```bash
# Activate the virtual environment (once per session)
source venv/bin/activate

# Ensure the script is executable
chmod +x run_lab.py

# No --labs: prints the unsubmitted Canvas labs as a numbered list and asks which to run
./run_lab.py --narrate

# Run a single lab (dry‑run to see the plan)
./run_lab.py --labs "189-[JAWS]" --dry-run

# Run and submit automatically (with narration)
./run_lab.py --labs "189-[JAWS]" --headless --narrate

# Run multiple labs (comma‑separated list)
./run_lab.py --labs "189-[JAWS],190-[JAWS]" --skip-submit
```

### Environment variables (optional overrides)
| Variable | Description | Default |
|----------|-------------|---------|
| `HEADLESS` | Run Chromium headless (`true`/`false`). | `false` |
| `VOICE_ENABLED` | Enable narration (`true`/`false`). | `true` |
| `LLM_PROVIDER` | `ollama`, `gemini`, `openai`, `anthropic`. | `ollama` |
| `OLLAMA_BASE_URL` | URL of the Ollama daemon. | `http://localhost:11434` |
| `AWS_DEFAULT_REGION` | Default AWS region for labs. | `us-east-1` |

---

## Handoff to Agent – V2 Roadmap
### Current State
- **Core functionality** works and is covered by unit tests (`9 passed`).
- **`run_lab.py`** provides a stable user‑facing CLI.
- Optional dependencies (`playwright`, `python-dotenv`) are guarded with fall‑backs for import safety.
- Known limitation: `run_lab.py` still requires a reachable Canvas URL; a missing network/DNS will abort as shown in the dry‑run example.

### Open items / Improvements for V2
1. **Robust network handling** – graceful retries and clearer error messages when Canvas or Vocareum endpoints are unreachable.
2. **Configuration file** – support a YAML/JSON config so users do not need to rely on many environment variables.
3. **Parallel lab execution** – allow multiple labs to be processed concurrently (thread or async).
4. **Enhanced UI fallback** – deeper Shadow‑DOM traversal, fallback to image‑based OCR for inaccessible controls.
5. **Better credential handling** – securely store extracted AWS credentials in a temporary credential file with auto‑expiry.
6. **Modular planner** – expose the LLM planning as a library function so other agents can reuse it.
7. **Testing for `run_lab.py`** – add integration test that invokes the script in a mocked environment.
8. **Packaging** – create a pip‑installable package (`setup.py`/`pyproject.toml`) and CI pipeline.
9. **Documentation** – expand README with troubleshooting, contribution guide, and diagram of the workflow.

### Suggested handoff steps for the next agent
1. **Clone the repository** into the workspace (`~/workspace/vocareum-aws-agent`).
2. **Run the test suite** to verify the baseline (`./venv/bin/python -m unittest discover`).
3. **Review `run_lab.py`** – refactor argument handling if needed and expose a function `run(labs, **options)` for programmatic use.
4. **Implement V2 items** in priority order (network resilience → config file → parallelism).
5. **Update CI** to run linting, type‑checking (`mypy`), and the new integration tests.
6. **Create a version tag** (`v2.0.0`) when the feature set is complete.

---

## License
This project is provided under the MIT License.
