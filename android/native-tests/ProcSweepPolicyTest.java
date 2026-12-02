package io.github.hermesandroid;

/** Dependency-free policy regression for legacy sweep PID admission. */
public final class ProcSweepPolicyTest {
    private static int checks;

    private static void expect(boolean value, String message) {
        if (!value) throw new AssertionError(message);
        checks++;
    }

    public static void main(String[] args) {
        expect(!ProcSweepPolicy.legacySeedEvidence(
                2002, "new-start", false, null, true),
                "a new PID with the legacy cmdline is not a seeded process");
        expect(!ProcSweepPolicy.legacySeedEvidence(
                1001, "new-start", true, "old-start", true),
                "PID reuse with a changed start time fails closed");
        expect(!ProcSweepPolicy.legacySeedEvidence(
                1001, "old-start", true, "old-start", false),
                "a seeded PID without exact legacy identity is rejected");
        expect(ProcSweepPolicy.legacySeedEvidence(
                1001, "old-start", true, "old-start", true),
                "the original seeded PID and start time remain admissible");
        System.out.println("PASS: " + checks + " legacy sweep ownership checks");
    }
}
