# Python venv Setup for figma-to-android-v2

This guide sets up a Python virtual environment in the **user's current working directory**
so the figma-to-android-v2 skill can run its scripts.

## When is this needed?

The skill checks for `.venv/` in the current working directory (`pwd`).
If it doesn't exist, this guide should be followed to create one.

## Setup Steps

### 1. Verify Python 3 is available

```bash
python3 --version
```

If Python 3 is not installed:
- **macOS**: `brew install python3` or `xcode-select --install`
- **Linux**: `sudo apt install python3 python3-venv` (Debian/Ubuntu)

### 2. Create the virtual environment

```bash
python3 -m venv .venv
```

This creates `.venv/` in the current directory. Add `.venv/` to your `.gitignore`:

```bash
echo '.venv/' >> .gitignore
```

### 3. Activate the venv

```bash
source .venv/bin/activate
```

### 4. Install dependencies

The skill's `requirements.txt` is located inside the skill's `script/` directory.
You need the path to where the skill is installed.

```bash
# After the SKILL.md resolver has set SKILL_SCRIPT_DIR:
python3 -m pip install -r "$SKILL_SCRIPT_DIR/requirements.txt"

# Or provide the path manually:
# pip install -q -r /path/to/skills/figma-to-android-v2/script/requirements.txt
```

### Current dependencies

- `requests>=2.31.0` — HTTP client (used by utilities)
- `Pillow>=10.0.0` — PNG validation, preview rendering and optional pixel comparison

### 5. Verify installation

```bash
python3 -c "from PIL import Image; print('Pillow OK')"
python3 -c "import requests; print('requests OK')"
```

## Notes

- The `.venv/` is per-project. Each project directory where you use this skill gets its own venv.
- The skill scripts are **not** copied into the venv — they run from the skill's `script/` directory and use the venv's Python interpreter.
- If you move to a different project directory, you'll need a new `.venv/` there (or reuse one you already created).
- To deactivate: `deactivate`
