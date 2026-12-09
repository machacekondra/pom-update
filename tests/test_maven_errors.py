"""Maven error-log parsing and patch-folder bookkeeping."""

from update_workflow.maven import parse_maven_errors
from update_workflow.patches import initialize_patch_folder, store_errors

LOG = """\
[INFO] Compiling 3 source files
[ERROR] /demo/src/main/java/com/example/Client.java:[42,17] cannot find symbol
  symbol:   method build()
  location: class com.example.Builder
[ERROR] /demo/src/main/java/com/example/Client.java:[57,9] incompatible types
[INFO] BUILD FAILURE
"""


def test_parses_errors_grouped_by_file(tmp_path):
    log = tmp_path / "maven.log"
    log.write_text(LOG, encoding="utf-8")

    errors = parse_maven_errors(log)

    assert list(errors) == ["/demo/src/main/java/com/example/Client.java"]
    entries = errors["/demo/src/main/java/com/example/Client.java"]
    assert [e["clientLinePosition"] for e in entries] == ["42", "57"]
    assert entries[0]["fileName"] == "Client.java"
    # The indented javac detail lines belong to the error above them.
    assert "symbol:   method build()" in entries[0]["additionalInfo"]
    assert entries[1]["additionalInfo"] == ""


def test_store_errors_round_trips_to_the_batch_reader(tmp_path):
    """_store_errors output is parsed back by batch._error_line."""
    from update_workflow.benchmark.batch import _read_stage_errors, _read_stage_files

    log = tmp_path / "maven.log"
    log.write_text(LOG, encoding="utf-8")
    patch_folder = tmp_path / "patch1"

    store_errors(patch_folder, "prefix", parse_maven_errors(log))

    assert _read_stage_files(patch_folder, "prefix") == [
        "/demo/src/main/java/com/example/Client.java"
    ]
    stored = _read_stage_errors(patch_folder, "prefix")
    # Keyed on the full path, not the base name -- see the collision test.
    assert set(stored) == {"demo_src_main_java_com_example_Client.java.txt"}
    # Every stored line must carry the "<line>:<message>" shape the metrics
    # reader requires, or _error_line raises mid-batch.
    for line in stored["demo_src_main_java_com_example_Client.java.txt"]:
        head, separator, _ = line.partition(":")
        assert separator and head.isdigit()


def test_same_named_classes_do_not_share_an_error_file(tmp_path):
    """Two Client.java in different packages used to overwrite each other.

    The survivor's error list was then counted for both files, so the
    fixed/unfixed/new metrics the benchmark reports were wrong for any
    project with a duplicated class name.
    """
    from update_workflow.benchmark.batch import _read_stage_errors

    patch_folder = tmp_path / "patch1"
    errors = {
        "/demo/src/main/java/com/example/one/Client.java": [
            {"clientLinePosition": "7", "errorMessage": "[ERROR] x:[7,1] first"}
        ],
        "/demo/src/main/java/com/example/two/Client.java": [
            {"clientLinePosition": "9", "errorMessage": "[ERROR] x:[9,1] second"}
        ],
    }

    store_errors(patch_folder, "prefix", errors)

    stored = _read_stage_errors(patch_folder, "prefix")
    assert len(stored) == 2
    assert sum(len(lines) for lines in stored.values()) == 2


def test_artifact_stem_stays_within_the_filename_limit(tmp_path):
    """A deep path must not produce a name the filesystem rejects."""
    from update_workflow.patches import MAX_STEM_LENGTH, artifact_stem

    deep = "/" + "/".join(f"package{index}" for index in range(60)) + "/Client.java"
    stem = artifact_stem(deep)

    assert len(stem) <= MAX_STEM_LENGTH
    assert stem.endswith("Client.java")
    # Truncation must stay injective, or the collision comes back.
    assert artifact_stem(deep.replace("package0", "packageX")) != stem


def test_initialize_patch_folder_increments(tmp_path):
    state = {
        "pipeline": {"outPutPatchFolder": str(tmp_path / "out")},
        "breakingUpdate": {"breakingCommit": "abc123"},
    }
    first = initialize_patch_folder(state)
    second = initialize_patch_folder(state)

    assert first.endswith("patch1")
    assert second.endswith("patch2")
