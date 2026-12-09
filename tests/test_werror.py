"""The POM edit behind the -Werror repair."""

from __future__ import annotations

from update_workflow.repairs.werror import _replace_werror_java_version

POM = """<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <!-- Keep this comment. -->
  <artifactId>demo</artifactId>
  <properties>
    <maven.compiler.source>11</maven.compiler.source>
    <maven.compiler.target>11</maven.compiler.target>
    <maven.compiler.failOnWarning>true</maven.compiler.failOnWarning>
  </properties>
  <profiles>
    <profile>
      <id>strict</id>
      <properties>
        <maven.compiler.failOnWarning>true</maven.compiler.failOnWarning>
      </properties>
    </profile>
  </profiles>
</project>
"""


def _rewrite(tmp_path, text=POM):
    (tmp_path / "pom.xml").write_text(text, encoding="utf-8")
    _replace_werror_java_version(tmp_path)
    return (tmp_path / "pom.xml").read_text(encoding="utf-8")


def test_compiler_settings_are_relaxed(tmp_path):
    result = _rewrite(tmp_path)
    assert "<maven.compiler.source>17</maven.compiler.source>" in result
    assert "<maven.compiler.target>17</maven.compiler.target>" in result


def test_every_occurrence_is_relaxed_not_just_the_first(tmp_path):
    """The settings were popped off a dict, so a repeat in a profile stayed."""
    result = _rewrite(tmp_path)
    assert result.count("<maven.compiler.failOnWarning>false<") == 2
    assert "<maven.compiler.failOnWarning>true<" not in result


def test_comments_survive(tmp_path):
    assert "<!-- Keep this comment. -->" in _rewrite(tmp_path)


def test_the_pom_namespace_stays_unprefixed(tmp_path):
    result = _rewrite(tmp_path)
    assert "ns0:" not in result
    assert 'xmlns="http://maven.apache.org/POM/4.0.0"' in result


def test_no_backup_file_is_left_behind(tmp_path):
    """Git holds the original; a stray pom_backup.xml only pollutes the tree."""
    _rewrite(tmp_path)
    assert not (tmp_path / "pom_backup.xml").exists()


def test_a_missing_or_unparseable_pom_is_not_fatal(tmp_path):
    _replace_werror_java_version(tmp_path)  # no pom.xml at all

    (tmp_path / "pom.xml").write_text("<project", encoding="utf-8")
    _replace_werror_java_version(tmp_path)

    assert (tmp_path / "pom.xml").read_text(encoding="utf-8") == "<project"
