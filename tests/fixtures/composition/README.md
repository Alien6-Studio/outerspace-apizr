# Cross-repository composition feasibility

This probe connects two functions already present in the capability catalog.
It decodes unreserved URI escapes with Requests, then validates and
normalizes the resulting Python distribution name with Packaging.
The four-repository catalog identified each function at its pinned revision.
[Catalog revisions and judgments](../serving/coderankembed/catalog-protocol.json) · [Research issue #381](https://github.com/Alien6-Studio/outerspace-apizr/issues/381)

| Function | Catalog commit | Runtime dependency |
|---|---|---|
| `requests.utils.unquote_unreserved` | `6e83187b8feb273ed4c6cdab5efd8d54901dfab3` | `requests==2.34.2` |
| `packaging.utils.canonicalize_name` | `19a13d0652ab358ac6be3f069a7fb2f1b304ac73` | `packaging==26.4` |

The `utils.py` file in each installed wheel matched its Git blob and the
catalog descriptor's source SHA-256. Requests declares Apache-2.0. Packaging
declares Apache-2.0 OR BSD-2-Clause. The application imports the distributions
as separate runtime dependencies.
[Requests source and license](https://github.com/psf/requests/blob/6e83187b8feb273ed4c6cdab5efd8d54901dfab3/pyproject.toml) · [Packaging source and license](https://github.com/pypa/packaging/blob/19a13d0652ab358ac6be3f069a7fb2f1b304ac73/pyproject.toml)

## Executed probe

The manually written adapter exposes one typed input and a string output.

```python
from packaging.utils import canonicalize_name
from requests.utils import unquote_unreserved


def normalize_package_name(value: str) -> str:
    """Normalize a distribution name that may contain escaped characters."""
    return str(canonicalize_name(unquote_unreserved(value), validate=True))
```

| Input | Python, generated REST and generated MCP |
|---|---|
| `My%5FPkg..Name` | `my-pkg-name` |
| `FOO_bar` | `foo-bar` |
| `A-%42` | `a-b` |

All three paths returned the expected strings on CPython 3.11.14 with the
CI-built development core wheel. REST returned 422 for a numeric `value`.
MCP returned a tool error for the same argument. The runtime dependencies
came from the retained macOS wheelhouse.
[Development wheel and SHA-256](../serving/coderankembed/resident-darwin-arm64-hosted-replay.json) · [Runtime wheel digests](../serving/coderankembed/resident-darwin-arm64-profile.json)

To replay generation, put the adapter in `src/normalize.py` under a local
project with the two exact `[application].dependencies` pins. Grant analysis
for that project and select `python:normalize:normalize_package_name`. Use
`capture_dependency_wheels` with both pins and its `snapshots` argument to
retain the wheels and their import evidence. Pass the evidence in a
`RepositoryReadinessPolicy` to `prepare_exposure`. Select REST and MCP with
direct execution and explicitly allow conditional readiness. Attach the
retained `dependency_archives` to the prepared exposure before calling
`render_bundle` for each transport. The existing experiment exposure path
uses the same wheel evidence and snapshot binding.
[Compiler](../../../src/apizr/workspace/compiler.py) · [Dependency capture](../../../src/apizr/workspace/application_dependencies.py) · [Existing experiment exposure](../../../src/apizr/experiments/exposure.py)

## Open work

`apizr generate` and the standard `apizr expose build` command refused the
adapter with `APIZR-READY-015` when the external imports lacked wheel
evidence. The probe generated bundles through the existing library compiler
with the retained wheels. It exercised an explicit Python connection and
left the Git dependency closures in their packaged distributions.

A workflow built from catalog entries still needs a versioned plan that
binds both selected descriptors, the specific output-to-input mapping and
the wheel provenance. It needs to verify permissions for each source and
refuse unresolved dependencies or incompatible types before generation.
The probe leaves [#381](https://github.com/Alien6-Studio/outerspace-apizr/issues/381)
open for that work and the release scope decision.
