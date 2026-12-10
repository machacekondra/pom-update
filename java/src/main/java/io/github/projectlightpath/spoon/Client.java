package io.github.projectlightpath.spoon;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import spoon.Launcher;
import spoon.MavenLauncher;
import spoon.reflect.CtModel;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Collections;
import java.util.List;
import java.util.stream.Stream;

@lombok.Getter
@lombok.Setter
@lombok.EqualsAndHashCode

public class Client {
    private static final Logger log = LoggerFactory.getLogger(Client.class);

    private Path sourcePath;
    private Path currentFile;

    private List<Path> classpath = Collections.emptyList();

    public Client(Path sourcePath) {
        this.sourcePath = sourcePath;
    }

    /**
     * The model of the whole project.
     *
     * <p>One model, built once, holding every source file. The extractor used
     * to call {@link #createModel(Path)} with a single {@code .java} path,
     * once per failing file: the Maven branch below could never fire (a file
     * has no {@code pom.xml} beside it), so each model held exactly one class
     * and knew nothing about the rest of the project. Nothing could be asked
     * about who calls what, and the model was rebuilt from scratch for every
     * file in the error log.
     *
     * @return the project model, or the single-file model if the project
     *         model cannot be built
     */
    public CtModel createProjectModel() {
        Path mavenRoot = findMavenRoot(sourcePath);
        if (mavenRoot != null) {
            try {
                return build(new MavenLauncher(
                        mavenRoot.toString(), MavenLauncher.SOURCE_TYPE.ALL_SOURCE, new String[0]));
            } catch (RuntimeException e) {
                // The POM of a project in the middle of a failed update can be
                // anything. Reading the sources directly still gives a whole-
                // project model; it just misses the dependency classpath,
                // which setNoClasspath already tolerates.
                log.info("Falling back to a plain source model for {}: {}", mavenRoot, e.toString());
            }
        }
        return createModel(sourcePath);
    }

    /**
     * The nearest directory at or just below {@code start} holding a POM.
     *
     * <p>The client folder is not always the Maven root: a checkout often has
     * the module one level down, beside the staged dependency jars.
     *
     * @return the Maven root, or null if there is no POM to be found
     */
    static Path findMavenRoot(Path start) {
        if (!Files.isDirectory(start)) {
            return null;
        }
        if (Files.exists(start.resolve("pom.xml"))) {
            return start;
        }
        try (Stream<Path> children = Files.list(start)) {
            return children
                    .filter(Files::isDirectory)
                    .filter(child -> Files.exists(child.resolve("pom.xml")))
                    .sorted()
                    .findFirst()
                    .orElse(null);
        } catch (IOException e) {
            return null;
        }
    }

    public CtModel createModel(Path sourcePath) {

        Launcher launcher;

        // Analyze the source folders if it is a Maven project
        if (Files.isDirectory(sourcePath) && Files.exists(sourcePath.resolve("pom.xml"))) {
            launcher = new MavenLauncher(sourcePath.toString(), MavenLauncher.SOURCE_TYPE.ALL_SOURCE, new String[0]);
        } else {
            launcher = new Launcher();
            launcher.addInputResource(sourcePath.toString());
        }
        return build(launcher);
    }

    private CtModel build(Launcher launcher) {
        // Ignore missing types/classpath related errors
        launcher.getEnvironment().setNoClasspath(true);
        // Ignore files with any syntax errors
        launcher.getEnvironment().setIgnoreSyntaxErrors(true);
        // Ignore duplicate declarations
        launcher.getEnvironment().setIgnoreDuplicateDeclarations(true);
        launcher.getEnvironment().setAutoImports(true);

        String[] cp = classpath.stream().map(p -> p.toAbsolutePath().toString()).toList().toArray(new String[0]);
        launcher.getEnvironment().setSourceClasspath(cp);
        return launcher.buildModel();
    }

}

