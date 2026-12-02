#!/usr/bin/env python3
"""Verify the isolated APK and record local qualification evidence, without acceptance.

Run after the native builds, desktop probe, Unity Edit Mode test and Android build.
Device execution stays explicitly pending until separately observed on a Quest.
"""

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
import zipfile
from collections.abc import Iterable
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "build/proj-qualification"
PROTECTED_AREAS = ("Assets", "Packages", "ProjectSettings")
TRIAL_APK = "GeoX-ProjQualification.apk"
TRIAL_SCENE = "Assets/Qualification.unity"
TRIAL_HARNESS = "Assets/Qualification/"
TRIAL_RESOURCES = "Assets/StreamingAssets/ProjQualification/"
TRIAL_PLUGINS = {
    "macos": "Assets/Plugins/macOS/libgeox_proj_probe.dylib",
    "android": "Assets/Plugins/Android/arm64-v8a/libgeox_proj_probe.so",
}
HARNESS_SOURCES = "tools/proj-qualification/unity/"
# Unity 6 generates these settings when it opens the sparse qualification project.
# After initialization, each one is protected by the before/after build snapshots.
TRIAL_GENERATED = {
    "Packages/packages-lock.json",
    "ProjectSettings/SceneTemplateSettings.json",
    TRIAL_SCENE,
    *(
        f"ProjectSettings/{name}.asset"
        for name in (
            "AudioManager",
            "ClusterInputManager",
            "DynamicsManager",
            "EditorBuildSettings",
            "EditorSettings",
            "GraphicsSettings",
            "InputManager",
            "MemorySettings",
            "MultiplayerManager",
            "NavMeshAreas",
            "NetworkManager",
            "PackageManagerSettings",
            "Physics2DSettings",
            "PresetManager",
            "ProjectSettings",
            "QualitySettings",
            "TagManager",
            "TimeManager",
            "UnityConnectSettings",
            "VersionControlSettings",
            "VFXManager",
            "XRSettings",
        )
    ),
}
TRIAL_REQUIRED = {"Packages/manifest.json", "ProjectSettings/ProjectVersion.txt"}


def identity(path: Path) -> dict:
    with path.open("rb") as stream:
        return {
            "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
            "bytes": os.fstat(stream.fileno()).st_size,
        }


def read(path: Path) -> dict:
    return json.loads(path.read_text())


def write(path: Path, data: dict) -> None:
    with path.open("x") as output:
        output.write(json.dumps(data, indent=2) + "\n")


def snapshot(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): identity(path)["sha256"]
        for area in PROTECTED_AREAS
        for path in sorted((root / area).rglob("*"))
        if path.is_file()
    }


def require_unchanged(
    label: str,
    before: dict[str, str],
    after: dict[str, str],
    allowed: Iterable[str] = (),
) -> None:
    added = sorted(after.keys() - before.keys() - set(allowed))
    removed = sorted(before.keys() - after.keys())
    modified = sorted(
        name for name in before.keys() & after.keys() if before[name] != after[name]
    )
    if added or removed or modified:
        raise RuntimeError(
            f"{label} changed: added={added}, removed={removed}, modified={modified}"
        )


def verify_trial(trial: Path, prepared: dict[str, str], build: dict) -> dict[str, str]:
    if not TRIAL_REQUIRED.issubset(prepared):
        raise RuntimeError("Trial preparation evidence is missing pinned inputs")
    before, after = [
        {entry["path"]: entry["sha256"] for entry in build[phase]}
        for phase in ("before", "after")
    ]
    # Unity may generate import metadata for prepared assets and their folders.
    asset_paths = {
        Path(name)
        for name in prepared
        if name.startswith("Assets/") and not name.endswith(".meta")
    }
    asset_paths.add(Path(TRIAL_SCENE))
    metadata = {
        f"{parent.as_posix()}.meta"
        for asset in asset_paths
        for parent in (asset, *asset.parents)
        if parent.as_posix().startswith("Assets/")
    }
    require_unchanged("Prepared trial", prepared, before, TRIAL_GENERATED | metadata)
    require_unchanged("Trial during build", before, after)
    require_unchanged("Trial since build", after, snapshot(trial))
    return before


def archive_input(source: Path, attempt: Path) -> Path:
    copy = attempt / source.name
    with source.open("rb") as original, copy.open("xb") as saved:
        shutil.copyfileobj(original, saved)
    return copy


def run_tool(
    command: list[str], log: Path, environment: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    result = subprocess.run(command, capture_output=True, text=True, env=environment)
    write(
        log,
        {
            "exitCode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        },
    )
    result.check_returncode()
    return result


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="Checkpoint date, YYYY-MM-DD")
    parser.add_argument(
        "--snapshot",
        action="store_true",
        help="Create a new starting application hash map before working",
    )
    args = parser.parse_args(argv)
    date.fromisoformat(args.date)
    WORK.mkdir(parents=True, exist_ok=True)
    start = WORK / f"source-start-{args.date}.json"
    if args.snapshot:
        write(start, snapshot(ROOT))
        print(start)
        return
    apk = WORK / f"GeoX-ProjQualification-{args.date}.apk"
    receipt = ROOT / "docs/contracts" / f"proj-qualification-{args.date}.json"
    reference = receipt.with_name(f"proj-reference-results-{args.date}.json")
    with (WORK / f"record-{args.date}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"A recording for {args.date} is in progress") from error
        for path in (apk, receipt, reference):
            if os.path.lexists(path):
                raise FileExistsError(
                    f"Preserve existing evidence; choose a new date: {path}"
                )
        attempt = Path(tempfile.mkdtemp(prefix=f"attempt-{args.date}-", dir=WORK))
        try:
            record(start, attempt, apk, receipt, reference, args.date)
        except Exception:
            (attempt / "failure.txt").write_text(traceback.format_exc())
            print(f"Recording diagnostics: {attempt}", file=sys.stderr)
            raise


def verify_apk(
    apk: Path, fixture: Path, attempt: Path, version: str, inputs: dict[str, str]
) -> tuple[dict, dict]:
    android = Path(
        f"/Applications/Unity/Hub/Editor/{version}/PlaybackEngines/AndroidPlayer"
    )
    sdk_tools = android / "SDK/build-tools/36.0.0"
    llvm = android / "NDK/toolchains/llvm/prebuilt/darwin-x86_64/bin"
    environment = dict(os.environ, JAVA_HOME=str(android / "OpenJDK"))
    verification = {}
    for tool, flags in [
        ("apksigner", ["verify", "--verbose"]),
        ("zipalign", ["-c", "-P", "16", "-v", "4"]),
        ("aapt", ["dump", "badging"]),
    ]:
        result = run_tool(
            [str(sdk_tools / tool), *flags, str(apk)],
            attempt / f"{tool}.json",
            environment,
        )
        output = result.stdout
        if tool == "zipalign":
            output = output.splitlines()[-1]
        if tool == "aapt":
            output = "\n".join(
                line
                for line in output.splitlines()
                if line.startswith(
                    (
                        "package:",
                        "sdkVersion:",
                        "targetSdkVersion:",
                        "native-code:",
                        "launchable-activity:",
                        "uses-permission:",
                    )
                )
            )
        verification[tool] = {"exitCode": result.returncode, "output": output}
    with zipfile.ZipFile(apk) as archive, tempfile.TemporaryDirectory() as temp:
        libs = [
            name
            for name in archive.namelist()
            if name.startswith("lib/") and name.endswith(".so")
        ]
        if not libs or any(not name.startswith("lib/arm64-v8a/") for name in libs):
            raise RuntimeError("APK is not ARM64-only")
        if "lib/arm64-v8a/libil2cpp.so" not in libs:
            raise RuntimeError("IL2CPP player missing")
        resources = {}
        for path, digest in inputs.items():
            if not path.startswith(TRIAL_RESOURCES) or path.endswith(".meta"):
                continue
            name = path.removeprefix(TRIAL_RESOURCES)
            packaged = archive.read("assets/ProjQualification/" + name)
            packaged_digest = hashlib.sha256(packaged).hexdigest()
            if packaged_digest != digest:
                raise RuntimeError(f"Packaged resource mismatch: {name}")
            if name != fixture.name:
                resources[name] = {"sha256": packaged_digest, "bytes": len(packaged)}
        if (
            archive.read("assets/ProjQualification/fixtures.json")
            != fixture.read_bytes()
        ):
            raise RuntimeError("Packaged fixture mismatch")
        native = Path(temp) / "libgeox_proj_probe.so"
        native.write_bytes(archive.read("lib/arm64-v8a/libgeox_proj_probe.so"))
        elf = run_tool(
            [str(llvm / "llvm-readelf"), "-h", "-l", "-d", str(native)],
            attempt / "llvm-readelf.json",
        ).stdout
        symbols = run_tool(
            [str(llvm / "llvm-readelf"), "--dyn-syms", str(native)],
            attempt / "llvm-readelf-dyn-syms.json",
        ).stdout
        defined = [
            line.split()[-1]
            for line in symbols.splitlines()
            if "DEFAULT" in line and " UND " not in line
        ]
        if defined != ["geox_proj_probe_run"]:
            raise RuntimeError("Unexpected public native ABI")
        if "AArch64" not in elf or any(
            "0x4000" not in line
            for line in elf.splitlines()
            if line.strip().startswith("LOAD")
        ):
            raise RuntimeError("Unexpected native architecture/page alignment")
        verification["native"] = {
            **identity(native),
            "definedExports": defined,
            "elf": elf,
            "libraries": libs,
        }
    return verification, resources


def verify_native_builds(trial: Path, attempt: Path, resources: dict) -> dict:
    receipts = {}
    for target, trial_plugin in TRIAL_PLUGINS.items():
        bundle = WORK / target / "bundle"
        archived = attempt / target
        archived.mkdir()
        receipt = read(archive_input(bundle.parent / "build-receipt.json", archived))
        actual = {
            path.name: identity(path)
            for path in sorted(bundle.iterdir())
            if path.is_file()
        }
        if receipt["target"] != target or receipt["files"] != actual:
            raise RuntimeError(f"{target} native build receipt differs from the bundle")
        library = Path(trial_plugin).name
        if actual[library] != identity(trial / trial_plugin):
            raise RuntimeError(f"{target} native bundle differs from the trial plugin")
        if target == "android" and resources != {
            name: value for name, value in actual.items() if name != library
        }:
            raise RuntimeError("Android native bundle resources differ from the APK")
        receipts[target] = receipt
    return receipts


def verify_desktop(desktop: dict, native: dict, fixture: Path) -> None:
    macos_bundle = WORK / "macos/bundle"
    probe = Path(TRIAL_PLUGINS["macos"]).name
    expected = {
        str((WORK / fixture.name).relative_to(ROOT)): identity(fixture)["sha256"],
        **{
            str((macos_bundle / name).relative_to(ROOT)): native["macos"]["files"][
                name
            ]["sha256"]
            for name in (probe, "proj.db")
        },
    }
    if desktop["files"] != expected:
        raise RuntimeError(
            "Desktop receipt differs from the verified fixture or native bundle"
        )


def unity_evidence(name: str, expected: str, trial: Path, attempt: Path) -> dict:
    captured = read(archive_input(WORK / name, attempt))
    if "data" in captured:
        command = captured["data"]
        target = command["target"]
    else:
        # Older Pipeline versions expose the structured response over /api/exec.
        command = captured["pipelineResponse"]
        target = captured["pipelineStatus"]
        if command["command"] != expected or command["success"] is not True:
            raise RuntimeError(f"Unexpected Unity Pipeline command evidence: {name}")
    if Path(target["projectPath"]).resolve() != trial.resolve():
        raise RuntimeError(f"Unity evidence targets a different trial: {name}")
    result = command["result"]
    return json.loads(result) if isinstance(result, str) else result


def record(
    start: Path,
    attempt: Path,
    output_apk: Path,
    destination: Path,
    reference_path: Path,
    checkpoint_date: str,
) -> None:
    trial_record = read(archive_input(WORK / "unity-trial.json", attempt))
    trial = Path(trial_record["project"])
    trial_build = trial / "build"
    build_result_path = archive_input(trial_build / "build-result.txt", attempt)
    build_result = build_result_path.read_text()
    if not build_result.startswith("Succeeded\nErrors: 0\n"):
        raise RuntimeError("Android build did not succeed without errors")
    build_identity_path = trial_build / "build-identity.json"
    if not build_identity_path.is_file():
        raise RuntimeError(
            "Build identity missing; run the updated Unity trial to qualify a new APK"
        )
    build = read(archive_input(build_identity_path, attempt))
    if identity(build_result_path)["sha256"] != build["buildResultSha256"]:
        raise RuntimeError("Android build result differs from build-time identity")
    start_copy = archive_input(start, attempt)
    before = read(start_copy)
    require_unchanged("Application source", before, snapshot(ROOT))
    inputs = verify_trial(trial, trial_record["files"], build)
    version = (
        (trial / "ProjectSettings/ProjectVersion.txt")
        .read_text()
        .splitlines()[0]
        .split(": ")[1]
    )
    apk = archive_input(trial_build / TRIAL_APK, attempt)
    apk_identity = identity(apk)
    if apk_identity["sha256"] != build["apkSha256"]:
        raise RuntimeError("APK differs from build-time identity")
    fixture = archive_input(WORK / "fixtures.json", attempt)
    verification, resources = verify_apk(apk, fixture, attempt, version, inputs)
    native_builds = verify_native_builds(trial, attempt, resources)
    tests = unity_evidence("unity-editor-tests.json", "test_status", trial, attempt)
    console = unity_evidence("unity-editor-console.json", "console", trial, attempt)
    if (
        tests["status"] != "completed"
        or tests["summary"]["failed"]
        or tests["summary"]["passed"] < 1
    ):
        raise RuntimeError("Unity test did not pass")
    if console["entries"] or console["dropped"]:
        raise RuntimeError("Unity error capture is not clean")
    report = read(archive_input(WORK / "desktop-report.json", attempt))
    desktop = read(archive_input(WORK / "desktop-receipt.json", attempt))
    if not report["success"] or not desktop["success"]:
        raise RuntimeError("Desktop qualification did not pass")
    verify_desktop(desktop, native_builds, fixture)
    sources = {
        path.relative_to(ROOT).as_posix(): identity(path)
        for path in sorted((ROOT / "tools/proj-qualification").rglob("*"))
        if path.is_file()
    }
    require_unchanged(
        "Repository Unity harness",
        {
            name.removeprefix(TRIAL_HARNESS): digest
            for name, digest in trial_record["files"].items()
            if name.startswith(TRIAL_HARNESS)
        },
        {
            name.removeprefix(HARNESS_SOURCES): source["sha256"]
            for name, source in sources.items()
            if name.startswith(HARNESS_SOURCES)
        },
    )
    receipt = {
        "date": checkpoint_date,
        "bead": "geox-k1v.7.1",
        "status": "device_execution_pending",
        "productionAdoptionApproved": False,
        "questExecutionObserved": False,
        "nativeBuilds": native_builds,
        "desktop": desktop,
        "database": report["database"],
        "unity": {
            "version": version,
            "tests": tests,
            "consoleBeforeBuild": console,
            "buildResult": build_result,
            "trial": str(trial),
            "inputs": inputs,
        },
        "apk": {
            "path": str(output_apk.relative_to(ROOT)),
            **apk_identity,
            "verification": verification,
            "resources": resources,
            "fixtures": identity(fixture),
        },
        "applicationIntegrity": {
            "preExistingFiles": len(before),
            "changed": [],
            "sourceSnapshotSha256": identity(start_copy)["sha256"],
        },
        "sources": sources,
        "scripts": {
            str(p.relative_to(ROOT)): identity(p)
            for p in sorted((ROOT / "scripts").glob("*proj*.py"))
        },
    }
    reference = {"fixtures": read(fixture), "desktopResults": report}
    require_unchanged("Application source", before, snapshot(ROOT))
    require_unchanged("Trial since build", inputs, snapshot(trial))
    if identity(apk) != apk_identity:
        raise RuntimeError("APK changed during verification")
    staged_receipt = attempt / "receipt.staged.json"
    staged_reference = attempt / "reference.staged.json"
    write(staged_receipt, receipt)
    write(staged_reference, reference)
    # Hard links publish complete files exclusively. Publish the receipt last.
    os.link(apk, output_apk)
    os.link(staged_reference, reference_path)
    os.link(staged_receipt, destination)
    print(
        json.dumps(
            {
                "receipt": str(destination),
                "apk": apk_identity,
                "applicationFilesUnchanged": len(before),
                "deviceExecution": "pending",
                "diagnostics": str(attempt),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
