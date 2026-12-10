package io.github.projectlightpath.spoon;

import io.github.projectlightpath.failure_detection.DetectedFileWithErrors;
import io.github.projectlightpath.japicmp_analyzer.ApiChange;
import io.github.projectlightpath.models.ErrorInfo;
import spoon.Launcher;
import spoon.reflect.CtModel;
import spoon.reflect.code.CtComment;
import spoon.reflect.cu.SourcePosition;
import spoon.reflect.declaration.*;
import spoon.reflect.reference.CtTypeReference;
import spoon.reflect.visitor.filter.TypeFilter;
import spoon.support.reflect.declaration.CtConstructorImpl;
import spoon.support.reflect.declaration.CtFieldImpl;
import spoon.support.reflect.declaration.CtMethodImpl;

import java.io.File;
import java.nio.file.Path;
import java.util.*;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * This class is responsible for extracting information from Spoon.
 */
@lombok.Getter
@lombok.Setter
public class SpoonUtilities {
    /**
     * The Spoon model.
     */
    private CtModel model;
    private Client client;
    /**
     * The file whose errors are being localised, absolute. Null means the
     * model holds a single file and the base name is enough to identify it.
     */
    private Path currentFile;

    public SpoonUtilities(Client client) {
        this.client = client;
        // The model is set by the extractor, which builds it once for the
        // whole project via Client.createProjectModel().
    }

    /**
     * This method is responsible for checking if an element should be ignored.
     * Double check with the configuration.
     *
     * @param element The element.
     * @return True if the element should be ignored, false otherwise.
     */
    public static boolean shouldBeIgnored(CtElement element) {
        return !(element instanceof CtComment) && !element.isImplicit();
    }

    /**
     * This method is responsible for localizing an element from the client application code.
     *
     * @param lineNumber The line number.
     * @param fileName   The file name.
     * @return The element.
     */
    public Set<CtElement> localizeElementFromTheClientApplicationCode(int lineNumber, String fileName) {

        List<CtElement> result = model.filterChildren(element ->
                shouldBeIgnored(element)
                        && element.getPosition().isValidPosition()
                        && isTheCurrentFile(element.getPosition(), fileName)
                        && element.getPosition().getLine() == lineNumber
        ).list();

//        add imports manually because they are not in the children list
        model.getRootPackage().getFactory().CompilationUnit().getMap().forEach((k, v) -> {
            if (isTheCurrentFile(v.getPosition(), fileName)) {
                v.getImports().forEach(imp -> {
                    if (shouldBeIgnored(imp)
                            && imp.getPosition().isValidPosition()
                            && imp.getPosition().getLine() == lineNumber) {
                        result.add(imp);
                    }
                });
            }
        });
        return new HashSet<>(result);
    }

    /**
     * Whether a Spoon position belongs to the file currently being examined.
     *
     * <p>The model now holds the whole project rather than one class, so the
     * base name is no longer enough to tell files apart: two classes called
     * {@code Client.java} in different packages would both match, and the
     * errors reported against one would be localised against the other. When
     * {@link #currentFile} is set, the absolute path decides; the name check
     * is kept only as the fallback for a model built from a single file.
     *
     * @param position the element's position
     * @param fileName the base name from the Maven error log
     */
    private boolean isTheCurrentFile(SourcePosition position, String fileName) {
        if (currentFile == null) {
            return position.toString().contains(fileName);
        }
        File file = position.isValidPosition() ? position.getFile() : null;
        return file != null && file.getAbsolutePath().equals(currentFile.toAbsolutePath().toString());
    }

    /**
     * This method is responsible for extracting the parent element.
     *
     * @param elements The elements.
     * @return The parent element.
     */
    private static Optional<CtElement> extractParent(List<CtElement> elements) {
        return elements.stream()
                .filter(ctElement -> !elements.contains(ctElement.getParent()))
                .findFirst();
    }


    /**
     * Error line positions arrive as strings from the Python caller, and the
     * helper substitutes "" for any key the request omitted. Parsing that
     * unguarded let a single malformed error throw out of a forEach lambda and
     * kill the entire repair attempt, so treat it as "no known line" instead.
     *
     * @return the 1-based line, or -1 if it is missing or not a number
     */
    private static int parseLinePosition(String clientLinePosition) {
        if (clientLinePosition == null) {
            return -1;
        }
        try {
            return Integer.parseInt(clientLinePosition.trim());
        } catch (NumberFormatException e) {
            return -1;
        }
    }

    public Set<CtElement> localizeErrorInfoElements(ErrorInfo errorInfo) {

        int linePosition = parseLinePosition(errorInfo.getClientLinePosition());
        if (linePosition < 0) {
            return Collections.emptySet();
        }

        // Get all elements from the client application code
        Set<CtElement> rootElement = this.localizeElementFromTheClientApplicationCode(
                linePosition,
                errorInfo.getFileName()
        );
        if (rootElement.isEmpty()) {
            return Collections.emptySet();
        }
        return rootElement;
    }

    public Set<DetectedFileWithErrors> filterElements(Set<CtElement> elements, List<String> changedClassnames, Set<ApiChange> apiChanges) {
        List<CtElement> tmp = elements.stream()
                .filter(element -> checkIfAnyConstructIsCalledFromLibrary(element, changedClassnames))
                .toList();

        Optional<CtElement> optional = tmp.stream()
                .filter(ctElement -> !elements.contains(ctElement.getParent()))
                .findFirst();

        //create relation between the elements and the api changes
        DirectFailuresScan scanner = new DirectFailuresScan(apiChanges);
        for (CtElement element : tmp) {
            element.accept(scanner);
        }

        //get the matched api changes
        Map<CtElement, Set<ApiChange>> matchedApiChangesMap = scanner.getMatchedApiChangesMap();

        Set<DetectedFileWithErrors> detectedFileWithErrors = new HashSet<>();

        matchedApiChangesMap.forEach((k, v) -> {


            List<ApiChange> apiC = new ArrayList<>(v);

            v.forEach(apC -> {
                apiC.addAll(apiChanges.stream().filter(apiChange -> apiChange.getName().equals(apC.getName())).toList());
            });

            if (v.isEmpty()) {
                matchedApiChangesMap.get(k).addAll(new HashSet<>());
            } else {
                v.addAll(apiC);
            }
            DetectedFileWithErrors ctElement = new DetectedFileWithErrors(v, k);

            detectedFileWithErrors.add(ctElement);

        });


        return detectedFileWithErrors;
    }

    public boolean checkIfAnyConstructIsCalledFromLibrary(CtElement element, List<String> changedClassnames) {
        return element.getReferencedTypes().stream()
                .map(CtTypeReference::getQualifiedName)
                .anyMatch(changedClassnames::contains);
    }

    public DetectedFileWithErrors getMethodAndClassInformationForElement(CtElement element, DetectedFileWithErrors fault, ErrorInfo errorInfo) {
        CtModel localModel = buildLocalModel(element.getPosition().getFile().getAbsoluteFile().toString());
        CtType<?> mainClass = localModel.getAllTypes().iterator().next();
        AtomicBoolean found = new AtomicBoolean(false);

        //extract method information
        mainClass.getElements(new TypeFilter<>(CtMethodImpl.class)).forEach(e -> {
            if (this.containsAnError(e, errorInfo)) {
                found.set(true);
                fault.methodName = e.getSimpleName();
                fault.qualifiedMethodCode = e.toStringDebug();
                fault.methodCode = e.getOriginalSourceFragment().getSourceCode();
                CtClass<?> parentClass = e.getParent(CtClass.class);
                Set<CtMethod<?>> newMethods = new HashSet<CtMethod<?>>();
                Set<CtMethod<?>> oldMethods = parentClass.getMethods();
                newMethods.add(e);
                parentClass.setMethods(newMethods);
                fault.inClassCode = parentClass.toString();
                fault.qualifiedInClassCode = parentClass.toStringDebug();
                parentClass.setMethods(oldMethods);
                fault.clientLineNumber = getRealLinePosition(e);
                fault.clientEndLineNumber = e.getPosition().getEndLine();
                fault.plausibleDependencyIdentifier = null;
                fault.setClassPath(element.getPosition().getFile().getAbsolutePath());
            }
        });

        if (found.get()) {
            return fault;
        }
        //extract field information
        mainClass.getElements(new TypeFilter<>(CtFieldImpl.class))
                .forEach((CtElement e) -> {
                    if (this.containsAnError(e, errorInfo)) {
                        found.set(true);
                        fault.setMethodName("field");
                        fault.setMethodCode(element.toString());
                        fault.setClientLineNumber(element.getPosition().getLine());
                        fault.setClientEndLineNumber(element.getPosition().getEndLine());
                        fault.setClassPath(element.getPosition().getFile().getAbsolutePath());
                    }
                });

        if (found.get()) {
            return fault;
        }
        // check all constructors
        mainClass.getElements(new TypeFilter<>(CtConstructor.class)).forEach(e -> {
            if (this.containsAnError(e, errorInfo)) {
                fault.setMethodName(element.toString());
                fault.setMethodCode(e.getBody().toString());
                fault.setClientLineNumber(element.getPosition().getLine());
                fault.setClientEndLineNumber(element.getPosition().getEndLine());
                fault.setClassPath(element.getPosition().getFile().getAbsolutePath());
            }
        });
        return fault;
    }

    private CtModel buildLocalModel(String filePath) {

        Launcher spoon = new Launcher();
        spoon.getEnvironment().setAutoImports(true);
        spoon.addInputResource(filePath);
        spoon.buildModel();

        return spoon.getModel();
    }

    private boolean containsAnError(CtElement element, ErrorInfo errorInfo) {
        int startLineNumber = this.getRealLinePosition(element);
        int endLineNumber = element.getPosition().getEndLine();
        int errorLineNumber = parseLinePosition(errorInfo.getClientLinePosition());
        if (errorLineNumber < 0) {
            return false;
        }

        return errorLineNumber >= startLineNumber && errorLineNumber <= endLineNumber;

    }

    /**
     * TODO Check this method and found a better way to get the error info
     *
     * @param element The element.
     * @return The error info.
     */
    private int getRealLinePosition(CtElement element) {
        // Need to do this trick as getLine does not take into account for decorators, and comments
        String[] lines;
        if (element instanceof CtConstructorImpl<?>) {
            lines = ((CtConstructorImpl<?>) element).getBody().toString().split("\r\n|\r|\n");
        } else {
            lines = element.getOriginalSourceFragment().getSourceCode().split("\r\n|\r|\n");
        }
        int numberOfLines = lines.length;
        return element.getPosition().getEndLine() - numberOfLines + 1;
    }

}
