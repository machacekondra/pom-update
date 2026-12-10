package io.github.projectlightpath;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.github.projectlightpath.util.ConstructType;
import io.github.projectlightpath.failure_detection.DetectedFileWithErrors;
import io.github.projectlightpath.japicmp_analyzer.ApiChange;
import io.github.projectlightpath.japicmp_analyzer.JApiCmpAnalyze;
import io.github.projectlightpath.models.ErrorInfo;
import io.github.projectlightpath.models.MavenErrorLog;
import io.github.projectlightpath.spoon.ApiMetadata;
import io.github.projectlightpath.spoon.Client;
import io.github.projectlightpath.spoon.SpoonUtilities;

import java.nio.file.Path;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * JSON bridge for the two analysis libraries that remain Java-only: Spoon and
 * japicmp. Repair routing, Docker, Git, prompt creation, and LLM calls are
 * handled by the Python LangGraph workflow.
 */
public final class SpoonJapicmpHelper {

    private static final String RESULT_PREFIX = "UPDATE_WORKFLOW_SPOON_RESULT=";
    private static final ObjectMapper MAPPER = new ObjectMapper();

    /**
     * The caller map goes into a prompt, so it is bounded here rather than in
     * the consumer: a widely used class can have hundreds of references, and
     * the first few dozen already tell the model what it needs to avoid
     * breaking. The Python side trims again to its own budget.
     */
    private static final int MAX_REFERENCES_PER_FILE = 60;

    private SpoonJapicmpHelper() {
    }

    public static void main(String[] args) {
        try {
            Map<String, Object> request = MAPPER.readValue(System.in, new TypeReference<>() { });
            System.out.println(RESULT_PREFIX + MAPPER.writeValueAsString(extract(request)));
        } catch (Exception e) {
            e.printStackTrace(System.err);
            System.exit(1);
        }
    }

    private static Map<String, Object> extract(Map<String, Object> request) throws Exception {
        Path clientFolder = Path.of(requiredString(request, "clientFolder"));
        Path oldJar = Path.of(requiredString(request, "oldJarPath"));
        Path newJar = Path.of(requiredString(request, "newJarPath"));

        MavenErrorLog errorLog = createErrorLog(request);
        ApiMetadata oldApi = new ApiMetadata(oldJar.getFileName().toString(), oldJar);
        ApiMetadata newApi = new ApiMetadata(newJar.getFileName().toString(), newJar);
        JApiCmpAnalyze analyzer = new JApiCmpAnalyze(oldApi, newApi);
        Client client = new Client(clientFolder);
        client.setClasspath(List.of(oldJar));
        SpoonUtilities spoon = new SpoonUtilities(client);
        SpoonConstructExtractor extractor = new SpoonConstructExtractor(errorLog, analyzer, spoon);
        Map<String, Set<DetectedFileWithErrors>> detected = extractor.extractCausingConstructs();

        Map<String, Object> files = new LinkedHashMap<>();
        for (Map.Entry<String, Set<DetectedFileWithErrors>> entry : detected.entrySet()) {
            List<Map<String, Object>> fileErrors = new ArrayList<>();
            for (DetectedFileWithErrors item : entry.getValue()) {
                ErrorInfo error = item.getErrorInfo();
                Map<String, Object> value = new LinkedHashMap<>();
                value.put("clientLinePosition", error.getClientLinePosition());
                value.put("clientFilePath", error.getClientFilePath());
                value.put("fileName", error.getFileName());
                value.put("errorMessage", error.getErrorMessage());
                value.put("additionalInfo", error.getAdditionalInfo());
                value.put("errorLinePositionInFile", error.getErrorLinePositionInFile());
                value.put("lineInCode", "");
                value.put("constructType", item.getCodeElement() == null
                        ? "Construct"
                        : ConstructType.getAsCausingConstructs(item.getCodeElement()));

                List<Map<String, Object>> changes = new ArrayList<>();
                if (item.getApiChanges() != null) {
                    for (ApiChange change : item.getApiChanges()) {
                        Map<String, Object> apiChange = new LinkedHashMap<>();
                        apiChange.put("action", change.getAction() == null ? "" : change.getAction().toString());
                        apiChange.put("element", change.getElement());
                        apiChange.put("categoryTypes", change.getCategory() == null
                                ? List.of()
                                : change.getCategory().stream().map(category -> category.getType().toString()).toList());
                        changes.add(apiChange);
                    }
                }
                value.put("apiChanges", changes);
                fileErrors.add(value);
            }
            files.put(entry.getKey(), fileErrors);
        }
        return Map.of("files", files, "references", extractor.findReferences(MAX_REFERENCES_PER_FILE));
    }

    private static MavenErrorLog createErrorLog(Map<String, Object> request) {
        MavenErrorLog errorLog = new MavenErrorLog();
        Object rawErrors = request.get("errors");
        if (!(rawErrors instanceof Map<?, ?> errors)) {
            throw new IllegalArgumentException("Missing Maven errors for Spoon analysis");
        }
        for (Map.Entry<?, ?> entry : errors.entrySet()) {
            String path = entry.getKey().toString();
            if (!(entry.getValue() instanceof List<?> fileErrors)) {
                continue;
            }
            for (Object rawError : fileErrors) {
                if (!(rawError instanceof Map<?, ?> error)) {
                    continue;
                }
                String line = value(error, "clientLinePosition");
                String errorPath = value(error, "clientFilePath");
                String message = value(error, "errorMessage");
                String additional = value(error, "additionalInfo");
                int logLine;
                try {
                    logLine = Integer.parseInt(value(error, "errorLinePositionInFile"));
                } catch (NumberFormatException ignored) {
                    logLine = 0;
                }
                ErrorInfo errorInfo = new ErrorInfo(line, errorPath, message, logLine, additional);
                errorInfo.setFileName(value(error, "fileName"));
                errorLog.addErrorInfo(path, errorInfo);
            }
        }
        return errorLog;
    }

    private static String value(Map<?, ?> values, String key) {
        Object value = values.get(key);
        return value == null ? "" : value.toString();
    }

    private static String requiredString(Map<String, Object> request, String key) {
        Object value = request.get(key);
        if (value == null || value.toString().isBlank()) {
            throw new IllegalArgumentException("Missing required value: " + key);
        }
        return value.toString();
    }
}
