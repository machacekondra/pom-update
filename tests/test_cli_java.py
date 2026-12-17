"""JDK selection for the default Maven container."""

import pytest

from update_workflow.cli.java import detect_java


def _workflow(project, body):
    directory = project / ".github/workflows"
    directory.mkdir(parents=True)
    (directory / "maven.yml").write_text(body)


def test_github_maven_job_jdk_wins_over_compiler_release(tmp_path):
    (tmp_path / "pom.xml").write_text(
        "<project><properties><maven.compiler.release>11</maven.compiler.release></properties></project>"
    )
    _workflow(tmp_path, """
jobs:
  test:
    steps:
      - uses: actions/setup-java@v4
        with:
          java-version: 17
      - run: ./mvnw test
  lint:
    steps:
      - uses: actions/setup-java@v4
        with:
          java-version: 21
      - run: ./lint.sh
""")
    assert detect_java(tmp_path) == (17, "CI workflow .github/workflows/maven.yml")


def test_matrix_with_several_jdks_requires_an_explicit_choice(tmp_path):
    _workflow(tmp_path, """
jobs:
  test:
    strategy:
      matrix:
        java: [11, 17]
    steps:
      - uses: actions/setup-java@v4
        with:
          java-version: ${{ matrix.java }}
      - run: mvn verify
""")
    with pytest.raises(ValueError, match=r"Multiple Java versions.*11, 17.*--java-version"):
        detect_java(tmp_path)


def test_pom_compiler_plugin_release_resolves_parent_properties(tmp_path):
    (tmp_path / "pom.xml").write_text("""
<project>
  <groupId>example</groupId><artifactId>root</artifactId><version>1</version>
  <properties><target.jdk>11</target.jdk></properties>
  <modules><module>app</module></modules>
</project>
""")
    app = tmp_path / "app"
    app.mkdir()
    (app / "pom.xml").write_text("""
<project>
  <parent><groupId>example</groupId><artifactId>root</artifactId><version>1</version></parent>
  <artifactId>app</artifactId>
  <build><plugins><plugin>
    <artifactId>maven-compiler-plugin</artifactId>
    <configuration><release>${target.jdk}</release></configuration>
  </plugin></plugins></build>
</project>
""")
    assert detect_java(tmp_path) == (11, "app/pom.xml")


def test_unknown_jdk_has_no_implicit_fallback(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    with pytest.raises(ValueError, match="Could not determine a single project JDK"):
        detect_java(tmp_path)
