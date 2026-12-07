"""Failure classification from Maven logs.

These lock in the categories the Python classifier took over from the
deleted Java FailureCategoryExtract: same patterns, same first-match-wins
ordering, same UNKNOWN_FAILURE fallback.
"""

import pytest

from update_workflow.actions import classify_log

CASES = [
    ("JAVA_VERSION_FAILURE",
     "[ERROR] bad class file: class file has wrong version 61.0, should be 55.0"),
    ("TEST_FAILURE", "[ERROR] Tests run: 12, Failures: 1, Errors: 0"),
    ("WERROR_FAILURE", "[ERROR] warnings found and -Werror specified"),
    ("COMPILATION_FAILURE", "[INFO] COMPILATION ERROR :"),
    ("BUILD_SUCCESS", "[INFO] BUILD SUCCESS"),
    ("ENFORCER_FAILURE",
     "Failed to execute goal org.apache.maven.plugins:maven-enforcer-plugin:3.0.0:enforce"),
    ("DEPENDENCY_RESOLUTION_FAILURE",
     "[ERROR] Could not resolve dependencies for project io.github.projectlightpath:demo:jar:1.0"),
    ("DEPENDENCY_LOCK_FAILURE",
     "Failed to execute goal se.vandmo:dependency-lock-maven-plugin:1.0:check"),
    ("UNKNOWN_FAILURE", "[INFO] nothing of interest here"),
]


@pytest.mark.parametrize("expected,line", CASES, ids=[c[0] for c in CASES])
def test_classify_log(tmp_path, expected, line):
    log = tmp_path / "maven.log"
    log.write_text(line, encoding="utf-8")
    assert classify_log(log) == expected


def test_java_version_wins_over_build_success(tmp_path):
    """Ordering matters: patterns are tried in sequence, first match wins.

    A log can contain BUILD SUCCESS text from an earlier reactor module and
    still have failed, so the specific failure has to be matched first.
    """
    log = tmp_path / "maven.log"
    log.write_text(
        "[INFO] BUILD SUCCESS\n"
        "[ERROR] class file has wrong version 61.0, should be 55.0\n",
        encoding="utf-8",
    )
    assert classify_log(log) == "JAVA_VERSION_FAILURE"


def test_undecodable_bytes_do_not_raise(tmp_path):
    log = tmp_path / "maven.log"
    log.write_bytes(b"[INFO] BUILD SUCCESS \xff\xfe invalid utf-8")
    assert classify_log(log) == "BUILD_SUCCESS"
