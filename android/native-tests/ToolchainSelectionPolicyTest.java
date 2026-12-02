package io.github.hermesandroid;

/** Dependency-free JSON value policy regression for native state validation. */
public final class ToolchainSelectionPolicyTest {
    private static int checks;

    private static void expect(boolean value, String message) {
        if (!value) throw new AssertionError(message);
        checks++;
    }

    public static void main(String[] args) {
        expect(ToolchainSelectionPolicy.isCanonicalText("30"), "version string 30 is valid text");
        expect(!ToolchainSelectionPolicy.isCanonicalText(Integer.valueOf(30)), "numeric version is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText(Boolean.TRUE), "boolean version is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText(null), "null version is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText(new Object()), "object version is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText(new Object[]{}), "array version is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText(" 30"), "non-canonical whitespace is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("30\n"), "control characters are rejected");
        expect(ToolchainSelectionPolicy.isSchemaVersion(Integer.valueOf(1), 1), "integer schema version is valid");
        expect(!ToolchainSelectionPolicy.isSchemaVersion("1", 1), "string schema version is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion(Double.valueOf(1.0), 1), "floating schema version is rejected");

        String valid = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        expect(ToolchainSelectionPolicy.isSha256(valid), "lowercase SHA-256 is valid");
        expect(!ToolchainSelectionPolicy.isSha256(Integer.valueOf(1)), "numeric hash is rejected");
        expect(!ToolchainSelectionPolicy.isSha256(valid.toUpperCase()), "uppercase hash is rejected");
        expect(!ToolchainSelectionPolicy.isSha256(valid.substring(1)), "short hash is rejected");
        System.out.println("PASS: " + checks + " native selection schema checks");
    }
}
