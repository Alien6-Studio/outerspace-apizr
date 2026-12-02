"""Operator-bound, read-only evaluation over an existing authorized history."""

from pathlib import Path

from apizr.editor_contracts.model import EditorRequest, ShowArguments
from apizr.evaluation import (
    EvaluationRefused,
    EvaluationReport,
    EvaluationSpec,
    evaluate_rankings,
)
from apizr.evaluation.scoring import MAX_EVALUATION_BYTES, candidate_artifact
from apizr.experiments.store import Record, RunRecord, RunRecordV2
from apizr.workspace.analysis_session import Scope, check_scope
from apizr.workspace.editor_session import DEFAULT_STORE_REFERENCE, history_value
from apizr.workspace.files import read_regular


def _read_artifact(path: Path, code: str) -> bytes:
    try:
        return read_regular(path, MAX_EVALUATION_BYTES)
    except OSError:
        raise EvaluationRefused(code) from None
    except ValueError as error:
        diagnostic = (
            "evaluation_input_too_large" if str(error) == "file_too_large" else code
        )
        raise EvaluationRefused(diagnostic) from None


def check_label_selection(spec: EvaluationSpec, sealed_labels: Path | None) -> None:
    if spec.partition == "final_test" and sealed_labels is None:
        raise EvaluationRefused("evaluation_final_test_sealed")
    if spec.partition == "validation" and sealed_labels is not None:
        raise EvaluationRefused("evaluation_final_test_not_selected")


def read_evaluation_inputs(
    root: Path, spec: EvaluationSpec, record: Record, sealed_labels: Path | None
) -> tuple[bytes, bytes]:
    """Read the exact ranking output and selected labels after scope admission."""
    check_label_selection(spec, sealed_labels)
    artifact = candidate_artifact(spec, record)
    if artifact.reference is None:
        raise EvaluationRefused("evaluation_artifact_unavailable")
    predictions = _read_artifact(
        root / artifact.reference, "evaluation_artifact_unavailable"
    )
    if sealed_labels is not None:
        labels = sealed_labels
    else:
        # A validated spec always gives the validation partition a relative file.
        assert spec.split.reference is not None
        labels = root / spec.split.reference
    return _read_artifact(labels, "evaluation_split_unavailable"), predictions


def evaluate_history(
    scope: Scope,
    spec: EvaluationSpec,
    *,
    store: str = DEFAULT_STORE_REFERENCE,
    sealed_labels: Path | None = None,
) -> EvaluationReport:
    """Evaluate the operator-selected spec against one existing authorized Run.

    The ordinary validation path only resolves a file in the granted project.
    Final-test labels come from a separate operator-selected file outside the
    agent request, with no path recorded in the split or returned report.
    """
    spec = EvaluationSpec.model_validate(spec)
    check_label_selection(spec, sealed_labels)
    record = history_value(
        scope,
        EditorRequest(
            operation="experiment_show",
            arguments=ShowArguments(run_id=spec.candidate.run_digest),
        ),
        store=store,
    )
    if not isinstance(record, (RunRecord, RunRecordV2)):
        raise EvaluationRefused("evaluation_run_invalid")
    judgments, predictions = read_evaluation_inputs(
        Path(scope.root), spec, record, sealed_labels
    )
    report = evaluate_rankings(
        spec, record, predictions=predictions, judgments=judgments
    )
    check_scope(scope)
    return report
