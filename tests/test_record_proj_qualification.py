"""Exercise the qualification recorder with synthetic Unity and APK evidence."""

import hashlib
import importlib.util
import json
import subprocess
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/record_proj_qualification.py"
SPEC = importlib.util.spec_from_file_location("record_proj_qualification", SCRIPT)
RECORDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECORDER)
DATE = "2026-11-19"
OTHER_DATE = "2026-11-20"
UNITY_VERSION = "6000.4.4f1"
PROTECTED = (
    "Assets/Qualification/Probe.cs",
    "Packages/manifest.json",
    "ProjectSettings/ProjectVersion.txt",
)


def write_file(path: Path, contents: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return path


def write_json(path: Path, data: dict) -> None:
    write_file(path, json.dumps(data).encode())


@pytest.fixture
def qualification(tmp_path, monkeypatch):
    root = tmp_path / "repository"
    work = root / "build/proj-qualification"
    trial = tmp_path / "isolated-trial"
    version = f"m_EditorVersion: {UNITY_VERSION}\n".encode()
    for project in (root, trial):
        for name, content in zip(PROTECTED, (b"source\n", b"{}\n", version)):
            write_file(project / name, content)
    write_file(root / "tools/proj-qualification/unity/Probe.cs", b"source\n")
    (root / "docs/contracts").mkdir(parents=True)
    monkeypatch.setattr(RECORDER, "ROOT", root)
    monkeypatch.setattr(RECORDER, "WORK", work)
    monkeypatch.setattr(RECORDER.subprocess, "run", successful_tool)
    RECORDER.main(["--snapshot", "--date", DATE])

    fixture = b'{"results": []}\n'
    resources = {"proj.db": b"database", "fixtures.json": fixture}
    for name, data in resources.items():
        write_file(trial / "Assets/StreamingAssets/ProjQualification" / name, data)
    for platform, trial_plugin in RECORDER.TRIAL_PLUGINS.items():
        write_file(trial / trial_plugin, b"unstripped native plugin")
        bundle = work / platform / "bundle"
        plugin = write_file(
            bundle / Path(trial_plugin).name, b"unstripped native plugin"
        )
        database = write_file(bundle / "proj.db", resources["proj.db"])
        write_json(
            work / platform / "build-receipt.json",
            {
                "target": platform,
                "files": {
                    path.name: RECORDER.identity(path) for path in (plugin, database)
                },
            },
        )
    write_json(
        work / "unity-trial.json",
        {
            "project": str(trial),
            "files": RECORDER.snapshot(trial),
        },
    )
    write_file(work / "fixtures.json", fixture)
    write_json(work / "desktop-report.json", {"success": True, "database": {}})
    desktop_inputs = [work / "fixtures.json", *(work / "macos/bundle").iterdir()]
    write_json(
        work / "desktop-receipt.json",
        {
            "success": True,
            "files": {
                str(path.relative_to(root)): RECORDER.identity(path)["sha256"]
                for path in desktop_inputs
            },
        },
    )
    target = {"projectPath": str(trial)}
    write_json(
        work / "unity-editor-tests.json",
        {
            "data": {
                "target": target,
                "result": {
                    "status": "completed",
                    "summary": {"passed": 1, "failed": 0},
                },
            }
        },
    )
    write_json(
        work / "unity-editor-console.json",
        {"data": {"target": target, "result": {"entries": [], "dropped": 0}}},
    )

    for name in (
        "Packages/packages-lock.json",
        "ProjectSettings/ProjectSettings.asset",
        "ProjectSettings/SceneTemplateSettings.json",
        "Assets/Qualification.unity",
        "Assets/Qualification.unity.meta",
        "Assets/Qualification.meta",
        "Assets/Qualification/Probe.cs.meta",
    ):
        write_file(trial / name, b"generated\n")
    before = RECORDER.snapshot(trial)
    build = trial / "build"
    stamp = write_file(
        build / "build-result.txt", b"Succeeded\nErrors: 0\nWarnings: 0\n"
    )
    apk = build / "GeoX-ProjQualification.apk"
    with zipfile.ZipFile(apk, "w") as archive:
        archive.writestr("lib/arm64-v8a/libil2cpp.so", b"il2cpp")
        archive.writestr("lib/arm64-v8a/libgeox_proj_probe.so", b"native probe")
        for name, data in resources.items():
            archive.writestr("assets/ProjQualification/" + name, data)
    write_build_identity(build, before, before, apk, stamp)
    return root, work, trial, apk


def write_build_identity(
    build: Path, before: dict, after: dict, apk: Path, stamp: Path
) -> None:
    def entries(files: dict) -> list[dict]:
        return [{"path": path, "sha256": digest} for path, digest in files.items()]

    write_json(
        build / "build-identity.json",
        {
            "before": entries(before),
            "after": entries(after),
            "apkSha256": hashlib.sha256(apk.read_bytes()).hexdigest(),
            "buildResultSha256": hashlib.sha256(stamp.read_bytes()).hexdigest(),
        },
    )


def successful_tool(command: list[str], **_: object) -> subprocess.CompletedProcess:
    tool = Path(command[0]).name
    outputs = {
        "apksigner": "Verifies\n",
        "zipalign": "Verification successful\n",
        "aapt": "native-code: 'arm64-v8a'\n",
        "llvm-readelf": "AArch64\n LOAD 0x4000\n",
    }
    output = (
        "DEFAULT  1 geox_proj_probe_run\n" if "--dyn-syms" in command else outputs[tool]
    )
    return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")


def run(date: str = DATE) -> None:
    RECORDER.main(["--date", date])


def outputs(root: Path, work: Path, date: str = DATE) -> tuple[Path, Path, Path]:
    return (
        work / f"GeoX-ProjQualification-{date}.apk",
        root / f"docs/contracts/proj-qualification-{date}.json",
        root / f"docs/contracts/proj-reference-results-{date}.json",
    )


@pytest.mark.parametrize("location", ["application", "trial"])
@pytest.mark.parametrize("operation", ["added", "removed", "modified"])
@pytest.mark.parametrize("protected", PROTECTED)
def test_detects_protected_input_drift(qualification, location, operation, protected):
    root, work, trial, _ = qualification
    project = root if location == "application" else trial
    target = project / protected
    if operation == "added":
        target = write_file(target.parent / "unexpected.asset", b"unprepared addition")
    elif operation == "removed":
        target.unlink()
    else:
        target.write_bytes(b"unrestored modification")
    with pytest.raises(RuntimeError, match=f"{operation}=.*{target.name}"):
        run()
    assert not any(path.exists() for path in outputs(root, work))


def test_detects_build_mutation_even_if_restored_before_recording(qualification):
    root, work, trial, apk = qualification
    before = RECORDER.snapshot(trial)
    changed = trial / "ProjectSettings/ProjectSettings.asset"
    original = changed.read_bytes()
    changed.write_bytes(b"changed by stub build")
    write_build_identity(
        apk.parent,
        before,
        RECORDER.snapshot(trial),
        apk,
        apk.parent / "build-result.txt",
    )
    changed.write_bytes(original)
    with pytest.raises(
        RuntimeError, match=r"Trial during build.*ProjectSettings.asset"
    ):
        run()
    assert not any(path.exists() for path in outputs(root, work))


@pytest.mark.parametrize("protected", PROTECTED)
def test_detects_prepared_inputs_changed_before_build(qualification, protected):
    root, work, trial, apk = qualification
    (trial / protected).write_bytes(b"changed before build")
    before = RECORDER.snapshot(trial)
    write_build_identity(
        apk.parent, before, before, apk, apk.parent / "build-result.txt"
    )
    with pytest.raises(RuntimeError, match=f"Prepared trial.*{protected}"):
        run()
    assert not any(path.exists() for path in outputs(root, work))


@pytest.mark.parametrize(
    "generated",
    ["Packages/packages-lock.json", "ProjectSettings/SceneTemplateSettings.json"],
)
def test_rechecks_generated_inputs_after_verification(
    qualification, monkeypatch, generated
):
    root, work, trial, _ = qualification

    def tool_that_changes_input(command, **kwargs):
        (trial / generated).write_bytes(b"modified during verification")
        return successful_tool(command, **kwargs)

    monkeypatch.setattr(RECORDER.subprocess, "run", tool_that_changes_input)
    with pytest.raises(RuntimeError, match=f"Trial since build.*{generated}"):
        run()
    assert not any(path.exists() for path in outputs(root, work))


def test_keeps_verified_outputs_and_allows_generated_state(qualification):
    root, work, trial, built_apk = qualification
    for project in (root, trial):
        for area in ("Library", "Temp", "Logs"):
            write_file(project / area / "generated", b"generated state")
    attempt = work / f"attempt-{DATE}-previous"
    prior_failure = write_file(attempt / "failure.txt", b"earlier failure")

    run()
    apk, receipt_path, reference = outputs(root, work)
    receipt = json.loads(receipt_path.read_text())
    assert receipt["status"] == "device_execution_pending"
    assert receipt["questExecutionObserved"] is False
    assert receipt["unity"]["inputs"] == RECORDER.snapshot(trial)
    assert (
        receipt["apk"]["sha256"] == hashlib.sha256(built_apk.read_bytes()).hexdigest()
    )
    assert apk.read_bytes() == built_apk.read_bytes()
    assert json.loads(reference.read_text())["fixtures"] == {"results": []}
    assert prior_failure.read_bytes() == b"earlier failure"

    recorded = [path.read_bytes() for path in (apk, receipt_path, reference)]
    with pytest.raises(FileExistsError, match="existing evidence"):
        run()
    assert [path.read_bytes() for path in (apk, receipt_path, reference)] == recorded


@pytest.mark.parametrize("existing_index", [0, 1, 2])
def test_each_partial_dated_output_is_preserved(qualification, existing_index):
    root, work, _, _ = qualification
    paths = outputs(root, work)
    existing = paths[existing_index]
    existing.write_bytes(b"partial previous evidence")
    (work / "unity-trial.json").unlink()
    with pytest.raises(FileExistsError, match=existing.name):
        run()
    assert existing.read_bytes() == b"partial previous evidence"
    assert [path for path in paths if path.exists()] == [existing]
    assert not list(work.glob(f"attempt-{DATE}-*"))


def test_preserves_build_diagnostics_when_no_apk_was_produced(qualification):
    root, work, _, apk = qualification
    apk.unlink()
    result = apk.parent / "build-result.txt"
    result.write_text("Failed\nErrors: 1\nGradle failed\n")
    with pytest.raises(RuntimeError, match="Android build did not succeed"):
        run()
    (attempt,) = work.glob(f"attempt-{DATE}-*")
    assert (attempt / result.name).read_bytes() == result.read_bytes()
    assert "Android build did not succeed" in (attempt / "failure.txt").read_text()
    assert not any(path.exists() for path in outputs(root, work))


def test_preserves_tool_failure_output_and_allows_retry(qualification, monkeypatch):
    root, work, _, _ = qualification

    def broken_tool(command, **kwargs):
        return subprocess.CompletedProcess(
            command, 1, stdout="verification output", stderr="bad signature"
        )

    monkeypatch.setattr(RECORDER.subprocess, "run", broken_tool)
    with pytest.raises(subprocess.CalledProcessError):
        run()
    (attempt,) = work.glob(f"attempt-{DATE}-*")
    tool_log = attempt / "apksigner.json"
    assert json.loads(tool_log.read_text()) == {
        "exitCode": 1,
        "stdout": "verification output",
        "stderr": "bad signature",
    }
    assert not any(path.exists() for path in outputs(root, work))
    monkeypatch.setattr(RECORDER.subprocess, "run", successful_tool)
    run()
    assert json.loads(tool_log.read_text())["stderr"] == "bad signature"
    assert all(path.exists() for path in outputs(root, work))


@pytest.mark.parametrize("tamper", ["report", "apk", "missing build identity"])
def test_requires_build_time_binding(qualification, tamper):
    root, work, _, apk = qualification
    expected = {
        "report": "Android build result differs",
        "apk": "APK differs",
        "missing build identity": "Build identity missing",
    }
    if tamper == "report":
        with apk.with_name("build-result.txt").open("a") as log:
            log.write("different report\n")
    elif tamper == "apk":
        with apk.open("ab") as copied:
            copied.write(b"extra bytes after build")
    else:
        apk.with_name("build-identity.json").unlink()
    with pytest.raises(RuntimeError, match=expected[tamper]):
        run()
    assert not any(path.exists() for path in outputs(root, work))


@pytest.mark.parametrize(
    ("evidence_file", "field", "replacement", "error"),
    [
        ("macos/build-receipt.json", "files", {}, "macos native build receipt"),
        (
            "android/build-receipt.json",
            "target",
            "macos",
            "android native build receipt",
        ),
        ("desktop-receipt.json", "files", {}, "Desktop receipt differs"),
        (
            "unity-editor-tests.json",
            "data",
            {"target": {"projectPath": "/another/trial"}},
            "Unity evidence targets a different trial",
        ),
    ],
)
def test_rejects_evidence_from_other_runs(
    qualification, evidence_file, field, replacement, error
):
    root, work, _, _ = qualification
    path = work / evidence_file
    evidence = json.loads(path.read_text())
    evidence[field] = replacement
    write_json(path, evidence)
    with pytest.raises(RuntimeError, match=error):
        run()
    assert not any(path.exists() for path in outputs(root, work))


def test_rejects_native_bundle_rebuilt_after_trial_preparation(qualification):
    root, work, _, _ = qualification
    receipt = work / "android/build-receipt.json"
    evidence = json.loads(receipt.read_text())
    library = Path(RECORDER.TRIAL_PLUGINS["android"]).name
    replacement = write_file(work / "android/bundle" / library, b"recompiled plugin")
    evidence["files"][library] = RECORDER.identity(replacement)
    write_json(receipt, evidence)
    with pytest.raises(
        RuntimeError, match="android native bundle differs from the trial plugin"
    ):
        run()
    assert not any(path.exists() for path in outputs(root, work))


def test_rejects_repository_unity_harness_edited_after_preparation(qualification):
    root, work, _, _ = qualification
    (root / "tools/proj-qualification/unity/Probe.cs").write_bytes(b"different harness")
    with pytest.raises(RuntimeError, match=r"Repository Unity harness.*Probe.cs"):
        run()
    assert not any(path.exists() for path in outputs(root, work))


@pytest.mark.parametrize("stale", [None, "command", "project"])
def test_direct_pipeline_evidence_identifies_the_trial_and_command(
    qualification, stale
):
    root, work, trial, _ = qualification
    for filename, command in (
        ("unity-editor-tests.json", "test_status"),
        ("unity-editor-console.json", "console"),
    ):
        path = work / filename
        result = json.loads(path.read_text())["data"]["result"]
        write_json(
            path,
            {
                "pipelineStatus": {"projectPath": str(trial)},
                "pipelineResponse": {
                    "success": True,
                    "command": command,
                    "result": result,
                },
            },
        )
    if stale is None:
        run()
        assert all(path.exists() for path in outputs(root, work))
    else:
        path = work / "unity-editor-tests.json"
        payload = json.loads(path.read_text())
        if stale == "command":
            payload["pipelineResponse"]["command"] = "editor_status"
            error = "Unexpected Unity Pipeline command evidence"
        else:
            payload["pipelineStatus"]["projectPath"] = str(
                trial.with_name("older-trial")
            )
            error = "Unity evidence targets a different trial"
        write_json(path, payload)
        with pytest.raises(RuntimeError, match=error):
            run()
        assert not any(path.exists() for path in outputs(root, work))


def test_concurrent_recordings_cannot_claim_same_date(qualification, monkeypatch):
    root, work, _, _ = qualification
    first_started = threading.Event()
    release_first = threading.Event()
    record = RECORDER.record

    def delayed_record(*args):
        first_started.set()
        assert release_first.wait(timeout=5)
        return record(*args)

    monkeypatch.setattr(RECORDER, "record", delayed_record)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(run)
        try:
            assert first_started.wait(timeout=5)
            with pytest.raises(RuntimeError, match="recording.*in progress"):
                workers.submit(run).result(timeout=5)
        finally:
            release_first.set()
        first.result(timeout=5)
    assert len(list(work.glob(f"attempt-{DATE}-*"))) == 1
    assert all(path.exists() for path in outputs(root, work))


def test_concurrent_dates_use_separate_snapshots_and_artifacts(qualification):
    root, work, _, _ = qualification
    RECORDER.main(["--snapshot", "--date", OTHER_DATE])
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(run, DATE)
        second = workers.submit(run, OTHER_DATE)
        first.result(timeout=5)
        second.result(timeout=5)
    for date in (DATE, OTHER_DATE):
        _, receipt, _ = outputs(root, work, date)
        payload = json.loads(receipt.read_text())
        assert payload["date"] == date
        assert len(list(work.glob(f"attempt-{date}-*"))) == 1


def test_cannot_republish_after_exclusive_publication_collision(
    qualification, monkeypatch
):
    root, work, _, _ = qualification
    apk, receipt, reference = outputs(root, work)
    link = RECORDER.os.link

    def competing_writer(source, destination):
        if destination == reference:
            reference.write_bytes(b"writer won reference publication")
        link(source, destination)

    monkeypatch.setattr(RECORDER.os, "link", competing_writer)
    with pytest.raises(FileExistsError):
        run()
    assert apk.exists()
    assert not receipt.exists()
    assert reference.read_bytes() == b"writer won reference publication"
    with pytest.raises(FileExistsError):
        run()
    assert reference.read_bytes() == b"writer won reference publication"
