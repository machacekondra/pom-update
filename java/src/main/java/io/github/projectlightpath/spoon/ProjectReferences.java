package io.github.projectlightpath.spoon;

import spoon.reflect.CtModel;
import spoon.reflect.declaration.CtConstructor;
import spoon.reflect.declaration.CtExecutable;
import spoon.reflect.declaration.CtField;
import spoon.reflect.declaration.CtMethod;
import spoon.reflect.declaration.CtType;
import spoon.reflect.reference.CtTypeReference;

import java.nio.file.Path;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * Who else in the project uses the files that fail to compile.
 *
 * <p>The repair shows the model every failing file at once, which covers the
 * callers that are themselves broken -- Java being statically typed, a renamed
 * method usually breaks its callers too, so they are already in the error log.
 * It does not cover the callers that still compile. Those are the ones a
 * repair can quietly break: widen a parameter, drop an overload, make a class
 * abstract, and the error log for *this* attempt says nothing about the twenty
 * other places that depended on it.
 *
 * <p>So this produces a map rather than more source: for each failing file,
 * the members elsewhere in the project that reference the types it declares,
 * as signatures. Enough for the model to keep its repair compatible, small
 * enough to put in a prompt. It is deliberately not a general repo map -- the
 * only thing worth spending prompt tokens on is what touches the code being
 * changed.
 */
public final class ProjectReferences {

    /** How a referencing member is related to the failing type. */
    private static final String EXTENDS = "extends";
    private static final String IMPLEMENTS = "implements";
    private static final String USES = "uses";

    private ProjectReferences() {
    }

    /**
     * @param model        the whole-project model
     * @param failingFiles absolute paths of the files that fail to compile
     * @param limit        the most references to report for any one file
     * @return failing file path (as given) to the references to it, ordered
     *         and de-duplicated; files with no references are left out
     */
    public static Map<String, List<Map<String, Object>>> find(
            CtModel model, Map<String, Path> failingFiles, int limit) {

        // Which failing file declares which type. A file can declare several
        // (nested and package-private types share a compilation unit).
        Map<String, String> owner = new LinkedHashMap<>();
        for (CtType<?> type : model.getAllTypes()) {
            String file = absolutePath(type);
            if (file == null) {
                continue;
            }
            for (Map.Entry<String, Path> failing : failingFiles.entrySet()) {
                if (file.equals(failing.getValue().toAbsolutePath().toString())) {
                    collectQualifiedNames(type, owner, failing.getKey());
                }
            }
        }
        if (owner.isEmpty()) {
            return Map.of();
        }

        Map<String, Set<String>> found = new LinkedHashMap<>();
        for (CtType<?> type : model.getAllTypes()) {
            String file = absolutePath(type);
            if (file == null || declaresAFailingType(type, failingFiles)) {
                continue;
            }
            record(type, owner, file, found);
        }

        Map<String, List<Map<String, Object>>> result = new LinkedHashMap<>();
        found.forEach((failingPath, lines) -> result.put(
                failingPath,
                lines.stream().sorted().limit(limit).map(ProjectReferences::asEntry).toList()));
        return result;
    }

    /**
     * References from one type, as "<relation>|<file>|<member>" strings.
     *
     * <p>Flattened to strings so that two members with the same signature in
     * the same file collapse into one line rather than filling the budget.
     */
    private static void record(CtType<?> type, Map<String, String> owner,
                               String file, Map<String, Set<String>> found) {
        // The supertypes first: "implements Foo" is the most important thing
        // to know about a type when Foo is being changed, and it is the one
        // relation a method signature would never show.
        CtTypeReference<?> superclass = type.getSuperclass();
        if (superclass != null && owner.containsKey(superclass.getQualifiedName())) {
            add(found, owner.get(superclass.getQualifiedName()),
                    EXTENDS, file, type.getQualifiedName());
        }
        for (CtTypeReference<?> implemented : type.getSuperInterfaces()) {
            if (owner.containsKey(implemented.getQualifiedName())) {
                add(found, owner.get(implemented.getQualifiedName()),
                        IMPLEMENTS, file, type.getQualifiedName());
            }
        }

        for (CtExecutable<?> member : executables(type)) {
            for (String failingPath : referenced(member.getReferencedTypes(), owner)) {
                add(found, failingPath, USES, file, signature(type, member));
            }
        }
        for (CtField<?> field : type.getFields()) {
            for (String failingPath : referenced(field.getReferencedTypes(), owner)) {
                add(found, failingPath, USES, file,
                        type.getQualifiedName() + "." + field.getSimpleName()
                                + " : " + field.getType().getSimpleName());
            }
        }
    }

    private static List<CtExecutable<?>> executables(CtType<?> type) {
        List<CtExecutable<?>> members = new ArrayList<>();
        for (CtMethod<?> method : type.getMethods()) {
            members.add(method);
        }
        if (type instanceof spoon.reflect.declaration.CtClass<?> klass) {
            for (CtConstructor<?> constructor : klass.getConstructors()) {
                members.add(constructor);
            }
        }
        return members;
    }

    /** The failing files among the types this member mentions. */
    private static Set<String> referenced(Set<CtTypeReference<?>> types, Map<String, String> owner) {
        Set<String> paths = new LinkedHashSet<>();
        for (CtTypeReference<?> reference : types) {
            String failingPath = owner.get(reference.getQualifiedName());
            if (failingPath != null) {
                paths.add(failingPath);
            }
        }
        return paths;
    }

    private static String signature(CtType<?> type, CtExecutable<?> member) {
        String parameters = member.getParameters().stream()
                .map(parameter -> parameter.getType() == null
                        ? "?" : parameter.getType().getSimpleName())
                .reduce((a, b) -> a + ", " + b)
                .orElse("");
        String returns = member instanceof CtMethod<?> method && method.getType() != null
                ? " : " + method.getType().getSimpleName()
                : "";
        return type.getQualifiedName() + "." + member.getSimpleName() + "(" + parameters + ")" + returns;
    }

    private static void add(Map<String, Set<String>> found, String failingPath,
                            String relation, String file, String member) {
        found.computeIfAbsent(failingPath, key -> new LinkedHashSet<>())
                .add(relation + "|" + file + "|" + member);
    }

    private static Map<String, Object> asEntry(String line) {
        String[] parts = line.split("\\|", 3);
        Map<String, Object> entry = new LinkedHashMap<>();
        entry.put("relation", parts[0]);
        entry.put("file", parts[1]);
        entry.put("member", parts[2]);
        return entry;
    }

    private static void collectQualifiedNames(CtType<?> type, Map<String, String> owner, String failingPath) {
        owner.put(type.getQualifiedName(), failingPath);
        for (CtType<?> nested : type.getNestedTypes()) {
            collectQualifiedNames(nested, owner, failingPath);
        }
    }

    private static boolean declaresAFailingType(CtType<?> type, Map<String, Path> failingFiles) {
        String file = absolutePath(type);
        if (file == null) {
            return false;
        }
        return failingFiles.values().stream()
                .anyMatch(path -> file.equals(path.toAbsolutePath().toString()));
    }

    private static String absolutePath(CtType<?> type) {
        if (!type.getPosition().isValidPosition() || type.getPosition().getFile() == null) {
            return null;
        }
        return type.getPosition().getFile().getAbsolutePath();
    }
}
