package io.github.hermesandroid;

/** Strict JSON value checks used before native toolchain state is interpreted. */
final class ToolchainSelectionPolicy {
    private ToolchainSelectionPolicy() {
    }

    static boolean isCanonicalText(Object value) {
        if (!(value instanceof String)) return false;
        String text = (String) value;
        if (text.isEmpty()) return false;
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            if (Character.isISOControl(c) || Character.isWhitespace(c) || Character.isSpaceChar(c)) return false;
        }
        return true;
    }

    static boolean isSchemaVersion(Object value, int expected) {
        return (value instanceof Integer || value instanceof Long)
                && ((Number) value).longValue() == expected;
    }

    static boolean isSha256(Object value) {
        if (!(value instanceof String)) return false;
        String text = (String) value;
        if (text.length() != 64) return false;
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            boolean hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
            if (!hex) return false;
        }
        return true;
    }
}
