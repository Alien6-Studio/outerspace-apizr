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

`apizr.composition-plan/v1` describes one string input, two distinct
capabilities and one string output. The first step consumes the request.
The second step consumes its output and returns the workflow result. The
example binds `validate=true` as a reviewed Boolean argument. The capability
IDs and exact descriptor digests come from the existing multi-repository
catalog. [Plan](plan.json) · [Prototype compiler](prototype.py)

The compiler checks analysis grants for both exact revisions, verifies the
reviewed descriptor and wheel digests, and compares each selected module
with the catalog's source digest. It emits the Python adapter without
importing either application package. Both bundles retain the plan and
origin evidence as verified application resources. The output directory
also contains the two admitted wheels for local installation.
[Repository compiler](../../../src/apizr/workspace/compiler.py) · [Wheel inspection](../../../src/apizr/workspace/application_dependencies.py)

Replay with the [core wheel used in qualification](../serving/coderankembed/resident-darwin-arm64-hosted-replay.json),
the [authorized catalog at the pinned revisions](../serving/coderankembed/catalog-hybrid.md)
and the [same wheel bytes](../serving/coderankembed/resident-darwin-arm64-profile.json).
When rebuilding the catalog, use `--license Apache-2.0` for Requests and
leave the Packaging descriptor's optional license field unset to match the
reviewed digests. Set `PYTHON` to the environment with the core wheel.

```sh
"$PYTHON" -I -B tests/fixtures/composition/prototype.py \
  --plan tests/fixtures/composition/plan.json \
  --index "$INDEX" --operator-policy "$OPERATOR_POLICY" \
  --wheelhouse "$WHEELHOUSE" --output "$OUTPUT"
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
[Recorded checks and digests](qualification.json)

The same two functions, wired as two LangGraph 1.2.25 nodes, produced the
same three values. A static adapter packages this fixed sequence with the
existing REST and MCP generators. LangGraph can manage shared state and
conditional edges when a caller needs runtime orchestration. The prototype
uses the static adapter for the fixed, synchronous sequence.
[LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)

## Open work

The selected functions depend on a module-level character set and exception
in Requests, and on regular expressions and a `NewType` over `str` in
Packaging. Keeping the packaged distributions preserves those dependencies
and their upstream license terms. Requests also performs compatibility
checks at import. The generated direct service imports reviewed code with
the rights of the serving process.
[Requests utility module](https://github.com/psf/requests/blob/6e83187b8feb273ed4c6cdab5efd8d54901dfab3/src/requests/utils.py) · [Requests initialization](https://github.com/psf/requests/blob/6e83187b8feb273ed4c6cdab5efd8d54901dfab3/src/requests/__init__.py) · [Packaging utility module](https://github.com/pypa/packaging/blob/19a13d0652ab358ac6be3f069a7fb2f1b304ac73/src/packaging/utils.py)

The review is specific to these two callables and their packaged dependency
closures. Extending it to other catalog entries requires an explicit review
contract for executable bindings, compatible types, dependencies and
effects. The prototype belongs to the research fixtures. A supported CLI
and its release scope remain open in [#381](https://github.com/Alien6-Studio/outerspace-apizr/issues/381).
