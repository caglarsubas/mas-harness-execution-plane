# Safe artifact format for scikit-learn models (owner OQ-5)

The owner chose "ONNX only (Recommended)" on 2026-11-20 (about 19:00). This record states what that choice means for
planeon.sklearn and planeon.onnx.

- Pickle and joblib loading is denied everywhere.
- A declared scikit-learn pipeline is converted to ONNX by skl2onnx 1.20.0 at signing time, outside the decision service,
  and is served only through planeon.onnx (onnxruntime 1.32.0).
- The signed artifact carries a numeric-equivalence record: the converted model's outputs against the source
  pipeline's on a declared fixture set, with the tolerance and the result.
- An estimator or transformer the converter does not cover is refused, never served another way.
- planeon.sklearn runs only declared in-process pipelines built from a closed, data-only specification.
- A signed artifact with digest, feature schema and provenance is admitted before any load.
- skl2onnx and its closure belong to the scikit-learn dossier.
- Runtime compatibility of converted models is not stated by the artifacts; proven by EXEC-ML-001's numeric-equivalence test against onnxruntime 1.32.0 before selectable.
