"""Rewriting the project's CI files for a newer JDK.

The repair builds its image for the release the rejected class file names,
so the workflow files it patches have to agree with that release -- and the
rewrite has to leave a version string that exists.
"""

import pytest

from update_workflow.repairs.java_version import (
    _update_workflow_java_versions, required_feature_release,
)


@pytest.mark.parametrize("mapped,expected", [
    ("Java 17", 17),
    ("Java 21", 21),
    ("Java 23", 23),
    # Nothing is moved below 17, including the pre-feature-release names.
    ("Java 8", 17),
    ("Java 1.4", 17),
    ("Unknown version", 17),
])
def test_the_required_release_follows_the_class_file(mapped, expected):
    assert required_feature_release(mapped) == expected


def _rewrite(tmp_path, text, version=17):
    (tmp_path / "ci.yml").write_text(text, encoding="utf-8")
    _update_workflow_java_versions(tmp_path, version)
    return (tmp_path / "ci.yml").read_text(encoding="utf-8")


def test_a_full_version_is_replaced_whole(tmp_path):
    """Matching only the leading digits turned 11.0.2 into 17.0.2."""
    assert _rewrite(tmp_path, "    java-version: 11.0.2\n") == "    java-version: 17\n"


def test_a_quoted_version_keeps_its_quotes(tmp_path):
    assert _rewrite(tmp_path, '    java-version: "8"\n') == '    java-version: "17"\n'
    assert _rewrite(tmp_path, "    java-version: '8'\n") == "    java-version: '17'\n"


def test_a_mismatched_quote_is_left_alone(tmp_path):
    assert _rewrite(tmp_path, "    java-version: '8\n") == "    java-version: '8\n"


def test_a_newer_version_is_not_lowered(tmp_path):
    assert _rewrite(tmp_path, "    java-version: 21\n") == "    java-version: 21\n"


def test_a_matrix_entry_is_one_release_not_its_components(tmp_path):
    """Splitting on `\\d+` read [11.0.2, 17] as the releases 11, 0, 2 and 17."""
    assert _rewrite(tmp_path, "    java: [11.0.2, 17, 21]\n") == "    java: [17, 21]\n"


def test_the_matrix_follows_the_required_release(tmp_path):
    assert _rewrite(tmp_path, "    java: [11, 17, 21]\n", version=21) == "    java: [21]\n"


def test_a_matrix_with_nothing_new_enough_is_left_alone(tmp_path):
    assert _rewrite(tmp_path, "    java: [8, 11]\n") == "    java: [8, 11]\n"


def test_recent_class_file_versions_are_mapped():
    """The table stopped at Java 23 while the CLI already offers 25 and 26
    images, so a newer dependency mapped to "Unknown version" and the CI
    files were then pinned to the 17 floor."""
    from update_workflow.maven import JAVA_CLASS_VERSIONS

    assert JAVA_CLASS_VERSIONS["68.0"] == "Java 24"
    assert JAVA_CLASS_VERSIONS["70.0"] == "Java 26"
    assert required_feature_release(JAVA_CLASS_VERSIONS["69.0"]) == 25
