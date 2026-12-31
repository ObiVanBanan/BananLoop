# BoardGames BG01 offline replay evidence

This package is a sanitized derivative of a previously captured BoardGames BG01 campaign. It supports offline replay of the saved campaign and decision-trace checks; it does not represent a new live model run.

Machine-specific absolute paths were removed from the evidence package. The original source archive and package-file SHA-256 values are preserved in `provenance.json`; they identify pre-sanitization inputs only. The sanitized files have different bytes and must not be described as byte-identical to those originals. `evidence-manifest.json` records hashes for the current sanitized files.

The saved run used five model calls and ended with the recorded campaign status. Replay recomputes deterministic analysis from saved artifacts and performs no model calls.
