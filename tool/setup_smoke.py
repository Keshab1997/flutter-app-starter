#!/usr/bin/env python3
"""Local 1-click setup smoke check for `Keshab1997/flutter-app-starter`.

Runs the real `tool/setup_new_app.py` end-to-end against throwaway local copies
of the template (never a real GitHub repo, never a push) for several presets,
then verifies the generated app:

  1. `pubspec.yaml` carries **exactly one** `smart_core` git+path dependency and
     **no** legacy per-kit git-deps for the 8 pre-wired kits,
  2. the preset's optional kit deps were emitted alongside the umbrella,
  3. `lib/` + `test/` + `tool/screenshots/` contain a **single**
     `package:smart_core/smart_core.dart` import and zero legacy kit imports,
  4. the generated app passes `flutter pub get` → `flutter analyze` → its own
     `test/widget_test.dart`.

Usage:
    python3 tool/setup_smoke.py                    # both presets (default)
    python3 tool/setup_smoke.py --presets universal_ux
    python3 tool/setup_smoke.py --keep             # keep the generated dirs
    python3 tool/setup_smoke.py --no-flutter       # wiring assertions only

Exit 0 = every preset generated wiring-correct and Flutter-clean.
Stdlib only; network is used only by `flutter pub get` (read-only clones).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SETUP = REPO_ROOT / "tool" / "setup_new_app.py"

DEFAULT_PRESETS = ("universal_ux", "monetized_pro")

# The 8 kits that must now be reached through the `smart_core` umbrella.
LEGACY_CORE_KITS = (
    "app_pulse_kit",
    "bangla_kit",
    "local_vault_backup",
    "smart_crash_diagnostics_kit",
    "smart_legal_consent_kit",
    "smart_onboarding_kit",
    "smart_review_feedback",
    "smart_share_card",
)

UMBRELLA_PKG = "smart_core"
UMBRELLA_GIT_URL = "https://github.com/Keshab1997/smart_kits_lab.git"
UMBRELLA_GIT_PATH = "smart_core"

# preset -> optional kit package names the setup script must emit
EXPECTED_OPTIONAL: dict[str, tuple[str, ...]] = {
    "universal_ux": (
        "smart_app_updater_kit",
        "smart_state_views_kit",
        "smart_form_inputs_kit",
        "smart_search_filter_kit",
        "smart_permission_kit",
        "smart_help_faq_kit",
    ),
    "monetized_pro": (
        "smart_ad_kit",
        "smart_paywall_pro_kit",
        "smart_notify_kit",
        "smart_help_faq_kit",
    ),
}

BARREL_IMPORT = "import 'package:smart_core/smart_core.dart';"

COPY_IGNORE = shutil.ignore_patterns(
    ".git", ".dart_tool", "build", "*.iml", ".idea", ".gradle", "Pods"
)


class Failure(Exception):
    pass


class OutOfMemory(Exception):
    """Raised when a Flutter step was killed by the kernel OOM killer."""


OOM_MARKERS = (
    "the dart compiler exited unexpectedly",
    "out of memory",
    "outofmemoryerror",
    "killed",
)


def kernel_oom_kills(since_epoch: float | None = None) -> int:
    """Counts `Out of memory: Killed process` lines in the kernel ring buffer."""
    try:
        proc = subprocess.run(
            ["dmesg"], capture_output=True, text=True, timeout=20
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    text = (proc.stdout or "") + (proc.stderr or "")
    return sum(1 for line in text.splitlines() if "Out of memory: Killed" in line)


def looks_like_oom(lines: list[str], exit_code: int) -> bool:
    if exit_code in (-9, 137):
        return True
    blob = "\n".join(lines).lower()
    return any(marker in blob for marker in OOM_MARKERS)


def info(msg: str) -> None:
    print(f"  {msg}")


def step(msg: str) -> None:
    print(f"\n▶ {msg}")


# ---------------------------------------------------------------------------
# environment
# ---------------------------------------------------------------------------


def flutter_env() -> dict[str, str]:
    """Environment for Flutter child processes.

    Falls back to a writable HOME when the current one is unusable (some
    sandboxes ship `~/.config` as a root-owned file), and locates the SDK.
    """
    env = dict(os.environ)
    home = Path(env.get("HOME", "/tmp"))
    config = home / ".config"
    if config.exists() and not config.is_dir():
        fallback = Path(tempfile.gettempdir()) / "starter-smoke-home"
        fallback.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(fallback)
        env.pop("XDG_CONFIG_HOME", None)

    if not env.get("PUB_CACHE") and Path("/var/tmp/pub-cache").is_dir():
        env["PUB_CACHE"] = "/var/tmp/pub-cache"

    if shutil.which("flutter") is None:
        for candidate in (
            "/var/tmp/flutter/bin/flutter",
            str(home / "flutter" / "bin" / "flutter"),
        ):
            if Path(candidate).is_file():
                env["PATH"] = str(Path(candidate).parent) + os.pathsep + env.get("PATH", "")
                break
    return env


# Generous enough for a cold `flutter pub get` over 30+ git deps, tight enough
# that a wedged child can never hang the whole smoke run.
STEP_TIMEOUT = {
    "pub get": 900,
    "analyze": 900,
    # First cold compile of smart_core + 28 kits in a brand-new app: 10-25 min.
    "widget_test": 2700,
}


def run(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    label: str,
    log_path: Path | None = None,
) -> None:
    """Runs one command to completion, streaming its output to the console.

    Streaming matters: a cold `flutter test` compiles smart_core plus all 28
    kits and can sit quiet for many minutes — a silent subprocess would look
    like a hang. Every line is echoed (and optionally written to `log_path`),
    and a hard per-step timeout means a wedged child can never hang the run.
    """
    timeout = STEP_TIMEOUT.get(label, 900)
    started = time.time()
    console = sys.stderr if label == "widget_test" else sys.stdout
    print(f"  {label}: $ {' '.join(cmd)}", flush=True)

    sink = open(log_path, "w", encoding="utf-8") if log_path else None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        if sink:
            sink.close()
        raise Failure(f"{label}: could not start `{cmd[0]}`: {exc}") from None

    lines: list[str] = []

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\n")
            lines.append(line)
            if len(lines) > 400:
                del lines[: len(lines) - 400]
            print(f"    │ {line}", file=console, flush=True)
            if sink:
                sink.write(line + "\n")
                sink.flush()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        reader.join(timeout=10)
        raise Failure(
            f"{label} timed out after {timeout}s in {cwd}\n"
            f"$ {' '.join(cmd)}\nlast output:\n" + "\n".join(lines[-10:])
        ) from None
    finally:
        if sink:
            sink.close()

    elapsed = time.time() - started
    if proc.returncode != 0:
        detail = (
            f"{label} failed (exit {proc.returncode}) in {cwd}\n"
            f"$ {' '.join(cmd)}\nlast output:\n" + "\n".join(lines[-25:])
        )
        if looks_like_oom(lines, proc.returncode):
            raise OutOfMemory(detail)
        raise Failure(detail)
    tail = [ln for ln in lines[::-1] if ln.strip()]
    info(f"{label}: OK ({elapsed:.1f}s) {tail[0] if tail else ''}")


# ---------------------------------------------------------------------------
# wiring assertions
# ---------------------------------------------------------------------------


def parse_pubspec_deps(text: str) -> dict[str, str]:
    """Top-level entries under `dependencies:` -> their raw block text."""
    lines = text.splitlines()
    deps: dict[str, str] = {}
    in_deps = False
    current: str | None = None
    buf: list[str] = []
    for line in lines:
        if re.match(r"^[a-zA-Z]", line):
            if current:
                deps[current] = "\n".join(buf)
            in_deps = line.strip() == "dependencies:"
            current, buf = None, []
            continue
        if not in_deps:
            continue
        m = re.match(r"^  ([A-Za-z0-9_]+):", line)
        if m:
            if current:
                deps[current] = "\n".join(buf)
            current, buf = m.group(1), [line]
        elif current:
            buf.append(line)
    if current:
        deps[current] = "\n".join(buf)
    return deps


def check_pubspec(app_dir: Path, preset: str) -> None:
    pubspec = app_dir / "pubspec.yaml"
    if not pubspec.is_file():
        raise Failure(f"{app_dir}: pubspec.yaml missing")
    text = pubspec.read_text(encoding="utf-8")
    deps = parse_pubspec_deps(text)

    umbrella_hits = [name for name in deps if name == UMBRELLA_PKG]
    if len(umbrella_hits) != 1:
        raise Failure(
            f"{preset}: expected exactly one `{UMBRELLA_PKG}` dependency, "
            f"found {len(umbrella_hits)}"
        )
    block = deps[UMBRELLA_PKG]
    for needle in (UMBRELLA_GIT_URL, f"path: {UMBRELLA_GIT_PATH}"):
        if needle not in block:
            raise Failure(f"{preset}: `{UMBRELLA_PKG}` block missing `{needle}`")
    if block.count("git:") != 1:
        raise Failure(f"{preset}: `{UMBRELLA_PKG}` block must be a single git dep")

    legacy = [pkg for pkg in LEGACY_CORE_KITS if pkg in deps]
    if legacy:
        raise Failure(
            f"{preset}: legacy per-kit git-deps still present: {', '.join(legacy)}"
        )

    expected = set(EXPECTED_OPTIONAL[preset])
    missing = sorted(expected - set(deps))
    if missing:
        raise Failure(f"{preset}: preset kit deps missing: {', '.join(missing)}")
    for pkg in sorted(expected):
        if "git:" not in deps[pkg]:
            raise Failure(f"{preset}: optional kit `{pkg}` is not a git dependency")

    # No surprise extra kit wiring introduced by the umbrella migration.
    known = expected | {UMBRELLA_PKG, "flutter", "shared_preferences"}
    unknown_kits = [
        name
        for name in deps
        if name not in known and (name.endswith("_kit") or name.startswith("smart_"))
    ]
    if unknown_kits:
        raise Failure(f"{preset}: unexpected kit deps: {', '.join(unknown_kits)}")

    info(
        f"pubspec: 1 ✕ {UMBRELLA_PKG} git+path, 0 legacy core kits, "
        f"{len(expected)} optional kit dep(s)"
    )


def check_imports(app_dir: Path, preset: str) -> None:
    barrel_files: list[Path] = []
    legacy_hits: list[str] = []
    for folder in ("lib", "test", "tool/screenshots"):
        base = app_dir / folder
        if not base.is_dir():
            continue
        for dart in base.rglob("*.dart"):
            text = dart.read_text(encoding="utf-8")
            count = text.count(BARREL_IMPORT)
            if count:
                if count > 1:
                    raise Failure(
                        f"{preset}: {dart.relative_to(app_dir)} imports the "
                        f"umbrella {count}× (expected 1)"
                    )
                barrel_files.append(dart.relative_to(app_dir))
            for pkg in LEGACY_CORE_KITS:
                if f"package:{pkg}/" in text:
                    legacy_hits.append(f"{dart.relative_to(app_dir)} → {pkg}")
    if legacy_hits:
        raise Failure(
            f"{preset}: legacy kit imports remain: {'; '.join(sorted(legacy_hits))}"
        )
    if not barrel_files:
        raise Failure(f"{preset}: no `{BARREL_IMPORT}` import found anywhere")

    main_dart = app_dir / "lib" / "main.dart"
    main_text = main_dart.read_text(encoding="utf-8")
    if main_text.count(BARREL_IMPORT) != 1:
        raise Failure(f"{preset}: lib/main.dart must import the umbrella exactly once")

    info(
        f"imports: {len(barrel_files)} file(s) use the umbrella barrel, "
        "0 legacy kit imports"
    )


def check_generated_metadata(app_dir: Path, preset: str) -> None:
    readme = (app_dir / "README.md").read_text(encoding="utf-8")
    if UMBRELLA_PKG not in readme:
        raise Failure(f"{preset}: generated README does not mention `{UMBRELLA_PKG}`")
    pulse = json.loads((app_dir / "pulse.json").read_text(encoding="utf-8"))
    if "update" not in pulse:
        raise Failure(f"{preset}: pulse.json lost its `update` block")
    info("metadata: generated README names the umbrella, pulse.json intact")


# ---------------------------------------------------------------------------
# one preset
# ---------------------------------------------------------------------------


def run_preset(
    preset: str,
    workdir: Path,
    env: dict[str, str],
    flutter: bool,
) -> None:
    app_dir = workdir / preset
    if app_dir.exists():
        shutil.rmtree(app_dir)

    slug = preset.replace("_", "-")
    step(f"preset={preset} → generating {app_dir.name}/ ({slug}) via --local")
    # `--local DIR` stages a pristine copy of the template into DIR and configures
    # that copy: pure filesystem work, no GitHub repo, no push.
    run(
        [
            sys.executable,
            str(SETUP),
            "--local",
            str(app_dir),
            "--root",
            str(REPO_ROOT),
            "--name",
            f"Smoke {preset.replace('_', ' ').title()}",
            "--pkg",
            f"com.keshab.smoke{preset.replace('_', '')}",
            "--dart-name",
            f"smoke_{preset}",
            "--repo",
            f"Keshab1997/smoke-{slug}",
            "--lang",
            "bn",
            "--color",
            "teal",
            "--preset",
            preset,
        ],
        cwd=REPO_ROOT,
        env=env,
        label="setup_new_app",
    )

    check_pubspec(app_dir, preset)
    check_imports(app_dir, preset)
    check_generated_metadata(app_dir, preset)

    if not flutter:
        return

    step(f"preset={preset} → flutter pub get / analyze / test")
    logs = app_dir.parent / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    run(
        ["flutter", "pub", "get"],
        cwd=app_dir,
        env=env,
        label="pub get",
        log_path=logs / f"{preset}-pub-get.log",
    )
    run(
        ["flutter", "analyze", "--no-fatal-infos", "--no-fatal-warnings"],
        cwd=app_dir,
        env=env,
        label="analyze",
        log_path=logs / f"{preset}-analyze.log",
    )
    # `--reporter expanded` streams each test as it starts/finishes, so a slow
    # cold compile is visibly progress rather than an apparent hang.
    run(
        ["flutter", "test", "--reporter", "expanded", "test/widget_test.dart"],
        cwd=app_dir,
        env=env,
        label="widget_test",
        log_path=logs / f"{preset}-widget-test.log",
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Local smoke check for the 1-click setup flow (no GitHub writes)."
    )
    ap.add_argument(
        "--presets",
        default=",".join(DEFAULT_PRESETS),
        help=f"Comma-separated presets to smoke (default: {','.join(DEFAULT_PRESETS)})",
    )
    ap.add_argument(
        "--workdir",
        default=None,
        help="Scratch directory for generated apps (default: a temp dir)",
    )
    ap.add_argument("--keep", action="store_true", help="Keep the generated app dirs")
    ap.add_argument(
        "--no-flutter",
        action="store_true",
        help="Only assert the generated wiring; skip pub get / analyze / test",
    )
    args = ap.parse_args(argv)

    presets = [p.strip() for p in args.presets.split(",") if p.strip()]
    unknown = [p for p in presets if p not in EXPECTED_OPTIONAL]
    if unknown:
        print(
            f"setup_smoke: ERROR: unknown preset(s) {unknown}; "
            f"add them to EXPECTED_OPTIONAL first",
            file=sys.stderr,
        )
        return 2
    if not SETUP.is_file():
        print(f"setup_smoke: ERROR: {SETUP} not found", file=sys.stderr)
        return 1

    env = flutter_env()
    do_flutter = not args.no_flutter
    if do_flutter and shutil.which("flutter", path=env.get("PATH")) is None:
        print(
            "setup_smoke: ERROR: `flutter` not on PATH "
            "(install the SDK or pass --no-flutter)",
            file=sys.stderr,
        )
        return 2

    workdir = (
        Path(args.workdir).resolve()
        if args.workdir
        else Path(tempfile.mkdtemp(prefix="starter-smoke-"))
    )
    workdir.mkdir(parents=True, exist_ok=True)

    print(f"setup_smoke: template  {REPO_ROOT}")
    print(f"setup_smoke: scratch   {workdir}")
    print(f"setup_smoke: presets   {', '.join(presets)}")
    print(f"setup_smoke: flutter   {'on' if do_flutter else 'skipped'}")

    failures: list[tuple[str, str]] = []
    oom_steps: list[str] = []
    for preset in presets:
        try:
            run_preset(preset, workdir, env, do_flutter)
        except OutOfMemory as exc:
            oom_steps.append(f"{preset}: {str(exc).splitlines()[0]}")
            print(f"\n✗ preset={preset} OOM-KILLED\n{exc}", file=sys.stderr)
        except Failure as exc:
            failures.append((preset, str(exc)))
            print(f"\n✗ preset={preset} FAILED\n{exc}", file=sys.stderr)

    print()
    if oom_steps:
        kills = kernel_oom_kills()
        print(
            "setup_smoke: OOM — the kernel killed the Dart frontend while "
            "cold-compiling the generated app.",
            file=sys.stderr,
        )
        for line in oom_steps:
            print(f"  - {line}", file=sys.stderr)
        if kills:
            print(
                f"  kernel ring buffer reports {kills} `Out of memory: Killed` "
                "event(s) — this is a sandbox RAM limit, not a wiring bug.",
                file=sys.stderr,
            )
        print(
            "  fix: run the smoke on a machine with >=4 GB RAM (or add swap), "
            "then re-run `python3 tool/setup_smoke.py`.",
            file=sys.stderr,
        )
        print(
            f"  wiring assertions alone: python3 tool/setup_smoke.py --no-flutter "
            f"— {'all presets green' if not failures else 'see failures above'}"
        )
    if failures:
        for preset, msg in failures:
            print(f"setup_smoke: FAIL {preset}: {msg.splitlines()[0]}", file=sys.stderr)
        print(f"setup_smoke: FAIL ({len(failures)}/{len(presets)} presets)")
        return 1
    if oom_steps:
        print(
            f"setup_smoke: FAIL ({len(oom_steps)}/{len(presets)} presets "
            "OOM-killed at the flutter test step)"
        )
        return 1

    print(f"setup_smoke: OK ({len(presets)}/{len(presets)} presets green)")
    if not args.keep:
        shutil.rmtree(workdir, ignore_errors=True)
    else:
        print(f"setup_smoke: kept {workdir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
