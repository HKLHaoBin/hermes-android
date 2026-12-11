package io.github.hermesandroid;

/**
 * Side-effect-free checks for values decoded from the toolchain selection JSON.
 *
 * <p>This class deliberately has no Android or JSON-library dependency so the
 * policy can be exercised by a plain Java compiler.</p>
 */
final class ToolchainSelectionPolicy {
    private ToolchainSelectionPolicy() {
    }

    /** Return true only for non-empty text without whitespace or control characters. */
    static boolean isCanonicalText(Object value) {
        if (!(value instanceof String)) return false;
        String text = (String) value;
        if (text.isEmpty()) return false;
        for (int offset = 0; offset < text.length();) {
            char unit = text.charAt(offset);
            if (Character.isHighSurrogate(unit)) {
                if (offset + 1 >= text.length() || !Character.isLowSurrogate(text.charAt(offset + 1))) return false;
            } else if (Character.isLowSurrogate(unit)) {
                return false;
            }
            int codePoint = text.codePointAt(offset);
            if (Character.isISOControl(codePoint) || Character.isWhitespace(codePoint)
                    || Character.isSpaceChar(codePoint)
                    || Character.getType(codePoint) == Character.FORMAT) {
                return false;
            }
            offset += Character.charCount(codePoint);
        }
        return true;
    }

    /** Return true only for the exact canonical JSON string representation of expected. */
    static boolean isSchemaVersion(Object value, int expected) {
        return value instanceof String && value.equals(Integer.toString(expected));
    }

    /** Return true only for exactly 64 lowercase hexadecimal characters. */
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
