# Apizr MCP plugin

<!-- apizr-development: 0.5.0 -->

Let an MCP client inspect your Python project and review recorded experiments.
Analysis reads your source without running its functions.

<!-- mcp-name: io.github.Alien6-Studio/outerspace-apizr -->

Use **Apizr 0.4.6** with the matching plugin version. Follow the
[installation guide](https://apizr.outerspace.sh/getting-started/install/#choose-a-plugin-profile),
then [connect your MCP client](https://apizr.outerspace.sh/reference/apizr-mcp-server/#registry-installation).

You choose the project, its access policy and a separate directory for plugins.
The client needs all three paths. Install and enable the plugin before starting
the `outerspace-apizr-mcp` launcher.

Reading experiment history requires `history.read` permission. Delivery is
optional and requires its own permissions; enabling analysis does not enable it.
See the [MCP guide](https://apizr.outerspace.sh/reference/apizr-mcp-server/)
for tools, configuration and delivery options.

## Supervised experiment jobs on the 0.5.0 development branch

Use the core and MCP plugin built from the same development revision. Pass
`--experiment-selection /absolute/path/selection.json` to `apizr mcp serve`
along with the authorized project and operator policy.

The selection is a private operator file. Keep it outside untrusted project
control. Its `schema_version` is `apizr.mcp-experiment-selection/v1`. Set
`project_root` to the authorized absolute root and embed the reviewed
Experiment Plan and experiment authority JSON objects as `plan` and
`authority`. This enables proposal validation. A valid proposal still needs
a separate approval from the operator.

To expose one approved job, add a `job` object with the private absolute
`store` and the full `job_id` returned by `apizr experiment job plan`. Enable
`execute` and `cancel` independently on this same object. Admit the job for
the configured project root with `apizr experiment job admit` before an MCP
client starts it. Each execution or cancellation call must echo the job ID.
After a lost response, inspect status. An uncertain attempt requires the
operator's reconciliation command.

The worker runs reviewed code as a supervised host process with a clean
environment and an enforced wall-time limit. The supported local worker
requires explicit approval for egress and uses the host filesystem privileges.
The host process enforces the deadline. Filesystem isolation and CPU, memory,
GPU and cost quotas require a different worker.

To expose evaluation scores, add the operator-selected validation Evaluation
Spec as `evaluation`. It must identify the selected job's retained successful
Run. The operator policy needs a `history.read` grant for that job history
within the selected project. The tool returns aggregate validation metrics.

The [LangGraph example](https://github.com/Alien6-Studio/outerspace-apizr/blob/0.5.0-dev/examples/research-serving/supervised_mcp.py)
uses an independent MCP client to validate the proposal and correlate the
durable job ID across connections. It runs with LangGraph 1.2.25 and the MCP
SDK 2.3.0 installed in the client environment. Pass `--execute` to let the
example start the exact admitted job if the startup selection grants it.

Python 3.11–3.15 · GPL-3.0-or-later ·
[Release notes](https://github.com/Alien6-Studio/outerspace-apizr/releases)
