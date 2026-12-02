"""Project validated Catalog, Graph and Readiness without inspecting source again."""

from apizr.graph import Graph, graph_digest
from apizr.graph.model import Code as GraphCode
from apizr.repository import Catalog
from apizr.repository.model import Code as CatalogCode
from apizr.repository.serialization import catalog_digest
from apizr.repository_readiness import (
    RepositoryReadinessReport,
    assess_repository,
    report_digest,
    validate_report,
)
from apizr.repository_readiness.eligibility import can_generate_interface

from .model import (
    MAX_DESCRIPTION,
    MAX_DESCRIPTORS,
    AnalysisEvidence,
    CapabilityDescriptor,
    Dependencies,
    License,
    RepositoryDescriptors,
    RepositoryRevision,
)


def project_descriptors(
    revision: RepositoryRevision,
    catalog: Catalog,
    graph: Graph,
    report: RepositoryReadinessReport | None = None,
    *,
    license: License | None = None,
) -> RepositoryDescriptors:
    if (
        len(catalog.capabilities) > MAX_DESCRIPTORS
        or any(item.code == CatalogCode.LIMIT for item in catalog.diagnostics)
        or any(item.code == GraphCode.LIMIT for item in graph.diagnostics)
    ):
        raise ValueError("catalog_analysis_limit")
    report = (
        assess_repository(catalog, graph)
        if report is None
        else validate_report(report, catalog, graph)
    )
    evidence = AnalysisEvidence(
        catalog_digest=catalog_digest(catalog),
        graph_digest=graph_digest(graph),
        readiness_digest=report_digest(report),
    )
    declarations = {
        item.id: item
        for unit in catalog.sources
        if unit.inspection is not None
        for item in unit.inspection.capability_ir.capabilities
    }
    assessments = {item.capability_id: item for item in report.assessments}
    descriptors = []
    for entry in catalog.capabilities:
        declaration = declarations[entry.id]
        assessment = assessments[entry.id]
        description = declaration.docstring
        relationships = assessment.relationships
        descriptors.append(
            CapabilityDescriptor(
                id=revision.descriptor_id(entry.id),
                revision=revision,
                local_id=entry.id,
                source_path=entry.source_path,
                source_digest=entry.source_digest,
                span=entry.span,
                signature=declaration.signature,
                description=description[:MAX_DESCRIPTION]
                if description is not None
                else None,
                description_truncated=description is not None
                and len(description) > MAX_DESCRIPTION,
                execution=entry.execution,
                local_readiness=entry.readiness,
                repository_readiness=assessment.state,
                can_generate_interface=can_generate_interface(assessment),
                dependency_evidence=Dependencies(
                    state=relationships.state,
                    imports=relationships.imports,
                    relationships=(
                        *relationships.direct,
                        *relationships.module_imports,
                    ),
                ),
                analysis=evidence,
                license=license,
            )
        )
    return RepositoryDescriptors(
        revision=revision, analysis=evidence, descriptors=tuple(descriptors)
    )
