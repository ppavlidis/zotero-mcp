#!/usr/bin/env python3
"""Cross-platform credential loader for vault automation scripts.

Loads API keys into os.environ using a priority chain:
  1. Already set in environment (no-op)
  2. macOS Keychain (via `security` CLI)
  3. .env file (~/.vault-env or $VAULT_PATH/.env)
  4. Windows Credential Manager (via `cmdkey` / keyring library)

Usage as a module:
    import load_credentials
    load_credentials.load()  # populates os.environ

Usage from shell (prints export statements):
    eval $(python3 load_credentials.py)
"""
import os
import platform
import subprocess
import sys


REQUIRED_KEYS = [
    "ZOTERO_API_KEY",
    "ZOTERO_USER_ID",
    "OPENAI_API_KEY",
]

OPTIONAL_KEYS = [
    "UNPAYWALL_EMAIL",
    "ANTHROPIC_API_KEY",
    "SEMANTIC_SCHOLAR_API_KEY",
    "THUNDERBIRD_ALERTS_MBOX",
]


def _from_macos_keychain(key: str) -> str | None:
    """Read a credential from macOS Keychain."""
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", key, "-w"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


def _from_env_file(key: str) -> str | None:
    """Read a credential from a .env file."""
    vault = os.environ.get("VAULT_PATH", "")
    candidates = [
        os.path.expanduser("~/.vault-env"),
    ]
    if vault:
        candidates.append(os.path.join(vault, ".env"))

    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k.strip() == key:
                        # Strip optional surrounding quotes
                        v = v.strip().strip("'\"")
                        if v:
                            return v
        except OSError:
            continue
    return None


def _from_windows_credential_manager(key: str) -> str | None:
    """Read a credential from Windows Credential Manager via keyring."""
    try:
        import keyring
        val = keyring.get_password("vault-automation", key)
        if val:
            return val
    except (ImportError, Exception):
        pass
    return None


def _load_one(key: str) -> str | None:
    """Try all credential sources for a single key."""
    # Already in environment
    val = os.environ.get(key)
    if val:
        return val

    system = platform.system()

    if system == "Darwin":
        val = _from_macos_keychain(key)
        if val:
            return val

    val = _from_env_file(key)
    if val:
        return val

    if system == "Windows":
        val = _from_windows_credential_manager(key)
        if val:
            return val

    return None


def load(keys: list[str] | None = None, quiet: bool = False) -> dict[str, str]:
    """Load credentials into os.environ. Returns dict of loaded keys."""
    if keys is None:
        keys = REQUIRED_KEYS + OPTIONAL_KEYS

    loaded = {}
    missing = []

    for key in keys:
        val = _load_one(key)
        if val:
            os.environ[key] = val
            loaded[key] = val
        elif key in REQUIRED_KEYS:
            missing.append(key)

    if missing and not quiet:
        print(
            f"WARNING: missing required credentials: {', '.join(missing)}",
            file=sys.stderr,
        )
        print(
            "Set them via:\n"
            "  macOS:   security add-generic-password -a \"$USER\" -s KEY_NAME -w \"value\"\n"
            "  Linux:   echo 'KEY_NAME=value' >> ~/.vault-env && chmod 600 ~/.vault-env\n"
            "  Windows: pip install keyring && python -c \"\n"
            "    import keyring; keyring.set_password('vault-automation', 'KEY_NAME', 'value')\"",
            file=sys.stderr,
        )

    return loaded


if __name__ == "__main__":
    # When called from shell, print export statements
    loaded = load(quiet="--quiet" in sys.argv)
    for key, val in loaded.items():
        # Shell-safe quoting
        safe_val = val.replace("'", "'\\''")
        print(f"export {key}='{safe_val}'")
