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

## Compile a plan

`apizr.composition-plan/v1` connects two to sixteen distinct synchronous
capabilities from at least two indexed Git repositories. The first step
consumes the request, each subsequent step consumes the previous output,
and the final step returns the workflow result. Edges carry strings,
integers or booleans. The example binds `validate=true` as a reviewed
Boolean argument. [Plan](plan.json) · [Plan schema](../../../specs/apizr-composition-plan-v1.schema.json)

The operator supplies `apizr.composition-bindings/v1` independently of the
plan. The bindings pin the approved calls and constants, their full catalog
descriptor SHA-256, Python import module and wheel SHA-256. `effects: pure`
records the operator's review of those calls. Catalog search gives the
capability identity, and `apizr catalog embedding-input` supplies the exact
descriptor digest for each admitted capability. The full catalog can contain
descriptors outside the reviewed set.
[Reviewed bindings](bindings.json) · [Bindings schema](../../../specs/apizr-composition-bindings-v1.schema.json)

The compiler checks analysis grants for both exact revisions, verifies the
reviewed descriptor and wheel digests, and compares each selected module
with the catalog's source digest. It emits the Python adapter without
importing either application package. It checks the callable signatures in
the matching wheel source and validates each connection. At runtime the
adapter checks the exact scalar type of the input and of each return value.
Both bundles retain the plan and origin evidence as verified application
resources. The output directory contains `workflow.py` and the admitted
wheels for local installation.
[Repository compiler](../../../src/apizr/workspace/compiler.py) · [Wheel inspection](../../../src/apizr/workspace/application_dependencies.py)

Use a core wheel built from `0.5.0-dev`, the
[authorized catalog at the pinned revisions](../serving/coderankembed/catalog-hybrid.md)
and the [same package wheel bytes](../serving/coderankembed/resident-darwin-arm64-profile.json).
When rebuilding the catalog, use `--license Apache-2.0` for Requests and
leave the Packaging descriptor's optional license field unset to match the
reviewed digests.

```sh
apizr compose build \
  --plan tests/fixtures/composition/plan.json \
  --bindings tests/fixtures/composition/bindings.json \
  --index "$INDEX" --operator-policy "$OPERATOR_POLICY" \
  --wheelhouse "$WHEELHOUSE" --output-dir "$OUTPUT"
```

For standalone replay, install the transport requirements and the wheels
from the output into a fresh environment. The measured runtime resolved all
dependencies from the retained macOS wheelhouse.

```sh
uv pip install --offline --no-index --find-links "$WHEELHOUSE" --python "$RUNTIME" \
  -r "$OUTPUT/rest/requirements.txt" -r "$OUTPUT/mcp/requirements.txt" \
  "$OUTPUT"/wheels/*.whl
"$RUNTIME" -m uvicorn app:app --app-dir "$OUTPUT/rest" --host 127.0.0.1
# In an MCP client, launch the stdio server with this command:
"$RUNTIME" "$OUTPUT/mcp/server.py"
```

The REST endpoint is `POST /capabilities/workflow.normalize_package_name`.
The MCP tool is `workflow.normalize_package_name`. Both accept an object
with the string property `value`.

## Executed checks

| Input | Python, generated REST and generated MCP |
|---|---|
| `My%5FPkg..Name` | `my-pkg-name` |
| `FOO_bar` | `foo-bar` |
| `A-%42` | `a-b` |

The fresh standalone environment on macOS arm64 used CPython 3.11.14.
REST returned 422 for a numeric `value`, and MCP reported a tool error.
Both services refused to start when the retained plan bytes changed. The
compiler refused the tested forward reference, changed descriptor, revoked
repository grant, unreviewed callable, mismatched argument and changed
wheel. Repeated compilation produced byte-identical artifacts.
Reordering the two steps in a second plan changed the generated call order.
[Original prototype and installed CLI checks](qualification.json)

The same two functions, wired as two LangGraph 1.2.25 nodes, produced the
same three values. A static adapter packages this fixed sequence with the
existing REST and MCP generators. LangGraph can manage shared state and
conditional edges when a caller needs runtime orchestration. The prototype
uses the static adapter for the fixed, synchronous sequence.
[LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)

## Supported scope

The selected functions depend on a module-level character set and exception
in Requests, and on regular expressions and a `NewType` over `str` in
Packaging. Keeping the packaged distributions preserves those dependencies
and their upstream license terms. Requests also performs compatibility
checks at import. The generated direct service imports reviewed code with
the rights of the serving process.
[Requests utility module](https://github.com/psf/requests/blob/6e83187b8feb273ed4c6cdab5efd8d54901dfab3/src/requests/utils.py) · [Requests initialization](https://github.com/psf/requests/blob/6e83187b8feb273ed4c6cdab5efd8d54901dfab3/src/requests/__init__.py) · [Packaging utility module](https://github.com/pypa/packaging/blob/19a13d0652ab358ac6be3f069a7fb2f1b304ac73/src/packaging/utils.py)

The command supports explicit linear dataflow between reviewed, top-level
functions with scalar signatures. It reads a plain Python module from each
reviewed wheel and reuses the whole installed distribution at runtime.
Function bodies, module initialization and transitive dependencies are part
of the operator's review. DAGs, automatic source slicing and selection for
execution remain outside the scope of this contract.
