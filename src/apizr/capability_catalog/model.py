"""Versioned search descriptors over static repository analysis."""

from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from apizr.capabilities.model import Digest, ExecutionForm, Signature, SourceSpan
from apizr.capabilities.types import Evidence, ValueModel
from apizr.contracts.analysis import GitAnalysisTarget
from apizr.graph.model import ImportDeclaration, Relationship
from apizr.readiness import State
from apizr.repository.policy import relative_path
from apizr.repository.serialization import canonical_bytes

Commit = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
MAX_REPOSITORIES = 64
MAX_DESCRIPTORS = 10000
MAX_DESCRIPTION = 4096


class RepositoryRevision(ValueModel):
    repository: str
    commit: Commit
    subdir: str = "."

    @model_validator(mode="after")
    def canonical(self) -> Self:
        self.analysis_target()
        if self.subdir != relative_path(self.subdir, allow_root=True):
            raise ValueError("catalog_subdir_not_canonical")
        return self

    def analysis_target(self) -> GitAnalysisTarget:
        return GitAnalysisTarget(
            repository=self.repository, reference=self.commit, subdir=self.subdir
        )

    @property
    def slot(self) -> tuple[str, str]:
        return self.repository, self.subdir

    def descriptor_id(self, local_id: str) -> Digest:
        return Digest.of_bytes(canonical_bytes(self) + local_id.encode("utf-8"))


class License(ValueModel):
    expression: Annotated[
        str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 .+:()\-]*$", max_length=256)
    ]
    evidence: Literal[Evidence.DECLARED] = Evidence.DECLARED


class AnalysisEvidence(ValueModel):
    catalog_digest: Digest
    graph_digest: Digest
    readiness_digest: Digest


class Dependencies(ValueModel):
    state: Literal["resolved", "partial", "unavailable"]
    imports: tuple[ImportDeclaration, ...] = ()
    relationships: tuple[Relationship, ...] = ()


class CapabilityDescriptor(ValueModel):
    schema_version: Literal["apizr.capability-descriptor/v1"] = (
        "apizr.capability-descriptor/v1"
    )
    id: Digest
    revision: RepositoryRevision
    local_id: str
    source_path: str
    source_digest: Digest
    span: SourceSpan
    signature: Signature
    description: Annotated[str, Field(max_length=MAX_DESCRIPTION)] | None = None
    description_truncated: bool = False
    execution: ExecutionForm
    declaration_evidence: Literal[Evidence.OBSERVED] = Evidence.OBSERVED
    dependency_evidence: Dependencies
    local_readiness: State
    repository_readiness: State
    readiness_evidence: Literal[Evidence.INFERRED] = Evidence.INFERRED
    can_generate_interface: bool
    analysis: AnalysisEvidence
    license: License | None = None

    @model_validator(mode="after")
    def linked(self) -> Self:
        if (
            self.local_id != f"python:{self.span.module}:{self.span.symbol}"
            or self.id != self.revision.descriptor_id(self.local_id)
            or self.source_path != relative_path(self.source_path)
            or self.description_truncated
            and (self.description is None or len(self.description) != MAX_DESCRIPTION)
        ):
            raise ValueError("catalog_descriptor_identity_mismatch")
        return self


class RepositoryDescriptors(ValueModel):
    revision: RepositoryRevision
    analysis: AnalysisEvidence
    descriptors: Annotated[
        tuple[CapabilityDescriptor, ...], Field(max_length=MAX_DESCRIPTORS)
    ]

    @field_validator("descriptors")
    @classmethod
    def ordered(
        cls, values: tuple[CapabilityDescriptor, ...]
    ) -> tuple[CapabilityDescriptor, ...]:
        return tuple(sorted(values, key=lambda item: item.local_id))

    @model_validator(mode="after")
    def linked(self) -> Self:
        identities = {item.local_id for item in self.descriptors}
        if len(identities) != len(self.descriptors) or any(
            item.revision != self.revision or item.analysis != self.analysis
            for item in self.descriptors
        ):
            raise ValueError("catalog_repository_membership_mismatch")
        return self


class CapabilityIndex(ValueModel):
    schema_version: Literal["apizr.capability-index/v1"] = "apizr.capability-index/v1"
    repositories: Annotated[
        tuple[RepositoryDescriptors, ...], Field(max_length=MAX_REPOSITORIES)
    ] = ()

    @field_validator("repositories")
    @classmethod
    def unique_slots(
        cls, repositories: tuple[RepositoryDescriptors, ...]
    ) -> tuple[RepositoryDescriptors, ...]:
        if len({item.revision.slot for item in repositories}) != len(repositories):
            raise ValueError("catalog_duplicate_repository")
        if sum(len(item.descriptors) for item in repositories) > MAX_DESCRIPTORS:
            raise ValueError("catalog_index_limit")
        return tuple(sorted(repositories, key=lambda item: item.revision.slot))
