package io.github.hermesandroid;

/** Dependency-free JVM regression for canonical native selection values. */
public final class ToolchainSelectionPolicyTest {
    private static int checks;

    private static void expect(boolean value, String message) {
        if (!value) throw new AssertionError(message);
        checks++;
    }

    public static void main(String[] args) {
        expect(ToolchainSelectionPolicy.isCanonicalText("30"), "canonical version text is valid");
        expect(!ToolchainSelectionPolicy.isCanonicalText(""), "empty text is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText(" 30"), "leading whitespace is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("30\t"), "trailing whitespace is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("30\n"), "control characters are rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("a\u00a0b"), "Unicode space is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("a\u1680b"), "Ogham space is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("a\u2000b"), "En quad is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("a\u202fb"), "narrow no-break space is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("a\u205fb"), "medium mathematical space is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("a\u3000b"), "ideographic space is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("a\u061cb"), "Arabic letter mark is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("a\u2060b"), "word joiner is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("a\u200bb"), "zero-width format characters are rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText("a\udb40\udc01b"), "supplementary format characters are rejected");
        expect(ToolchainSelectionPolicy.isCanonicalText("a\ud83d\ude00b"), "ordinary supplementary text is valid");
        expect(!ToolchainSelectionPolicy.isCanonicalText(Integer.valueOf(30)), "numeric text is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText(Boolean.TRUE), "boolean text is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText(null), "null text is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText(new Object()), "object text is rejected");
        expect(!ToolchainSelectionPolicy.isCanonicalText(new Object[]{}), "array text is rejected");

        expect(ToolchainSelectionPolicy.isSchemaVersion("1", 1), "canonical text schema version is valid");
        expect(!ToolchainSelectionPolicy.isSchemaVersion(Integer.valueOf(1), 1), "integer schema version is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion(Long.valueOf(1L), 1), "long schema version is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion(Short.valueOf((short) 1), 1), "short schema version is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion(Double.valueOf(1.0), 1), "floating schema version is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion(Boolean.TRUE, 1), "boolean schema version is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion(null, 1), "null schema version is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion(" 1", 1), "leading whitespace schema version is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion("1 ", 1), "trailing whitespace schema version is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion("1\n", 1), "control character schema version is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion("01", 1), "non-canonical schema version text is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion("1.0", 1), "decimal schema version text is rejected");
        expect(!ToolchainSelectionPolicy.isSchemaVersion("2", 1), "wrong schema version text is rejected");

        String valid = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        expect(ToolchainSelectionPolicy.isSha256(valid), "lowercase SHA-256 is valid");
        expect(!ToolchainSelectionPolicy.isSha256(valid.toUpperCase()), "uppercase SHA-256 is rejected");
        expect(!ToolchainSelectionPolicy.isSha256(valid.substring(1)), "short SHA-256 is rejected");
        expect(!ToolchainSelectionPolicy.isSha256(valid + "0"), "long SHA-256 is rejected");
        expect(!ToolchainSelectionPolicy.isSha256("g" + valid.substring(1)), "non-hex SHA-256 is rejected");
        expect(!ToolchainSelectionPolicy.isSha256(Integer.valueOf(1)), "numeric SHA-256 is rejected");
        System.out.println("PASS: " + checks + " native selection policy checks");
    }
}
