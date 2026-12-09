"""The contract between what a repair stores and what the metrics read.

`patches.store_errors` belongs to the package; `_read_stage_errors` and
`_error_line` belong to the harness. Nothing enforces the format between
them, and a mismatch would surface as a mid-batch crash or -- worse --
silently wrong fixed/unfixed/new counts. This pins it from both sides.
"""

from update_workflow.maven import parse_maven_errors
from update_workflow.patches import store_errors

from evaluation.batch import _error_line, _read_stage_errors, _read_stage_files

LOG = """\
[INFO] Compiling 3 source files
[ERROR] /demo/src/main/java/com/example/Client.java:[42,17] cannot find symbol
  symbol:   method build()
  location: class com.example.Builder
[ERROR] /demo/src/main/java/com/example/Client.java:[57,9] incompatible types
[INFO] BUILD FAILURE
"""

STORED_NAME = "demo_src_main_java_com_example_Client.java.txt"


def test_store_errors_round_trips_to_the_batch_reader(tmp_path):
    """What store_errors writes is exactly what the metrics reader parses."""
    log = tmp_path / "maven.log"
    log.write_text(LOG, encoding="utf-8")
    patch_folder = tmp_path / "patch1"

    store_errors(patch_folder, "prefix", parse_maven_errors(log))

    assert _read_stage_files(patch_folder, "prefix") == [
        "/demo/src/main/java/com/example/Client.java"
    ]
    stored = _read_stage_errors(patch_folder, "prefix")
    # Keyed on the full path, not the base name -- see the collision test.
    assert set(stored) == {STORED_NAME}
    # Every stored line must carry the "<line>:<message>" shape the metrics
    # reader requires, or _error_line raises mid-batch.
    for line in stored[STORED_NAME]:
        head, separator, _ = line.partition(":")
        assert separator and head.isdigit()
        # _error_line is what the metrics actually call; it raises on a
        # malformed entry rather than miscounting.
        assert _error_line(line)[0] == int(head)
