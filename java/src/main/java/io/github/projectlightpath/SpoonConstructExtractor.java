package io.github.projectlightpath;

import japicmp.model.JApiClass;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import io.github.projectlightpath.failure_detection.DetectedFileWithErrors;
import io.github.projectlightpath.japicmp_analyzer.ApiChange;
import io.github.projectlightpath.japicmp_analyzer.JApiCmpAnalyze;
import io.github.projectlightpath.models.ErrorInfo;
import io.github.projectlightpath.models.MavenErrorLog;
import io.github.projectlightpath.spoon.ProjectReferences;
import io.github.projectlightpath.spoon.SpoonUtilities;
import spoon.reflect.CtModel;
import spoon.reflect.declaration.CtElement;

import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.*;


public class SpoonConstructExtractor {

    private static final Logger log = LoggerFactory.getLogger(SpoonConstructExtractor.class);

    private final MavenErrorLog mavenErrorLog;
    private final JApiCmpAnalyze japicmpAnalyzer;
    private final SpoonUtilities spoonUtilities;

    /**
     * Maven's path for each failing file against the absolute path it
     * resolves to. Filled while extracting, so the caller map can be built
     * from the same model without resolving the paths a second time.
     */
    private final Map<String, Path> failingFiles = new LinkedHashMap<>();


    public SpoonConstructExtractor(MavenErrorLog mavenErrorLog, JApiCmpAnalyze japicmpAnalyzer, SpoonUtilities spoonUtilities) {
        this.mavenErrorLog = mavenErrorLog;
        this.japicmpAnalyzer = japicmpAnalyzer;
        this.spoonUtilities = spoonUtilities;
    }


    public Map<String, Set<DetectedFileWithErrors>> extractCausingConstructs() {

        List<JApiClass> classes = this.japicmpAnalyzer.getChanges();
        //get all class names from the japicmpAnalyzer
        List<String> classNamesJapicmp = classes.stream()
                .map(JApiClass::getFullyQualifiedName)
                .toList();

        Set<ApiChange> apiChanges = this.japicmpAnalyzer.getAllChanges(classes);

        final var detectedFiles = getStringDetectedFileWithErrorsMap(classNamesJapicmp, apiChanges);

        return detectedFiles;
    }

    /**
     * Who else in the project uses the failing files.
     *
     * <p>Only meaningful after {@link #extractCausingConstructs()}, which is
     * what builds the model and resolves the paths.
     *
     * @param limit the most references to report for any one failing file
     */
    public Map<String, List<Map<String, Object>>> findReferences(int limit) {
        if (spoonUtilities.getModel() == null || failingFiles.isEmpty()) {
            return Map.of();
        }
        try {
            return ProjectReferences.find(spoonUtilities.getModel(), failingFiles, limit);
        } catch (RuntimeException e) {
            // Context for the prompt, not a result. Losing it is worth far
            // less than losing the API changes the caller came for.
            log.info("Could not build the caller map: {}", e.toString());
            return Map.of();
        }
    }

    public static Path getDirectFilePath(String filePath, String projectPath) {


        String[] split = projectPath.split("/");
        String folderName = split[split.length - 1];
        String cFile = filePath.replaceFirst("^/" + folderName, "");

        Path absolutePath = Paths.get(projectPath, cFile);

        return absolutePath;


    }

    private Map<String, Set<DetectedFileWithErrors>> getStringDetectedFileWithErrorsMap(List<String> classNamesJapicmp, Set<ApiChange> apiChanges) {
        Map<String, Set<DetectedFileWithErrors>> detectedFiles = new HashMap<>();

        Map<String, Set<ErrorInfo>> errorInfoMap = mavenErrorLog.getErrorInfo();

        // One model, for the whole project, built once. It used to be rebuilt
        // inside this loop from the single failing file, so every model held
        // exactly one class: nothing could be asked about the rest of the
        // project, and the cost was paid once per file in the error log.
        CtModel model = spoonUtilities.getClient().createProjectModel();
        spoonUtilities.setModel(model);

        /*
         * For each error in the error log, we try to find the corresponding construct in the client application code
         * Each key is the bug file that contains the error
         * Each value is a set of error information extracted from the log file and related to de bug file
         */
        errorInfoMap.forEach((key, value) -> {
            // Which file the errors belong to. The model now holds every
            // file, so this is what keeps the errors reported against one
            // class from being localised against a same-named other.
            spoonUtilities.setCurrentFile(
                    failingFiles.computeIfAbsent(key, path -> getDirectFilePath(
                            path, spoonUtilities.getClient().getSourcePath().toString())));

            value.forEach(errorInfo -> {
                // all elements from the buggy line in the client application code
                Set<CtElement> elements = spoonUtilities.localizeErrorInfoElements(errorInfo);


                Set<DetectedFileWithErrors> detectedElements = spoonUtilities.filterElements(elements, classNamesJapicmp, apiChanges);

                detectedElements.forEach(d -> {
                    d.setErrorInfo(errorInfo);
                });


                if (detectedFiles.containsKey(key)) {
                    if (detectedElements.isEmpty()) {
                        detectedFiles.get(key).add(new DetectedFileWithErrors(errorInfo));
                    } else {
                        detectedFiles.get(key).addAll(detectedElements);
                    }
                } else {
                    if (detectedElements.isEmpty()) {
                        detectedFiles.put(key, new HashSet<>(Set.of(new DetectedFileWithErrors(errorInfo))));
                    } else {
                        detectedFiles.put(key, detectedElements);
                    }
                }
            });
        });
        return detectedFiles;
    }

}
