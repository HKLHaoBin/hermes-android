package io.github.hermesandroid;

/** Pure ownership predicates shared by ProcUtil and dependency-free policy tests. */
final class ProcSweepPolicy {
    private ProcSweepPolicy() {
    }

    static boolean legacySeedEvidence(
            int pid,
            String observedStart,
            boolean seededLegacy,
            String expectedStart,
            boolean exactIdentity
    ) {
        return seededLegacy
                && exactIdentity
                && expectedStart != null
                && expectedStart.equals(observedStart)
                && pid > 0;
    }
}
