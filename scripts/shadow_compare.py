"""Compare the incremental projection with a full enumeration of one real library.

    .venv/bin/python scripts/shadow_compare.py --config-from .dev --route library
    .venv/bin/python scripts/shadow_compare.py --config-from .dev --route shared-lib:<name>

Read-only: it scans and never starts a backup, downloads no media and changes
nothing in the cloud. The session is copied into a temporary configuration (the
stored password is not), so the working instance is untouched and a dead session
ends in "login required" instead of a login attempt. The report holds counts and
opaque record tags only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import logging  # noqa: E402

# Keep request-level debug output (which would contain tokens) out of every log.
logging.basicConfig(level=logging.WARNING)

from backend.app.inventory.shadow import compare_library  # noqa: E402
from backend.app.persistence.models import Setting  # noqa: E402

# Never copied: the stored password, its key, and anything in subdirectories.
NOT_SESSION = {"apple-id-password", "master", "secrets"}


def isolated_config(source: Path, target: Path) -> int:
    """Copy session material only. Returns the number of files copied."""
    copied = 0
    for path in source.iterdir():
        if not path.is_file() or path.stem in NOT_SESSION:
            continue
        # ``icloud-account`` names the login; ``<login>.session`` and the equally
        # named extension-less cookie jar belong to the vendor session.
        if path.name == "icloud-account" or path.suffix in (".session", ""):
            shutil.copy2(path, target / path.name)
            copied += 1
    return copied


def wait_for_session(adapter, seconds=90) -> str:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        state = adapter.auth_state()
        if state == "AUTHENTICATED" or state in ("NOT_CONFIGURED", "ERROR", "PENDING_MFA"):
            return state
        time.sleep(1)
    return adapter.auth_state()


def main() -> int:
    parser = argparse.ArgumentParser(description="Shadow-compare one library (read-only).")
    parser.add_argument("--config-from", required=True, type=Path, help="configuration directory to copy the session from")
    parser.add_argument("--route", required=True, help="library | shared-lib:<name> | album:<path>")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--interval", type=float, default=0.0, help="seconds between rounds")
    parser.add_argument(
        "--sizes",
        default="original,adjusted,alternative,live_photo",
        help="photo sizes to include (the application default)",
    )
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    from backend.app.adapters.icloud.real import RealICloudAdapter
    from backend.app.domain.backup_scope import parse_scope_config, scope_targets
    from backend.app.domain.photo_size import photo_size_setting_key
    from backend.app.service import ServiceContainer

    with tempfile.TemporaryDirectory(prefix="icloudpd-shadow-") as folder:
        work = Path(folder)
        config = work / "config"
        config.mkdir(mode=0o700)
        copied = isolated_config(args.config_from, config)
        if not copied:
            print("no session files found in the configuration directory")
            return 2
        photos = work / "photos"
        photos.mkdir()

        # Automatic deltas for this throwaway database only.
        import os

        os.environ["ICLOUDPD_AUTO_DELTA"] = "*"
        adapter = RealICloudAdapter(config_dir=str(config))
        container = ServiceContainer(
            db_url=f"sqlite+pysqlite:///{work / 'shadow.db'}",
            adapter=adapter,
            storage_root_path=str(photos),
        )
        state = wait_for_session(adapter)
        if state != "AUTHENTICATED":
            print(f"login required: the copied session is {state}")
            return 3
        container.bootstrap_account()
        account_id = container.account_id
        with container.session_factory() as s, s.begin():
            sizes = [x for x in args.sizes.split(",") if x]
            s.add(Setting(key=photo_size_setting_key(account_id), value=json.dumps(sizes)))
        route_kind, _, name = args.route.partition(":")
        scope = (
            {"personal_mode": "all"}
            if route_kind == "library"
            else {"personal_mode": "albums", "personal_albums": [name]}
            if route_kind == "album"
            else {"personal_mode": "none", "shared_libraries": [name]}
        )
        container.set_scope_config(account_id, scope)
        (library,) = scope_targets(parse_scope_config(scope))
        if library.routes != [args.route]:
            print(f"route is not selectable as given; it resolves to {library.routes}")
            return 2
        report = compare_library(
            container, adapter, account_id, library, rounds=args.rounds, interval=args.interval
        )
    text = json.dumps(report, indent=2, ensure_ascii=False)
    print(text)
    if args.out:
        args.out.write_text(text)
    # Exit 0 only for a clean result: a rollout can be gated on it.
    return 0 if report["verdict"] == "consistent" else 1


if __name__ == "__main__":
    sys.exit(main())
