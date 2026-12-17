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


def test_same_named_classes_do_not_share_an_error_file(tmp_path):
    """Two Client.java in different packages used to overwrite each other.

    The survivor's error list was then counted for both files, so the
    fixed/unfixed/new metrics the benchmark reports were wrong for any
    project with a duplicated class name.
    """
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

    stored = sorted((patch_folder / "errors" / "prefix").iterdir())
    assert len(stored) == 2, "both files must get their own error list"
    assert sum(len(path.read_text(encoding="utf-8").splitlines()) for path in stored) == 2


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


def test_a_relative_error_path_keeps_its_first_segment(tmp_path):
    """The path regex used to start at the first slash in the line.

    `src/main/java/b/B.java` was recorded as `/main/java/b/B.java`, and that
    truncated key is what the patch artifacts and the harness's error
    metrics are written under.
    """
    log = tmp_path / "maven.log"
    log.write_text(
        "[ERROR] src/main/java/com/example/B.java:[9,1] cannot find symbol\n",
        encoding="utf-8",
    )

    assert list(parse_maven_errors(log)) == ["src/main/java/com/example/B.java"]


def test_an_absolute_error_path_is_unchanged(tmp_path):
    log = tmp_path / "maven.log"
    log.write_text(
        "[ERROR] /project/src/main/java/com/example/B.java:[9,1] cannot find symbol\n",
        encoding="utf-8",
    )

    assert list(parse_maven_errors(log)) == ["/project/src/main/java/com/example/B.java"]


def test_stored_errors_replace_an_earlier_snapshot_of_the_same_stage(tmp_path):
    """Entries were appended, so a second snapshot doubled the counts."""
    errors = {"/a/B.java": [{"clientLinePosition": "1", "errorMessage": "boom",
                             "additionalInfo": ""}]}
    store_errors(tmp_path, "prefix", errors)
    store_errors(tmp_path, "prefix", errors)

    stored = (tmp_path / "errors" / "prefix" / "a_B.java.txt").read_text(encoding="utf-8")
    assert stored == "1:boom\n"
