"""Build tdjson.dll (Windows x64) from a pinned TDLib commit plus local patches.

Pipeline:
  1. clone/fetch github.com/tdlib/td into the work dir and check out a pinned commit
     (default: TDLib 1.8.72, the version of the `tdjson` PyPI wheel tgdl uses);
  2. apply every `patches/*.patch` in name order (`git apply`, all-or-nothing);
  3. install OpenSSL, zlib and gperf with vcpkg (static libraries, dynamic CRT);
  4. configure and build the `tdjson` target with CMake + Ninja inside the MSVC x64
     environment (Visual Studio 2022 / Build Tools, located with vswhere);
  5. load the result, check `getOption("version")` and copy it to the dist dir.

Only the Python standard library is used. Run `python build_tdjson.py --dry-run` first: it
checks the toolchain and prints the plan without downloading or building anything.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
TDLIB_REPO = "https://github.com/tdlib/td.git"
#: "Update version to 1.8.72." — the commit the `tdjson` 1.8.72 wheel was built from.
DEFAULT_REF = "13dc0eb1222c037858df722cb0141ec436bb23b2"
DEFAULT_VERSION = "1.8.72"
DEFAULT_TRIPLET = "x64-windows-static-md"  # static OpenSSL/zlib, dynamic MSVC runtime
VCPKG_PACKAGES = ("gperf", "openssl", "zlib")
CLONE_MARKER = ".tdlib-stream-clone"  # marks a clone this script owns (safe to reset/clean)
STAMP_FILE = ".tdlib-stream-state"  # ref + patches the tree was last prepared with
VSWHERE = Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / (
    r"Microsoft Visual Studio\Installer\vswhere.exe"
)


class BuildError(RuntimeError):
    pass


@dataclass
class Toolchain:
    vs_path: Path
    vcvars: Path
    env: dict[str, str]  # environment after vcvars64.bat
    cmake: str
    ninja: str
    vcpkg: Path


# ─── helpers ──────────────────────────────────────────────────


def say(msg: str) -> None:
    print(f"==> {msg}", flush=True)


def run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    print("    $ " + subprocess.list2cmdline(cmd), flush=True)
    result = subprocess.run(cmd, cwd=cwd, env=env, check=False)
    if result.returncode != 0:
        raise BuildError(f"command failed with exit code {result.returncode}: {cmd[0]}")


def capture(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(cmd, cwd=cwd, env=env, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise BuildError(f"{cmd[0]} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def total_ram_gib() -> float:
    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = MemoryStatusEx()
    status.dwLength = ctypes.sizeof(MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
        return 8.0
    return status.ullTotalPhys / 2**30


def default_jobs() -> int:
    # Several TDLib translation units need 2-3 GiB each under MSVC; don't overcommit RAM.
    return max(1, min(os.cpu_count() or 1, int(total_ram_gib() // 3)))


# ─── toolchain discovery ──────────────────────────────────────


def find_visual_studio() -> Path:
    if not VSWHERE.exists():
        raise BuildError("vswhere.exe not found: install Visual Studio 2022 or Build Tools with C++.")
    out = capture(
        [
            str(VSWHERE),
            "-latest",
            "-products",
            "*",
            "-requires",
            "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
            "-format",
            "json",
        ]
    )
    installs = json.loads(out or "[]")
    if not installs:
        raise BuildError("No Visual Studio install with the C++ x64 toolset (VC.Tools.x86.x64).")
    return Path(installs[0]["installationPath"])


def vcvars_environment(vcvars: Path) -> dict[str, str]:
    """Environment produced by vcvars64.bat, captured through a temporary batch file."""
    with tempfile.TemporaryDirectory() as tmp:
        bat = Path(tmp) / "env.bat"
        bat.write_text(f'@call "{vcvars}" >nul\r\n@set\r\n', encoding="mbcs")
        out = capture(["cmd", "/d", "/c", str(bat)])
    env: dict[str, str] = {}
    for line in out.splitlines():
        key, sep, value = line.partition("=")
        if sep and key:
            env[key] = value
    if "VCToolsInstallDir" not in env:
        raise BuildError(f"vcvars64.bat did not set up the MSVC environment ({vcvars}).")
    return env


def find_tool(name: str, env: dict[str, str], vs_path: Path, bundled: str) -> str:
    found = shutil.which(name, path=env.get("PATH") or env.get("Path"))
    if found:
        return found
    candidate = vs_path / bundled
    if candidate.exists():
        return str(candidate)
    raise BuildError(f"{name} not found (install the 'C++ CMake tools for Windows' component).")


def find_vcpkg(explicit: str | None) -> Path:
    candidates = [explicit, os.environ.get("VCPKG_ROOT"), r"C:\vcpkg", str(Path.home() / "vcpkg")]
    for c in candidates:
        if c and (Path(c) / "vcpkg.exe").exists():
            return Path(c)
    raise BuildError("vcpkg not found: pass --vcpkg or set VCPKG_ROOT (https://vcpkg.io).")


def discover_toolchain(vcpkg_hint: str | None) -> Toolchain:
    vs_path = find_visual_studio()
    vcvars = vs_path / r"VC\Auxiliary\Build\vcvars64.bat"
    if not vcvars.exists():
        raise BuildError(f"vcvars64.bat missing in {vs_path}")
    env = vcvars_environment(vcvars)
    vcpkg = find_vcpkg(vcpkg_hint)
    env["VCPKG_ROOT"] = str(vcpkg)  # vcvars points it at Visual Studio's bundled vcpkg
    cmake_dir = r"Common7\IDE\CommonExtensions\Microsoft\CMake"
    cmake = find_tool("cmake", env, vs_path, cmake_dir + r"\CMake\bin\cmake.exe")
    ninja = find_tool("ninja", env, vs_path, cmake_dir + r"\Ninja\ninja.exe")
    return Toolchain(vs_path, vcvars, env, cmake, ninja, vcpkg)


# ─── build steps ──────────────────────────────────────────────


def source_stamp(ref: str, patches: list[Path]) -> str:
    """Identifies a prepared source tree: the TDLib ref plus the exact content of every patch."""
    digest = hashlib.sha256(ref.encode())
    for patch in patches:
        digest.update(patch.name.encode())
        digest.update(patch.read_bytes())
    return digest.hexdigest()


def prepare_source(src: Path, ref: str, patches: list[Path]) -> None:
    if not src.exists():
        say(f"Cloning {TDLIB_REPO}")
        src.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--filter=blob:none", "--no-checkout", TDLIB_REPO, str(src)])
        (src / ".git" / CLONE_MARKER).write_text("owned by build_tdjson.py\n", encoding="utf-8")
    elif not (src / ".git" / CLONE_MARKER).exists():
        raise BuildError(f"{src} exists but was not created by this script; refusing to reset it.")

    stamp_file = src / ".git" / STAMP_FILE
    stamp = source_stamp(ref, patches)
    if stamp_file.exists() and stamp_file.read_text(encoding="utf-8").strip() == stamp:
        # Leaving the tree untouched keeps file times stable, so Ninja rebuilds only what changed.
        say("Source tree already prepared for this ref and these patches")
        return
    stamp_file.unlink(missing_ok=True)

    say(f"Checking out {ref}")
    # Patches use LF line endings: never let Git convert the checkout to CRLF.
    run(["git", "config", "core.autocrlf", "false"], cwd=src)
    run(["git", "fetch", "--quiet", "origin"], cwd=src)
    run(["git", "checkout", "--quiet", "--force", "--detach", ref], cwd=src)
    # Re-create every tracked file: drops old patches and applies the line-ending setting above.
    run(["git", "rm", "-rq", "--cached", "."], cwd=src)
    run(["git", "reset", "--quiet", "--hard", ref], cwd=src)
    run(["git", "clean", "-fdxq"], cwd=src)  # files added by previously applied patches
    for patch in patches:
        say(f"Applying {patch.name}")
        run(["git", "apply", "--check", str(patch)], cwd=src)
        run(["git", "apply", "--whitespace=nowarn", str(patch)], cwd=src)
    stamp_file.write_text(stamp + "\n", encoding="utf-8")


def install_dependencies(tc: Toolchain, triplet: str) -> Path:
    say(f"Installing {', '.join(VCPKG_PACKAGES)} with vcpkg ({triplet})")
    run([str(tc.vcpkg / "vcpkg.exe"), "install", *[f"{p}:{triplet}" for p in VCPKG_PACKAGES]], env=tc.env)
    return tc.vcpkg / "installed" / triplet


def configure_and_build(tc: Toolchain, src: Path, build: Path, triplet: str, jobs: int) -> Path:
    gperf = tc.vcpkg / "installed" / triplet / "tools" / "gperf" / "gperf.exe"
    cfg = [
        tc.cmake,
        "-S",
        str(src),
        "-B",
        str(build),
        "-G",
        "Ninja",
        f"-DCMAKE_MAKE_PROGRAM={tc.ninja}",
        "-DCMAKE_BUILD_TYPE=Release",
        f"-DCMAKE_TOOLCHAIN_FILE={tc.vcpkg / 'scripts' / 'buildsystems' / 'vcpkg.cmake'}",
        f"-DVCPKG_TARGET_TRIPLET={triplet}",
    ]
    if gperf.exists():
        cfg.append(f"-DGPERF_EXECUTABLE={gperf}")
    say("Configuring TDLib")
    run(cfg, env=tc.env)
    say(f"Building tdjson ({jobs} parallel jobs; this takes a while)")
    run([tc.cmake, "--build", str(build), "--target", "tdjson", "--parallel", str(jobs)], env=tc.env)
    dll = build / "tdjson.dll"
    if not dll.exists():
        matches = sorted(build.rglob("tdjson.dll"))
        if not matches:
            raise BuildError("build finished but tdjson.dll was not found")
        dll = matches[0]
    return dll


def verify(dll: Path, expected_version: str | None, expect_methods: list[str]) -> str:
    lib = ctypes.CDLL(str(dll))
    lib.td_execute.restype = ctypes.c_char_p
    lib.td_execute.argtypes = [ctypes.c_char_p]
    raw = lib.td_execute(json.dumps({"@type": "getOption", "name": "version"}).encode())
    version = json.loads(raw or b"{}").get("value", "?")
    if expected_version and version != expected_version:
        raise BuildError(f"built TDLib reports version {version}, expected {expected_version}")
    data = dll.read_bytes()
    missing = [m for m in expect_methods if m.encode() not in data]
    if missing:
        raise BuildError(f"methods missing from the build (patch not applied?): {', '.join(missing)}")
    return version


# ─── CLI ──────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--ref", default=DEFAULT_REF, help="TDLib commit/tag to build (default: 1.8.72)")
    p.add_argument(
        "--expect-version", default=DEFAULT_VERSION, help="version the build must report ('' to skip)"
    )
    p.add_argument("--patches", type=Path, default=HERE / "patches", help="directory with *.patch files")
    p.add_argument("--work-dir", type=Path, default=HERE / "work", help="clone + build directory")
    p.add_argument("--dist", type=Path, default=HERE / "dist", help="where tdjson.dll is copied")
    p.add_argument("--vcpkg", help="vcpkg root (default: VCPKG_ROOT, C:\\vcpkg, ~/vcpkg)")
    p.add_argument("--triplet", default=DEFAULT_TRIPLET)
    p.add_argument("--jobs", type=int, default=default_jobs())
    p.add_argument(
        "--expect-method",
        action="append",
        default=[],
        help="TDLib method name that must exist in the build, e.g. readFileRemotePart",
    )
    p.add_argument("--dry-run", action="store_true", help="check the toolchain and print the plan only")
    args = p.parse_args(argv)

    if sys.platform != "win32":
        print("This script builds the Windows x64 tdjson.dll; run it on Windows.", file=sys.stderr)
        return 2
    try:
        patches = sorted(args.patches.glob("*.patch")) if args.patches.is_dir() else []
        tc = discover_toolchain(args.vcpkg)
        say("Toolchain")
        print(f"    Visual Studio : {tc.vs_path}")
        print(f"    MSVC          : {tc.env.get('VCToolsVersion', '?')}")
        print(f"    CMake         : {tc.cmake}")
        print(f"    Ninja         : {tc.ninja}")
        print(f"    vcpkg         : {tc.vcpkg}  (triplet {args.triplet})")
        print(f"    jobs          : {args.jobs}  (RAM {total_ram_gib():.0f} GiB)")
        say("Plan")
        print(f"    TDLib ref     : {args.ref}")
        print(f"    patches       : {', '.join(x.name for x in patches) or '(none: vanilla TDLib)'}")
        print(f"    work dir      : {args.work_dir}")
        print(f"    output        : {args.dist / 'tdjson.dll'}")
        if args.dry_run:
            say("Dry run: nothing downloaded or built.")
            return 0

        src, build = args.work_dir / "td", args.work_dir / "build"
        prepare_source(src, args.ref, patches)
        install_dependencies(tc, args.triplet)
        dll = configure_and_build(tc, src, build, args.triplet, args.jobs)
        version = verify(dll, args.expect_version or None, args.expect_method)
        args.dist.mkdir(parents=True, exist_ok=True)
        target = args.dist / "tdjson.dll"
        shutil.copy2(dll, target)
        say(f"Built TDLib {version}: {target}")
        print('    Use it in tgdl: set "tdjson_path" in tgdl-py/config.json (or env TGDL_TDJSON) to it.')
        return 0
    except BuildError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
